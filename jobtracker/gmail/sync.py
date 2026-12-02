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
        if mid and conn.execute("SELECT 1 FROM status_events WHERE email_id=?", (mid,)).fetchone():
            stats["duplicates"] += 1
            continue
        body = m.get("body") or m.get("snippet") or ""
        if "<" in body and "</" in body:
            body = html_to_text(body)
        c = classify(m.get("subject", ""), body, m.get("from", ""))
        if not c or not c.company:
            stats["skipped"] += 1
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
        log.info("%-10s %-28s %s", c.status, c.company[:28], (m.get("subject") or "")[:70])
    conn.commit()
    return stats


# ---------------- Gmail API ----------------

def _service(cfg):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    token_path = cfg.path(cfg.gmail.get("token_file", "secrets/gmail_token.json"))
    cred_path = cfg.path(cfg.gmail.get("credentials_file", "secrets/gmail_credentials.json"))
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


def fetch_messages(service, query: str, max_messages: int = 500) -> list[dict]:
    out, token = [], None
    while len(out) < max_messages:
        resp = service.users().messages().list(userId="me", q=query, pageToken=token,
                                               maxResults=min(100, max_messages - len(out))).execute()
        for ref in resp.get("messages", []):
            msg = service.users().messages().get(userId="me", id=ref["id"], format="full").execute()
            headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
            out.append({
                "id": msg["id"],
                "thread_id": msg.get("threadId"),
                "from": headers.get("from", ""),
                "subject": headers.get("subject", ""),
                "date": int(msg.get("internalDate", 0)) or headers.get("date"),
                "snippet": html.unescape(msg.get("snippet", "")),
                "body": _body_from_payload(msg["payload"])[:8000],
            })
        token = resp.get("nextPageToken")
        if not token:
            break
    return out


def sync_gmail(cfg, *, full: bool = False) -> dict:
    g = cfg.gmail
    with db.session(cfg.database) as conn:
        first = db.get_state(conn, "gmail_last_sync") is None
        lookback = g.get("initial_lookback", "180d") if (first or full) else g.get("incremental_lookback", "14d")
        query = f"({g.get('query', 'subject:application')}) newer_than:{lookback}"
        service = _service(cfg)
        log.info("Gmail query: %s", query)
        msgs = fetch_messages(service, query, int(g.get("max_messages", 500)))
        stats = import_messages(conn, msgs)
        db.set_state(conn, "gmail_last_sync", db.utcnow())
    return stats
