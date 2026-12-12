"""SQLite storage for jobs, applications and their status history.

SQLite was picked over Postgres because this is a single-user tracker: the whole
database is one file you can back up or copy, there's no server to run, and both
the web app and Grafana (via the frser-sqlite-datasource plugin) can read it.
Every query here is plain SQL, so moving to Postgres later is mostly a matter of
swapping the connection.
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

# Pipeline order. A status only moves "forward" (higher rank) automatically;
# terminal states share the top rank so a later rejection can replace an offer
# thread etc. Manual edits from the web app can set anything.
STATUS_RANK = {
    "saved": 0,
    "applied": 1,
    "assessment": 2,
    "interview": 3,
    "offer": 4,
    "rejected": 4,
    "withdrawn": 4,
    "ghosted": 4,
}
STATUSES = list(STATUS_RANK)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id               INTEGER PRIMARY KEY,
    source           TEXT NOT NULL,              -- e.g. 'linkedin'
    external_id      TEXT NOT NULL,              -- id on the source site
    url              TEXT,
    title            TEXT NOT NULL,
    company          TEXT NOT NULL,
    location         TEXT,
    employment_type  TEXT,                       -- Internship, Full-time, Contract ...
    is_internship    INTEGER NOT NULL DEFAULT 0,
    seniority        TEXT,
    hiring_manager   TEXT,
    hiring_manager_title TEXT,
    hiring_manager_url   TEXT,
    posted_at        TEXT,                       -- ISO-8601 UTC
    discovered_at    TEXT NOT NULL,
    search_keywords  TEXT,
    description      TEXT,
    company_url      TEXT,
    workplace_type   TEXT,                       -- Remote | Hybrid | On-site (best guess)
    salary           TEXT,                       -- as written, e.g. "$26/hour-28/hour CAD"
    applicants       INTEGER,                    -- "Over 200 applicants" -> 200
    apply_type       TEXT,                       -- easy_apply | offsite
    industries       TEXT,
    job_function     TEXT,
    insights         TEXT,                       -- card badges, e.g. "Actively Hiring; Be an early applicant"
    UNIQUE (source, external_id)
);

CREATE TABLE IF NOT EXISTS applications (
    id             INTEGER PRIMARY KEY,
    job_id         INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    company        TEXT NOT NULL,
    title          TEXT,
    location       TEXT,
    url            TEXT,
    status         TEXT NOT NULL DEFAULT 'saved',
    applied_at     TEXT,
    last_update_at TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    origin         TEXT NOT NULL DEFAULT 'manual', -- manual | discovered | gmail
    notes          TEXT
);
CREATE INDEX IF NOT EXISTS ix_app_company ON applications(lower(company));

CREATE TABLE IF NOT EXISTS status_events (
    id             INTEGER PRIMARY KEY,
    application_id INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    status         TEXT NOT NULL,
    occurred_at    TEXT NOT NULL,
    source         TEXT NOT NULL,                -- gmail | manual | discovered
    email_id       TEXT UNIQUE,                  -- Gmail message id, dedupes re-syncs
    email_subject  TEXT,
    email_from     TEXT,
    snippet        TEXT,
    thread_id      TEXT                          -- Gmail thread id: replies belong to the same application
);

CREATE TABLE IF NOT EXISTS scrape_runs (
    id           INTEGER PRIMARY KEY,
    source       TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    seen         INTEGER DEFAULT 0,
    inserted     INTEGER DEFAULT 0,
    page_loads   INTEGER DEFAULT 0,
    error        TEXT
);

-- Every Gmail message the sync has looked at, including ones that weren't job mail,
-- so re-runs (and runs resumed after a rate-limit error) don't fetch them again.
CREATE TABLE IF NOT EXISTS processed_emails (
    email_id     TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL,
    outcome      TEXT NOT NULL            -- status it produced, or 'skipped'
);

CREATE TABLE IF NOT EXISTS job_aliases (
    -- the same posting found on another site; points at the job that was kept
    source       TEXT NOT NULL,
    external_id  TEXT NOT NULL,
    job_id       INTEGER NOT NULL REFERENCES jobs(id),
    url          TEXT,
    seen_at      TEXT NOT NULL,
    PRIMARY KEY (source, external_id)
);

CREATE TABLE IF NOT EXISTS sync_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")  # lets Grafana read while we write
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


# Columns added after the first release. CREATE TABLE IF NOT EXISTS leaves an
# existing table alone, so older databases get them here.
_ADDED_COLUMNS = {
    "jobs": ["company_url TEXT", "workplace_type TEXT", "salary TEXT", "applicants INTEGER", "apply_type TEXT",
             "industries TEXT", "job_function TEXT", "insights TEXT",
             # apply flow: NULL (in the queue) | prepared | handoff | skipped | applied
             "apply_state TEXT", "apply_note TEXT", "resume_path TEXT", "apply_updated_at TEXT"],
    "scrape_runs": ["page_loads INTEGER DEFAULT 0"],
    "status_events": ["thread_id TEXT"],
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in _ADDED_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col in cols:
            if col.split()[0] not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
    conn.commit()


@contextmanager
def session(path: str | Path) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---------- jobs ----------

def upsert_job(conn: sqlite3.Connection, job: dict) -> tuple[int, bool]:
    """Insert a job; returns (id, inserted). Existing rows get missing fields filled."""
    row = conn.execute(
        "SELECT id FROM jobs WHERE source=? AND external_id=?",
        (job["source"], job["external_id"]),
    ).fetchone()
    cols = [
        "url", "title", "company", "location", "employment_type", "is_internship",
        "seniority", "hiring_manager", "hiring_manager_title", "hiring_manager_url",
        "posted_at", "search_keywords", "description", "company_url", "workplace_type", "salary",
        "applicants", "apply_type", "industries", "job_function", "insights",
    ]
    if row:
        sets = ", ".join(f"{c}=COALESCE(?, {c})" for c in cols)
        conn.execute(f"UPDATE jobs SET {sets} WHERE id=?", [job.get(c) for c in cols] + [row["id"]])
        return row["id"], False
    cur = conn.execute(
        f"INSERT INTO jobs (source, external_id, discovered_at, {', '.join(cols)}) "
        f"VALUES (?, ?, ?, {', '.join('?' for _ in cols)})",
        [job["source"], job["external_id"], job.get("discovered_at") or utcnow()]
        + [job.get(c) for c in cols],
    )
    return cur.lastrowid, True


def job_known(conn: sqlite3.Connection, source: str, external_id: str) -> bool:
    """Already saved, or already recognised as a copy of a saved job."""
    return bool(conn.execute("SELECT 1 FROM jobs WHERE source=? AND external_id=?", (source, external_id)).fetchone()
                or conn.execute("SELECT 1 FROM job_aliases WHERE source=? AND external_id=?",
                                (source, external_id)).fetchone())


_NOISE = {"summer", "fall", "winter", "spring", "term", "month", "months", "remote", "hybrid", "onsite", "on",
          "site", "toronto", "canada", "ontario"}


def _job_title_key(t: str | None) -> frozenset[str]:
    return frozenset(w for w in _title_tokens(t) if w not in _NOISE and not re.fullmatch(r"(19|20)\d\d", w))


def _city(loc: str | None) -> str | None:
    if not loc or "remote" in loc.lower():
        return None
    city = re.sub(r"[^a-z ]", "", loc.split(",")[0].lower()).strip()
    return city or None


def find_duplicate_job(conn: sqlite3.Connection, job: dict, days: int = 30) -> int | None:
    """A job from another source with the same company, the same title words and the same
    city in the last `days` days: the same posting seen on LinkedIn, Indeed and the company
    site. Strict on titles ("Software Engineer I" vs "II" are different jobs)."""
    key, title = norm_company(job.get("company")), _job_title_key(job.get("title"))
    if not key or not title:
        return None
    since = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
    city = _city(job.get("location"))
    for r in conn.execute("SELECT id, company, title, location FROM jobs WHERE source != ? AND discovered_at >= ? "
                          "ORDER BY id", (job["source"], since)):
        other_city = _city(r["location"])
        if (_company_match(key, norm_company(r["company"])) and _job_title_key(r["title"]) == title
                and (city is None or other_city is None or city == other_city)):
            return r["id"]
    return None


def record_duplicate(conn: sqlite3.Connection, job_id: int, job: dict) -> None:
    """Remember the copy, and fill in anything the kept job was missing (e.g. a hiring manager)."""
    fill = ["hiring_manager", "hiring_manager_title", "hiring_manager_url", "salary", "description", "seniority",
            "employment_type", "workplace_type", "applicants", "company_url", "industries", "job_function"]
    conn.execute(f"UPDATE jobs SET {', '.join(f'{c}=COALESCE({c}, ?)' for c in fill)} WHERE id=?",
                 [job.get(c) for c in fill] + [job_id])
    conn.execute("INSERT OR IGNORE INTO job_aliases (source, external_id, job_id, url, seen_at) VALUES (?,?,?,?,?)",
                 (job["source"], job["external_id"], job_id, job.get("url"), utcnow()))


def page_loads_since(conn: sqlite3.Connection, since_iso: str, source: str) -> int:
    row = conn.execute("SELECT COALESCE(SUM(page_loads), 0) FROM scrape_runs WHERE source=? AND started_at >= ?",
                       (source, since_iso)).fetchone()
    return int(row[0])


def jobs_discovered_since(conn: sqlite3.Connection, since_iso: str, source: str | None = None) -> int:
    q = "SELECT COUNT(*) FROM jobs WHERE discovered_at >= ?"
    args: list = [since_iso]
    if source:
        q += " AND source = ?"
        args.append(source)
    return conn.execute(q, args).fetchone()[0]


# ---------- applications ----------

def norm_company(name: str | None) -> str:
    import re

    s = (name or "").lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\b(inc|incorporated|ltd|limited|llc|corp|corporation|co|company|canada|careers|recruiting|talent acquisition|hr|the)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _title_tokens(t: str | None) -> set[str]:
    import re

    t = re.sub(r"\b(jr|r)_?\d+\b|preferred candidate", " ", (t or "").lower())
    return {w for w in re.findall(r"[a-z0-9+#]+", t) if w not in {"the", "a", "an", "of", "and", "for", "at", "to", "-"}}


def titles_match(a: str | None, b: str | None) -> bool:
    """Same role? Strict on purpose: "Software Developer Intern" != "Software Developer in Test Intern"."""
    ta, tb = _title_tokens(a), _title_tokens(b)
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    sa, sb = " ".join(sorted(ta)), " ".join(sorted(tb))
    na = " ".join(w for w in (a or "").lower().split())
    nb = " ".join(w for w in (b or "").lower().split())
    return len(ta & tb) / len(ta | tb) >= 0.85 or (min(len(na), len(nb)) >= 12 and (na in nb or nb in na)) or sa == sb


def canonical_company(conn: sqlite3.Connection, company: str) -> str:
    """Reuse the spelling of an existing application ("Sun Life", not "Sunlife")."""
    key = norm_company(company)
    for r in conn.execute("SELECT company FROM applications ORDER BY id"):
        if _company_match(key, norm_company(r["company"])):
            return r["company"]
    return company


def find_application(conn: sqlite3.Connection, company: str, title: str | None = None):
    """Match an email to an application by company, and by role when the email names one.

    One company can have several applications (Sun Life API Developer, Sun Life DevOps ...),
    so when the email names a role and no application at that company has a similar role,
    this returns None and the caller creates a new application.
    """
    key = norm_company(company)
    if not key:
        return None
    rows = [r for r in conn.execute("SELECT * FROM applications") if _company_match(key, norm_company(r["company"]))]
    if not rows:
        return None
    if title:
        same = [r for r in rows if titles_match(title, r["title"])]
        if same:
            rows = same
        else:
            untitled = [r for r in rows if not r["title"]]
            if not untitled:
                return None
            rows = untitled
    open_rows = [r for r in rows if STATUS_RANK.get(r["status"], 0) < 4]
    pool = open_rows or rows
    return max(pool, key=lambda r: r["last_update_at"] or "")


def application_by_title(conn: sqlite3.Connection, title: str | None):
    """The one open application with this role, for an email that names a role but no company
    ("Indeed Application: Software Engineer co-op"). None when no application or several match."""
    if not title:
        return None
    rows = [r for r in conn.execute("SELECT * FROM applications")
            if STATUS_RANK.get(r["status"], 0) < 4 and titles_match(title, r["title"])]
    return rows[0] if len(rows) == 1 else None


def application_in_thread(conn: sqlite3.Connection, thread_id: str | None):
    """The application an earlier email in this Gmail thread was filed under, if any.

    Replies in one thread are the same application, even when a later email names the
    company or the role differently ("Mackenzie Investments" in the confirmation, the
    parent company in the recruiter's reply).
    """
    if not thread_id:
        return None
    return conn.execute(
        "SELECT a.* FROM applications a JOIN status_events e ON e.application_id = a.id "
        "WHERE e.thread_id = ? ORDER BY e.occurred_at DESC LIMIT 1", (thread_id,)).fetchone()


def _company_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b or a.replace(" ", "") == b.replace(" ", ""):  # "sunlife" vs "sun life"
        return True
    # "rbc" vs "rbc royal bank", "shopify" vs "shopify commerce"
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 3 and (long_.startswith(short + " ") or (" " + short + " ") in (" " + long_ + " "))


def create_application(conn, *, company, title=None, location=None, url=None, status="saved",
                       applied_at=None, origin="manual", job_id=None, notes=None, when=None) -> int:
    now = when or utcnow()
    cur = conn.execute(
        "INSERT INTO applications (job_id, company, title, location, url, status, applied_at, "
        "last_update_at, created_at, origin, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (job_id, company, title, location, url, status,
         applied_at or (now if STATUS_RANK.get(status, 0) >= 1 else None),
         now, utcnow(), origin, notes),
    )
    return cur.lastrowid


def record_status(conn, application_id: int, status: str, *, source: str, occurred_at: str | None = None,
                  email_id=None, email_subject=None, email_from=None, snippet=None, thread_id=None,
                  force=False) -> bool:
    """Log a status event and advance the application if it's a forward move (or forced).

    Returns True if a new event was recorded. Re-syncing the same Gmail message is a no-op.
    """
    if status not in STATUS_RANK:
        raise ValueError(f"unknown status {status!r}")
    occurred_at = occurred_at or utcnow()
    if email_id and conn.execute("SELECT 1 FROM status_events WHERE email_id=?", (email_id,)).fetchone():
        return False
    conn.execute(
        "INSERT INTO status_events (application_id, status, occurred_at, source, email_id, email_subject, email_from, "
        "snippet, thread_id) VALUES (?,?,?,?,?,?,?,?,?)",
        (application_id, status, occurred_at, source, email_id, email_subject, email_from, snippet, thread_id),
    )
    app = conn.execute("SELECT status, applied_at, last_update_at FROM applications WHERE id=?", (application_id,)).fetchone()
    cur_rank = STATUS_RANK.get(app["status"], 0)
    new_rank = STATUS_RANK[status]
    newer = (app["last_update_at"] or "") <= occurred_at
    if force or new_rank > cur_rank or (new_rank == cur_rank == 4 and newer):
        conn.execute("UPDATE applications SET status=?, last_update_at=? WHERE id=?",
                     (status, max(occurred_at, app["last_update_at"] or ""), application_id))
    elif newer:
        conn.execute("UPDATE applications SET last_update_at=? WHERE id=?", (occurred_at, application_id))
    if new_rank >= 1 and (not app["applied_at"] or (status == "applied" and occurred_at < app["applied_at"])):
        conn.execute("UPDATE applications SET applied_at=? WHERE id=?", (occurred_at, application_id))
    return True


def get_state(conn, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO sync_state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
