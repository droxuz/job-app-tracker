"""Auto-apply hook (not implemented yet).

The plan: an Applier takes a job row and your profile, fills the application,
and returns an ApplyResult. `python -m jobtracker apply --job-id N --dry-run`
already wires the plumbing: it picks the applier for the job's source, calls it,
and on success records an 'applied' status event with source='auto-apply'.
Nothing is ever submitted unless an Applier is registered AND --submit is passed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class ApplyResult:
    submitted: bool
    message: str = ""
    confirmation_url: str | None = None
    answers: dict = field(default_factory=dict)  # what was filled in, for your review


class Applier(Protocol):
    source: str

    def can_apply(self, job: dict) -> bool: ...

    def apply(self, job: dict, profile: dict, *, submit: bool = False) -> ApplyResult: ...


APPLIERS: dict[str, Applier] = {}


def register(applier: Applier) -> None:
    APPLIERS[applier.source] = applier


def apply_to_job(conn, job_id: int, profile: dict, *, submit: bool = False) -> ApplyResult:
    from .. import db

    job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if job is None:
        raise ValueError(f"no job {job_id}")
    applier = APPLIERS.get(job["source"])
    if applier is None or not applier.can_apply(dict(job)):
        return ApplyResult(False, f"No auto-apply support for {job['source']} yet.")
    result = applier.apply(dict(job), profile, submit=submit)
    if result.submitted:
        app = conn.execute("SELECT id FROM applications WHERE job_id=?", (job_id,)).fetchone()
        app_id = app["id"] if app else db.create_application(
            conn, company=job["company"], title=job["title"], location=job["location"], url=job["url"],
            job_id=job_id, origin="auto-apply")
        db.record_status(conn, app_id, "applied", source="auto-apply")
        conn.commit()
    return result
