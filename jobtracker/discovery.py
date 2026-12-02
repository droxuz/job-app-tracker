"""Daily job discovery: run the configured searches, respecting the daily cap."""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db
from .config import Config
from .scrapers import PageBudgetExhausted, SourceBlocked, make_source

log = logging.getLogger(__name__)


def start_of_local_day_utc(tz: str) -> str:
    now = datetime.now(ZoneInfo(tz))
    start = datetime.combine(now.date(), time.min, tzinfo=ZoneInfo(tz))
    return start.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def split_quota(total: int, n: int) -> list[int]:
    """Divide `total` over `n` searches as evenly as possible: (10, 3) -> [4, 3, 3]."""
    base, extra = divmod(total, n)
    return [base + (1 if i < extra else 0) for i in range(n)]


def _cooldown_until(conn, source_name: str) -> datetime | None:
    v = db.get_state(conn, f"cooldown_until:{source_name}")
    return datetime.fromisoformat(v) if v else None


def _start_cooldown(conn, source_name: str, base_hours: float) -> datetime:
    """Back off after a block: base_hours, then twice that if blocked again on the next try, up to a week."""
    key = f"block_streak:{source_name}"
    streak = int(db.get_state(conn, key) or 0) + 1
    hours = min(base_hours * 2 ** (streak - 1), 7 * 24)
    until = (datetime.now(timezone.utc) + timedelta(hours=hours)).replace(microsecond=0)
    db.set_state(conn, key, str(streak))
    db.set_state(conn, f"cooldown_until:{source_name}", until.isoformat())
    return until


def run(cfg: Config, *, source_name: str = "linkedin", limit: int | None = None, source=None) -> dict:
    d = cfg.discovery
    cap = int(limit or d.get("max_jobs_per_day", 10))
    floor = int(d.get("min_jobs_per_day", 5))
    max_age = int(d.get("max_age_days", 7))
    page_budget = int(d.get("max_page_loads_per_day", 40))
    cooldown_hours = float(d.get("cooldown_hours", 24))
    summary = {"inserted": 0, "seen": 0, "remaining_before": 0, "blocked": None, "page_loads": 0}

    with db.session(cfg.database) as conn:
        already = db.jobs_discovered_since(conn, start_of_local_day_utc(cfg.timezone), source_name)
        remaining = max(0, cap - already)
        summary["remaining_before"] = remaining
        if remaining == 0:
            log.info("Daily cap of %d reached (%d saved today); nothing to do.", cap, already)
            return summary
        if not cfg.searches:
            raise SystemExit("No [[discovery.searches]] configured.")
        until = _cooldown_until(conn, source_name)
        if until and datetime.now(timezone.utc) < until:
            summary["blocked"] = f"Cooling down after a block until {until.isoformat()}."
            log.warning("%s Not contacting %s.", summary["blocked"], source_name)
            return summary
        pages_left = page_budget - db.page_loads_since(conn, start_of_local_day_utc(cfg.timezone), source_name)
        if pages_left <= 0:
            log.info("Page-load budget of %d used up today; nothing to do.", page_budget)
            return summary

        run_id = conn.execute("INSERT INTO scrape_runs (source, started_at) VALUES (?, ?)", (source_name, db.utcnow())).lastrowid
        conn.commit()
        src = source or make_source(source_name, d, cfg.base)
        if hasattr(src, "max_page_loads"):
            src.max_page_loads = pages_left
        known = lambda ext_id: conn.execute(  # noqa: E731
            "SELECT 1 FROM jobs WHERE source=? AND external_id=?", (source_name, ext_id)).fetchone() is not None
        error = None
        def run_search(s, want: int) -> int:
            got = 0
            for job in src.search(s.keywords, s.location, max_age_days=max_age, limit=want, seen=known,
                                  experience=s.experience, job_type=s.job_type, remote=s.remote):
                summary["seen"] += 1
                _, inserted = db.upsert_job(conn, job.to_row())
                conn.commit()
                if inserted:
                    got += 1
                    summary["inserted"] += 1  # counted now, in case a block or the budget ends the search early
                    log.info("+ %s | %s | %s | %s | intern=%s | HM=%s", job.title, job.company, job.location,
                             job.posted_at, job.is_internship, job.hiring_manager or "-")
                    if got >= want:
                        break
            return got

        try:
            # Split the day's quota evenly (10 over 3 searches -> 4, 3, 3). A search
            # that returns fewer than it was asked for has run out of new postings;
            # its shortfall is re-split over the searches that still have some,
            # round after round, until the quota is met or every search is out.
            active = list(range(len(cfg.searches)))
            while active and summary["inserted"] < remaining:
                shares = split_quota(remaining - summary["inserted"], len(active))
                still_active = []
                for i, want in zip(active, shares):
                    if want == 0:
                        still_active.append(i)
                        continue
                    got = run_search(cfg.searches[i], want)
                    if got >= want:
                        still_active.append(i)
                    else:
                        log.info("Search %r ran out of new postings (%d of %d).", cfg.searches[i].keywords, got, want)
                active = still_active
        except PageBudgetExhausted as e:
            log.info("%s", e)
        except SourceBlocked as e:
            until = _start_cooldown(conn, source_name, cooldown_hours)
            error = f"{e} Paused until {until.isoformat()}."
            summary["blocked"] = error
            log.warning("%s", error)
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
            raise
        finally:
            if source is None:
                src.close()
            summary["page_loads"] = int(getattr(src, "page_loads", 0))
            if error is None:
                db.set_state(conn, f"block_streak:{source_name}", "0")  # a clean run resets the backoff
            conn.execute("UPDATE scrape_runs SET finished_at=?, seen=?, inserted=?, page_loads=?, error=? WHERE id=?",
                         (db.utcnow(), summary["seen"], summary["inserted"], summary["page_loads"], error, run_id))
            conn.commit()

    if already + summary["inserted"] < floor and not summary["blocked"]:
        log.warning("Only %d new jobs today (target %d-%d). Consider broadening searches.",
                    already + summary["inserted"], floor, cap)
    return summary
