"""Daily job discovery: run the configured searches, respecting the daily cap."""
from __future__ import annotations

import logging
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from . import db
from .config import Config
from .scrapers import SourceBlocked, make_source

log = logging.getLogger(__name__)


def start_of_local_day_utc(tz: str) -> str:
    now = datetime.now(ZoneInfo(tz))
    start = datetime.combine(now.date(), time.min, tzinfo=ZoneInfo(tz))
    return start.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def run(cfg: Config, *, source_name: str = "linkedin", limit: int | None = None, source=None) -> dict:
    d = cfg.discovery
    cap = int(limit or d.get("max_jobs_per_day", 10))
    floor = int(d.get("min_jobs_per_day", 5))
    max_age = int(d.get("max_age_days", 7))
    summary = {"inserted": 0, "seen": 0, "remaining_before": 0, "blocked": None}

    with db.session(cfg.database) as conn:
        already = db.jobs_discovered_since(conn, start_of_local_day_utc(cfg.timezone), source_name)
        remaining = max(0, cap - already)
        summary["remaining_before"] = remaining
        if remaining == 0:
            log.info("Daily cap of %d reached (%d saved today); nothing to do.", cap, already)
            return summary
        if not cfg.searches:
            raise SystemExit("No [[discovery.searches]] configured.")

        run_id = conn.execute("INSERT INTO scrape_runs (source, started_at) VALUES (?, ?)", (source_name, db.utcnow())).lastrowid
        conn.commit()
        src = source or make_source(source_name, d, cfg.base)
        known = lambda ext_id: conn.execute(  # noqa: E731
            "SELECT 1 FROM jobs WHERE source=? AND external_id=?", (source_name, ext_id)).fetchone() is not None
        error = None
        try:
            # Spread the quota across searches so one query doesn't eat the whole day.
            per_search = max(1, -(-remaining // len(cfg.searches)))
            for s in cfg.searches:
                if summary["inserted"] >= remaining:
                    break
                want = min(per_search, remaining - summary["inserted"])
                for job in src.search(s.keywords, s.location, max_age_days=max_age, limit=want, seen=known,
                                      experience=s.experience, job_type=s.job_type, remote=s.remote):
                    summary["seen"] += 1
                    _, inserted = db.upsert_job(conn, job.to_row())
                    if inserted:
                        summary["inserted"] += 1
                        log.info("+ %s | %s | %s | %s | intern=%s | HM=%s", job.title, job.company, job.location,
                                 job.posted_at, job.is_internship, job.hiring_manager or "-")
                    conn.commit()
            # Second pass: if some searches came up short, let the others top up.
            if summary["inserted"] < remaining:
                for s in cfg.searches:
                    left = remaining - summary["inserted"]
                    if left <= 0:
                        break
                    for job in src.search(s.keywords, s.location, max_age_days=max_age, limit=left, seen=known,
                                          experience=s.experience, job_type=s.job_type, remote=s.remote):
                        summary["seen"] += 1
                        _, inserted = db.upsert_job(conn, job.to_row())
                        summary["inserted"] += int(inserted)
                        conn.commit()
        except SourceBlocked as e:
            error = str(e)
            summary["blocked"] = error
            log.warning("%s", e)
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
            raise
        finally:
            if source is None:
                src.close()
            conn.execute("UPDATE scrape_runs SET finished_at=?, seen=?, inserted=?, error=? WHERE id=?",
                         (db.utcnow(), summary["seen"], summary["inserted"], error, run_id))
            conn.commit()

    if already + summary["inserted"] < floor and not summary["blocked"]:
        log.warning("Only %d new jobs today (target %d-%d). Consider broadening searches.",
                    already + summary["inserted"], floor, cap)
    return summary
