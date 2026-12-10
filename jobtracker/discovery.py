"""Daily job discovery: run the configured searches, respecting the daily cap."""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db
from .config import Config, Search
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
    """Back off after a block: base_hours, then twice that if blocked again on the next try, up to a day."""
    key = f"block_streak:{source_name}"
    streak = int(db.get_state(conn, key) or 0) + 1
    hours = min(base_hours * 2 ** (streak - 1), max(base_hours, 24))
    until = (datetime.now(timezone.utc) + timedelta(hours=hours)).replace(microsecond=0)
    db.set_state(conn, key, str(streak))
    db.set_state(conn, f"cooldown_until:{source_name}", until.isoformat())
    return until


def run_all(cfg: Config, *, limit: int | None = None) -> dict:
    """Run each configured source in order until the day's cap is met. Sources share the cap;
    one that is blocked or cooling down is skipped and the next one carries on."""
    per_source = {}
    cap_total = int(limit or cfg.discovery["max_jobs_per_day"])
    for name in cfg.discovery["sources"]:
        per_source[name] = run(cfg, source_name=name, limit=limit, warn_floor=False)
        with db.session(cfg.database) as conn:
            if db.jobs_discovered_since(conn, start_of_local_day_utc(cfg.timezone)) >= cap_total:
                break
    total = {"inserted": sum(s["inserted"] for s in per_source.values()), "sources": per_source}
    with db.session(cfg.database) as conn:
        today = db.jobs_discovered_since(conn, start_of_local_day_utc(cfg.timezone))
    cap = int(limit or cfg.discovery["max_jobs_per_day"])
    floor = min(int(cfg.discovery["min_jobs_per_day"]), cap)   # --limit below the floor lowers the target
    if today >= cap and total["inserted"] == 0:
        log.info("Today's cap of %d is already met (%d saved today). Use --limit with a higher number "
                 "or raise max_jobs_per_day to look for more.", cap, today)
    elif today < floor:
        log.warning("Only %d new jobs today (target %d-%d). Consider broadening searches or adding sources.",
                    today, floor, cap)
    return total


def run(cfg: Config, *, source_name: str = "linkedin", limit: int | None = None, source=None,
        warn_floor: bool = True) -> dict:
    d = cfg.discovery
    cap = int(limit or d["max_jobs_per_day"])
    floor = min(int(d["min_jobs_per_day"]), cap)
    max_age = int(d["max_age_days"])
    page_budget = int(d["max_page_loads_per_day"])
    cooldown_hours = float(d["cooldown_hours"])
    summary = {"inserted": 0, "seen": 0, "duplicates": 0, "remaining_before": 0, "blocked": None, "page_loads": 0}

    with db.session(cfg.database) as conn:
        already = db.jobs_discovered_since(conn, start_of_local_day_utc(cfg.timezone))  # all sources share the cap
        remaining = max(0, cap - already)
        source_cap = d.get("source_caps", {}).get(source_name)
        if source_cap is not None:  # e.g. keep LinkedIn's share small
            mine = db.jobs_discovered_since(conn, start_of_local_day_utc(cfg.timezone), source_name.split(":")[-1])
            remaining = min(remaining, max(0, int(source_cap) - mine))
        summary["remaining_before"] = remaining
        if remaining == 0:
            log.info("Daily cap reached for %s (%d saved today in total); nothing to do.", source_name, already)
            return summary
        until = _cooldown_until(conn, source_name)
        if until and datetime.now(timezone.utc) < until:
            summary["blocked"] = f"Cooling down after a block until {until.isoformat()}."
            log.warning("%s Not contacting %s.", summary["blocked"], source_name)
            return summary
        pages_left = page_budget - db.page_loads_since(conn, start_of_local_day_utc(cfg.timezone), source_name)
        if pages_left <= 0:
            log.info("Page-load budget of %d used up today; nothing to do.", page_budget)
            return summary

        uses_searches = getattr(source, "uses_searches", True) if source else source_name != "boards"
        searches = cfg.searches if uses_searches else [Search("", "")]  # boards filter on their own settings
        if not searches:
            raise SystemExit("No [[discovery.searches]] configured.")

        run_id = conn.execute("INSERT INTO scrape_runs (source, started_at) VALUES (?, ?)", (source_name, db.utcnow())).lastrowid
        conn.commit()
        src = source or make_source(source_name, d, cfg.base)
        db_source = getattr(src, "name", source_name)
        if hasattr(src, "max_page_loads"):
            src.max_page_loads = pages_left
        known = lambda ext_id: db.job_known(conn, db_source, ext_id)  # noqa: E731
        error = None
        def run_search(s, want: int) -> int:
            got = 0
            while got < want:
                asked, yielded, dups = want - got, 0, 0
                for job in src.search(s.keywords, s.location, max_age_days=max_age, limit=asked, seen=known,
                                      experience=s.experience, job_type=s.job_type, remote=s.remote):
                    yielded += 1
                    summary["seen"] += 1
                    row = job.to_row()
                    dup = db.find_duplicate_job(conn, row)
                    if dup:  # same posting already saved from another site
                        db.record_duplicate(conn, dup, row)
                        conn.commit()
                        dups += 1
                        summary["duplicates"] += 1
                        log.info("= %s | %s (already saved from another source)", job.title, job.company)
                        continue
                    _, inserted = db.upsert_job(conn, row)
                    conn.commit()
                    if inserted:
                        got += 1
                        summary["inserted"] += 1  # counted now, in case a block or the budget ends the search early
                        log.info("+ %s | %s | %s | %s | intern=%s | HM=%s", job.title, job.company, job.location,
                                 job.posted_at, job.is_internship, job.hiring_manager or "-")
                        if got >= want:
                            break
                # Copies used up part of what was asked for. They're now known, so ask again for
                # the rest; stop when the source ran out or nothing was a copy.
                if yielded < asked or not dups:
                    break
            return got

        try:
            # Split the day's quota evenly (10 over 3 searches -> 4, 3, 3). A search
            # that returns fewer than it was asked for has run out of new postings;
            # its shortfall is re-split over the searches that still have some,
            # round after round, until the quota is met or every search is out.
            active = list(range(len(searches)))
            while active and summary["inserted"] < remaining:
                shares = split_quota(remaining - summary["inserted"], len(active))
                still_active = []
                for i, want in zip(active, shares):
                    if want == 0:
                        still_active.append(i)
                        continue
                    got = run_search(searches[i], want)
                    if got >= want:
                        still_active.append(i)
                    else:
                        log.info("Search %r ran out of new postings (%d of %d).", searches[i].keywords, got, want)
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

    if warn_floor and already + summary["inserted"] < floor and not summary["blocked"]:
        log.warning("Only %d new jobs today (target %d-%d). Consider broadening searches.",
                    already + summary["inserted"], floor, cap)
    return summary
