"""The apply queue: discovered postings you haven't applied to yet.

A job leaves the queue when
  * it's marked prepared (Claude filled the form and is waiting for you to submit),
    handoff (Claude tailored the resume but you fill in the form, e.g. LinkedIn Easy
    Apply), skipped (closed, not a fit, needs something Claude can't do), or applied; or
  * an application for the same company and role is already at "applied" or
    further, which is what Gmail sync records from the confirmation emails.
Run gmail-sync before building the queue so applications you sent yesterday by
hand are already known.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .. import db
from .pace import site_for

STATES = ("prepared", "handoff", "skipped", "applied")
NEEDS_ACCOUNT = ("myworkdayjobs.com", "taleo.net", "successfactors", "icims.com", "oraclecloud.com")


def linkedin_handoff(url: str, apply_type: str | None) -> bool:
    """A posting whose form would be filled inside LinkedIn while you're signed in (Easy Apply).
    LinkedIn's terms forbid automating your account, so /apply hands these to you. A LinkedIn
    posting that sends you to the company's own site ("offsite") is filled in as usual."""
    return "linkedin.com" in (url or "") and apply_type != "offsite"


def _sent(conn, company: str):
    key = db.norm_company(company)
    return [a for a in conn.execute("SELECT * FROM applications WHERE status != 'saved'")
            if db._company_match(key, db.norm_company(a["company"]))]


def already_applied(conn, job) -> dict | None:
    """The application (status applied or later) for this same company and role, if any.
    A different role at the same company doesn't count: applying to several is normal."""
    linked = conn.execute("SELECT * FROM applications WHERE job_id=?", (job["id"],)).fetchone()
    if linked and db.STATUS_RANK.get(linked["status"], 0) >= 1:
        return dict(linked)
    for a in _sent(conn, job["company"]):
        if a["title"] and db.titles_match(job["title"], a["title"]):
            return dict(a)
    return None


def build(conn, *, limit: int = 50, max_age_days: int = 14) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).replace(microsecond=0).isoformat()
    rows = conn.execute(
        "SELECT * FROM jobs WHERE apply_state IS NULL AND COALESCE(posted_at, discovered_at) >= ? "
        "ORDER BY is_internship DESC, COALESCE(posted_at, discovered_at) DESC", (since,)).fetchall()
    out = []
    for j in rows:
        if already_applied(conn, j):
            continue
        url = j["url"] or ""
        out.append({
            "job_id": j["id"], "company": j["company"], "title": j["title"], "location": j["location"],
            "url": url, "source": j["source"], "posted_at": j["posted_at"], "internship": bool(j["is_internship"]),
            "employment_type": j["employment_type"], "apply_type": j["apply_type"],
            "needs_account": any(s in url for s in NEEDS_ACCOUNT),
            "linkedin_handoff": linkedin_handoff(url, j["apply_type"]),
            # a board you sign in to that may host the form itself (Indeed Apply): ask `pace` first
            "paced_site": site_for(url) if j["apply_type"] != "offsite" else None,
            "applied_there_before": sorted({a["title"] or "(role not known)" for a in _sent(conn, j["company"])}),
            "description": (j["description"] or "")[:4000],
        })
        if len(out) >= limit:
            break
    return out


def to_markdown(queue: list[dict]) -> str:
    lines = [f"# Apply queue ({len(queue)} postings, built {datetime.now().strftime('%Y-%m-%d %H:%M')})", "",
             "| job | company | role | location | posted | notes |", "|---|---|---|---|---|---|"]
    for q in queue:
        notes = ", ".join(x for x in ("internship" if q["internship"] else "",
                                       "needs an account" if q["needs_account"] else "",
                                       "LinkedIn: you fill the form" if q["linkedin_handoff"] else "",
                                       "applied here before" if q["applied_there_before"] else "") if x)
        lines.append(f"| {q['job_id']} | {q['company']} | [{q['title']}]({q['url']}) | {q['location'] or ''} | "
                     f"{(q['posted_at'] or '')[:10]} | {notes} |")
    return "\n".join(lines) + "\n"


def mark(conn, job_id: int, state: str, *, note: str | None = None, resume: str | None = None) -> None:
    if state not in STATES:
        raise ValueError(f"state must be one of {STATES}")
    job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if job is None:
        raise ValueError(f"no job {job_id}")
    conn.execute("UPDATE jobs SET apply_state=?, apply_note=COALESCE(?, apply_note), "
                 "resume_path=COALESCE(?, resume_path), apply_updated_at=? WHERE id=?",
                 (state, note, resume, db.utcnow(), job_id))
    if state == "applied":
        app = conn.execute("SELECT id FROM applications WHERE job_id=?", (job_id,)).fetchone()
        app_id = app["id"] if app else db.create_application(
            conn, company=db.canonical_company(conn, job["company"]), title=job["title"], location=job["location"],
            url=job["url"], job_id=job_id, origin="claude-apply")
        db.record_status(conn, app_id, "applied", source="manual")
    conn.commit()


def dumps(queue: list[dict]) -> str:
    return json.dumps(queue, indent=2)
