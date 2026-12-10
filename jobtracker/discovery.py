"""Daily job discovery: run the configured searches, respecting the daily cap."""
from __future__ import annotations

import logging
import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db
from .config import Config, Search
from .scrapers import JobPosting, PageBudgetExhausted, SourceBlocked, make_source
from .scrapers.base import mentions_internship

log = logging.getLogger(__name__)


def start_of_local_day_utc(tz: str) -> str:
    now = datetime.now(ZoneInfo(tz))
    start = datetime.combine(now.date(), time.min, tzinfo=ZoneInfo(tz))
    return start.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def split_quota(total: int, n: int) -> list[int]:
    """Divide `total` over `n` searches as evenly as possible: (10, 3) -> [4, 3, 3]."""
    base, extra = divmod(total, n)
    return [base + (1 if i < extra else 0) for i in range(n)]


# [[discovery.searches]] job_type codes -> employment types as the sites write them, minus
# anything that isn't a letter ("Full-time" and JobSpy's "Fulltime" both become "fulltime").
JOB_TYPE_NAMES = {"F": "fulltime", "P": "parttime", "C": "contract", "T": "temporary", "I": "internship",
                  "V": "volunteer"}
# remote codes: 1 on-site, 2 remote, 3 hybrid
WORKPLACE_CODES = (("hybrid", "3"), ("remote", "2"), ("on-?site|in[- ]?person|in[- ]office", "1"))


def mismatch(job: JobPosting, s: Search) -> str | None:
    """Why `job` doesn't fit search `s`, or None if it does. Sites treat search filters as hints
    (Indeed takes one job type at most and matches keywords loosely, so "IT intern" brings back
    IT Support Analyst roles), so each result is checked against the search before it's saved.
    A field the site left blank passes."""
    if mentions_internship(s.keywords) and not job.is_internship:
        return "not an internship"
    wanted = {JOB_TYPE_NAMES[t] for t in s.job_type if t in JOB_TYPE_NAMES}
    if wanted and job.employment_type and not ("I" in s.job_type and job.is_internship):
        types = {re.sub(r"[^a-z]", "", t.lower()) for t in job.employment_type.split(",")}
        known = types & set(JOB_TYPE_NAMES.values())
        if known and not known & wanted:
            return f"employment type {job.employment_type}"
    if s.remote and not {"1", "2", "3"} <= set(s.remote) and job.workplace_type:
        code = next((c for pat, c in WORKPLACE_CODES if re.search(pat, job.workplace_type, re.I)), None)
        if code and code not in s.remote:
            return f"workplace {job.workplace_type}"
    return None


def _site(source_name: str) -> str:
    """The site a source talks to. "linkedin" and "jobspy:linkedin" both hit LinkedIn from the
    same IP, so a block on one pauses both."""
    return source_name.split(":")[-1]


def _cooldown_until(conn, source_name: str) -> datetime | None:
    v = db.get_state(conn, f"cooldown_until:{_site(source_name)}")
    return datetime.fromisoformat(v) if v else None


def _start_cooldown(conn, source_name: str, base_hours: float) -> datetime:
    """Back off after a block: base_hours, then twice that if blocked again on the next try, up to a day."""
    key = f"block_streak:{_site(source_name)}"
    streak = int(db.get_state(conn, key) or 0) + 1
    hours = min(base_hours * 2 ** (streak - 1), max(base_hours, 24))
    until = (datetime.now(timezone.utc) + timedelta(hours=hours)).replace(microsecond=0)
    db.set_state(conn, key, str(streak))
    db.set_state(conn, f"cooldown_until:{_site(source_name)}", until.isoformat())
    return until


def misfits(conn, searches: list[Search]) -> list[tuple[dict, str]]:
    """Saved jobs that the current searches wouldn't save, with the reason. A job is checked
    against every search with its keywords and kept if any of them accepts it. Jobs you've
    acted on (an apply state or an application) and company-board jobs (no keywords) are kept."""
    fields = [f for f in JobPosting.__dataclass_fields__ if f != "extra"]
    out = []
    for r in conn.execute("SELECT * FROM jobs WHERE apply_state IS NULL AND coalesce(search_keywords, '') != '' "
                          "AND id NOT IN (SELECT job_id FROM applications WHERE job_id IS NOT NULL) ORDER BY id"):
        job = JobPosting(**{f: r[f] for f in fields if f in r.keys()})
        reasons = [mismatch(job, s) for s in searches if s.keywords == r["search_keywords"]]
        if not reasons:
            out.append((dict(r), "its search is no longer configured"))
        elif None not in reasons:
            out.append((dict(r), reasons[0]))
    return out


def prune(conn, searches: list[Search], *, dry_run: bool = False) -> dict:
    """Delete saved jobs that don't fit the current searches (see misfits)."""
    found = misfits(conn, searches)
    for job, why in found:
        log.info("%s %s | %s (%s)", "would remove" if dry_run else "removed", job["title"], job["company"], why)
    if found and not dry_run:
        ids = [(j["id"],) for j, _ in found]
        conn.executemany("DELETE FROM job_aliases WHERE job_id=?", ids)
        conn.executemany("DELETE FROM jobs WHERE id=?", ids)
        conn.commit()
    return {"removed" if not dry_run else "would_remove": len(found)}


def _empty_summary() -> dict:
    return {"inserted": 0, "seen": 0, "duplicates": 0, "rejected": 0, "remaining_before": 0, "blocked": None,
            "page_loads": 0}


def _add(total: dict | None, s: dict) -> dict:
    if total is None:
        return dict(s)
    for k in ("inserted", "seen", "duplicates", "rejected", "page_loads"):
        total[k] = total.get(k, 0) + s.get(k, 0)
    total["blocked"] = s["blocked"] or total["blocked"]
    return total


def run_all(cfg: Config, *, limit: int | None = None) -> dict:
    """Run every configured source, splitting the day's cap between them the way run() splits a
    source's share between its searches: 40 over two sources is 20 each. A source that brings
    fewer than its share (out of postings, blocked, cooling down, at its source_caps limit or
    out of page loads) drops out, and what it left is split over the others, round after round."""
    per_source: dict[str, dict] = {}
    cap_total = int(limit or cfg.discovery["max_jobs_per_day"])
    active = list(cfg.discovery["sources"])
    while active:
        with db.session(cfg.database) as conn:
            left = cap_total - db.jobs_discovered_since(conn, start_of_local_day_utc(cfg.timezone))
        if left <= 0:
            break
        still_active = []
        for name, want in zip(active, split_quota(left, len(active))):
            if want == 0:
                still_active.append(name)
                continue
            s = run(cfg, source_name=name, limit=limit, quota=want, warn_floor=False)
            per_source[name] = _add(per_source.get(name), s)
            if s["inserted"] >= want:
                still_active.append(name)
            else:
                log.info("%s brought %d of its %d; the rest goes to the other sources.", name, s["inserted"], want)
        active = still_active
    for name in cfg.discovery["sources"]:  # list every source, including ones with nothing left to do
        per_source.setdefault(name, _empty_summary())
    total = {"inserted": sum(s["inserted"] for s in per_source.values()), "sources": per_source}
    with db.session(cfg.database) as conn:
        today = db.jobs_discovered_since(conn, start_of_local_day_utc(cfg.timezone))
    floor = min(int(cfg.discovery["min_jobs_per_day"]), cap_total)   # --limit below the floor lowers the target
    if today >= cap_total and total["inserted"] == 0:
        log.info("Today's cap of %d is already met (%d saved today). Use --limit with a higher number "
                 "or raise max_jobs_per_day to look for more.", cap_total, today)
    elif today < floor:
        log.warning("Only %d new jobs today (target %d-%d). Consider broadening searches or adding sources.",
                    today, floor, cap_total)
    return total


def run(cfg: Config, *, source_name: str = "linkedin", limit: int | None = None, source=None,
        quota: int | None = None, warn_floor: bool = True) -> dict:
    """Save up to `quota` new jobs from one source (default: whatever is left of the day's cap)."""
    d = cfg.discovery
    cap = int(limit or d["max_jobs_per_day"])
    floor = min(int(d["min_jobs_per_day"]), cap)
    max_age = int(d["max_age_days"])
    page_budget = int(d["max_page_loads_per_day"])
    cooldown_hours = float(d["cooldown_hours"])
    summary = _empty_summary()

    with db.session(cfg.database) as conn:
        already = db.jobs_discovered_since(conn, start_of_local_day_utc(cfg.timezone))  # all sources share the cap
        remaining = max(0, cap - already)
        source_cap = d.get("source_caps", {}).get(source_name)
        if source_cap is not None:  # e.g. keep LinkedIn's share small
            mine = db.jobs_discovered_since(conn, start_of_local_day_utc(cfg.timezone), source_name.split(":")[-1])
            remaining = min(remaining, max(0, int(source_cap) - mine))
        if quota is not None:  # this source's share when several split the day
            remaining = min(remaining, quota)
        summary["remaining_before"] = remaining
        if remaining == 0:
            log.info("Daily cap reached for %s (%d saved today in total); nothing to do.", source_name, already)
            return summary
        until = _cooldown_until(conn, source_name)
        if until and datetime.now(timezone.utc) < until:
            summary["blocked"] = f"Cooling down after a block until {until.isoformat()}."
            log.warning("%s Not contacting %s.", summary["blocked"], _site(source_name))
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
        error = None
        rejected: dict[int, set[str]] = {}  # per search: postings that didn't fit it, so they aren't fetched twice

        def run_search(i: int, want: int) -> int:
            s, got = searches[i], 0
            skip = rejected.setdefault(i, set())
            known = lambda ext_id: ext_id in skip or db.job_known(conn, db_source, ext_id)  # noqa: E731
            while got < want:
                asked, yielded, dups = want - got, 0, 0
                for job in src.search(s.keywords, s.location, max_age_days=max_age, limit=asked, seen=known,
                                      experience=s.experience, job_type=s.job_type, remote=s.remote):
                    yielded += 1
                    summary["seen"] += 1
                    why = mismatch(job, s)
                    if why:
                        skip.add(job.external_id)
                        dups += 1  # like a copy, it used up part of what was asked for
                        summary["rejected"] += 1
                        log.info("- %s | %s (%s; doesn't fit %r)", job.title, job.company, why, s.keywords)
                        continue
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
                # Copies and misfits used up part of what was asked for. They're now known, so ask
                # again for the rest; stop when the source ran out or nothing was skipped.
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
                    got = run_search(i, want)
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
                db.set_state(conn, f"block_streak:{_site(source_name)}", "0")  # a clean run resets the backoff
            conn.execute("UPDATE scrape_runs SET finished_at=?, seen=?, inserted=?, page_loads=?, error=? WHERE id=?",
                         (db.utcnow(), summary["seen"], summary["inserted"], summary["page_loads"], error, run_id))
            conn.commit()

    if warn_floor and already + summary["inserted"] < floor and not summary["blocked"]:
        log.warning("Only %d new jobs today (target %d-%d). Consider broadening searches.",
                    already + summary["inserted"], floor, cap)
    return summary
