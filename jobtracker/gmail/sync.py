"""Read application emails from Gmail and update application statuses.

Two ways in:
  * `sync_gmail(cfg)` talks to the Gmail API directly (read-only scope) using an
    OAuth client you create once in Google Cloud. Good for a daily cron job.
  * `import_messages(conn, messages)` takes already-fetched messages as dicts
    ({id, from, subject, date, body}). `python -m jobtracker import-emails file.json`
    uses it, so emails pulled some other way (e.g. by Claude's Gmail connector)
    land in the same pipeline.
"""
from __future__ import annotations

import base64
import html
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from .. import db
from .classify import classify

log = logging.getLogger(__name__)
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def to_iso(date_value) -> str:
    if date_value is None or date_value == "":
        return db.utcnow()
    if isinstance(date_value, (int, float)):  # Gmail internalDate, ms
        return datetime.fromtimestamp(date_value / 1000, timezone.utc).replace(microsecond=0).isoformat()
    s = str(date_value)
    if s.isdigit():
        return to_iso(int(s))
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        d = parsedate_to_datetime(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def import_messages(conn, messages: list[dict]) -> dict:
    """Classify each message and update/create applications. Idempotent per message id."""
    stats = {"messages": 0, "matched": 0, "created": 0, "updated": 0, "skipped": 0, "duplicates": 0}
    # Oldest first so statuses progress in the order they happened.
    for m in sorted(messages, key=lambda m: to_iso(m.get("date"))):
        stats["messages"] += 1
        mid = m.get("id")
        if mid and already_processed(conn, mid):
            stats["duplicates"] += 1
            continue
        body = m.get("body") or m.get("snippet") or ""
        if "<" in body and "</" in body:
            body = html_to_text(body)
        c = classify(m.get("subject", ""), body, m.get("from", ""))
        if not c or not c.company:
            stats["skipped"] += 1
            _mark(conn, mid, "skipped")
            continue
        when = to_iso(m.get("date"))
        app = db.find_application(conn, c.company, c.title)
        if app is None:
            app_id = db.create_application(
                conn, company=db.canonical_company(conn, c.company), title=c.title, status="saved", origin="gmail", when=when,
                notes="Created from Gmail",
            )
            stats["created"] += 1
        else:
            app_id = app["id"]
            stats["matched"] += 1
            if c.title and not app["title"]:
                conn.execute("UPDATE applications SET title=? WHERE id=?", (c.title, app_id))
        if db.record_status(conn, app_id, c.status, source="gmail", occurred_at=when, email_id=mid,
                            email_subject=m.get("subject"), email_from=m.get("from"),
                            snippet=(m.get("snippet") or body)[:300]):
            stats["updated"] += 1
        _mark(conn, mid, c.status)
        log.info("%-10s %-28s %s", c.status, c.company[:28], (m.get("subject") or "")[:70])
    conn.commit()
    return stats


def already_processed(conn, email_id: str) -> bool:
    return bool(
        conn.execute("SELECT 1 FROM processed_emails WHERE email_id=?", (email_id,)).fetchone()
        or conn.execute("SELECT 1 FROM status_events WHERE email_id=?", (email_id,)).fetchone()
    )


def _mark(conn, email_id: str | None, outcome: str) -> None:
    if email_id:
        conn.execute("INSERT OR REPLACE INTO processed_emails (email_id, processed_at, outcome) VALUES (?,?,?)",
                     (email_id, db.utcnow(), outcome))


# ---------------- Gmail API ----------------

def _service(cfg):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    token_path = cfg.path(cfg.gmail["token_file"])
    cred_path = cfg.path(cfg.gmail["credentials_file"])
    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not cred_path.exists():
                raise SystemExit(
                    f"Gmail OAuth client not found at {cred_path}. See README > Gmail setup.")
            flow = InstalledAppFlow.from_client_secrets_file(str(cred_path), SCOPES)
            creds = flow.run_local_server(port=0)
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json())
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _body_from_payload(payload: dict) -> str:
    plain, htm = [], []

    def walk(p):
        mt = p.get("mimeType", "")
        data = (p.get("body") or {}).get("data")
        if data and mt == "text/plain":
            plain.append(_decode(data))
        elif data and mt == "text/html":
            htm.append(_decode(data))
        for c in p.get("parts", []) or []:
            walk(c)

    walk(payload)
    if plain:
        return "\n".join(plain)
    return html_to_text("\n".join(htm))


class _Pacer:
    """Spaces API calls out so a sync stays under Gmail's per-user, per-minute quota."""

    def __init__(self, per_second: float):
        self.gap = 1.0 / per_second if per_second > 0 else 0.0
        self.last = 0.0

    def wait(self):
        delay = self.last + self.gap - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self.last = time.monotonic()


def _execute(request, pacer: _Pacer, retries: int):
    """Run a Gmail request. The client library retries 429 / 403 rateLimitExceeded / 5xx
    itself with exponential backoff (num_retries). If it still fails, wait a full minute
    for the quota window to reset and try once more before giving up."""
    from googleapiclient.errors import HttpError

    pacer.wait()
    try:
        return request.execute(num_retries=retries)
    except HttpError as e:
        if e.resp.status in (403, 429) and b"ateLimitExceeded" in (e.content or b""):
            log.warning("Gmail rate limit still hit after retries; waiting 60s for the quota to reset")
            time.sleep(60)
            pacer.wait()
            return request.execute(num_retries=retries)
        raise


def list_message_ids(service, query: str, max_messages: int, pacer: _Pacer, retries: int) -> list[str]:
    """Message ids matching the query, newest first (listing is cheap; full fetches are not)."""
    ids, token = [], None
    while len(ids) < max_messages:
        resp = _execute(service.users().messages().list(
            userId="me", q=query, pageToken=token, maxResults=min(500, max_messages - len(ids))), pacer, retries)
        ids += [m["id"] for m in resp.get("messages", [])]
        token = resp.get("nextPageToken")
        if not token:
            break
    return ids[:max_messages]


def fetch_message(service, msg_id: str, pacer: _Pacer, retries: int) -> dict:
    msg = _execute(service.users().messages().get(userId="me", id=msg_id, format="full"), pacer, retries)
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    return {
        "id": msg["id"],
        "thread_id": msg.get("threadId"),
        "from": headers.get("from", ""),
        "subject": headers.get("subject", ""),
        "date": int(msg.get("internalDate", 0)) or headers.get("date"),
        "snippet": html.unescape(msg.get("snippet", "")),
        "body": _body_from_payload(msg["payload"])[:8000],
    }


def sync_gmail(cfg, *, full: bool = False, batch_size: int = 25) -> dict:
    """Fetch new application emails and apply them.

    Already-processed messages are never fetched again, and results are committed every
    `batch_size` messages, so if a run stops (quota, network, Ctrl+C) the next run picks
    up where it left off. The "last sync" marker only moves once a run finishes, so an
    interrupted first run keeps using the long initial lookback.
    """
    g = cfg.gmail
    pacer = _Pacer(float(g["requests_per_second"]))
    retries = int(g["max_retries"])
    totals = {"messages": 0, "matched": 0, "created": 0, "updated": 0, "skipped": 0, "duplicates": 0}
    with db.session(cfg.database) as conn:
        first = db.get_state(conn, "gmail_last_sync") is None
        lookback = g["initial_lookback"] if (first or full) else g["incremental_lookback"]
        query = f"({g['query']}) newer_than:{lookback}"
        service = _service(cfg)
        log.info("Gmail query: %s", query)
        ids = list_message_ids(service, query, int(g["max_messages"]), pacer, retries)
        new_ids = [i for i in reversed(ids) if not already_processed(conn, i)]  # oldest first
        totals["duplicates"] = len(ids) - len(new_ids)
        log.info("%d matching messages, %d new to fetch", len(ids), len(new_ids))
        for start in range(0, len(new_ids), batch_size):
            batch = [fetch_message(service, i, pacer, retries) for i in new_ids[start:start + batch_size]]
            for k, v in import_messages(conn, batch).items():
                totals[k] += v
            conn.commit()
            log.info("Processed %d/%d", min(start + batch_size, len(new_ids)), len(new_ids))
        db.set_state(conn, "gmail_last_sync", db.utcnow())
    return totals
