from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The one place discovery defaults live. config.toml overrides any of these;
# nothing else in the code carries its own fallback value.
DISCOVERY_DEFAULTS = {
    # Where to look. The sources split the daily cap evenly; one that is blocked or runs short
    # leaves its share to the others.
    # "linkedin" (built-in scraper), "jobspy:indeed", "jobspy:linkedin", ... (python-jobspy),
    # "boards" (the [[discovery.companies]] career boards).
    "sources": ["linkedin"],
    # Optional per-source daily caps inside max_jobs_per_day, e.g. keep LinkedIn low while
    # Indeed and company boards bring the volume: { linkedin = 10, "jobspy:linkedin" = 10 }.
    # LinkedIn jobs count together whichever of the two found them.
    "source_caps": {},
    "max_jobs_per_day": 10,
    "min_jobs_per_day": 5,
    "max_age_days": 7,
    "headless": True,
    "delay_seconds": [4, 9],       # random pause between page loads, in seconds
    "page_timeout_seconds": 45,    # how long to wait for a LinkedIn page to load
    "max_page_loads_per_day": 40,  # LinkedIn pages (searches + job pages) per day, across runs
    "signin_retry_minutes": [1, 2, 3, 4, 5],  # waits before reloading a random sign-in page
    "cooldown_hours": 2,           # back off this long after a real block, doubling on repeat blocks (max 24h)
    "storage_state": "",
    "browser_executable": "",
}

JOBSPY_DEFAULTS = {
    "country": "canada",           # Indeed country site (ca.indeed.com)
    "distance_miles": 50,
    "fetch_description": True,     # one more request per job, but gives the full description
}

BOARDS_DEFAULTS = {
    # Company boards list every opening, so they're filtered here. Empty = keep everything.
    "title_keywords": [],          # keep a job if its title contains any of these words
    "locations": [],               # ... and its location contains any of these
}

ATS_KINDS = ("greenhouse", "lever", "ashby", "workday")

GMAIL_DEFAULTS = {
    "credentials_file": "secrets/gmail_credentials.json",
    "token_file": "secrets/gmail_token.json",
    "query": '(subject:(application OR applying OR applied OR interview OR assessment OR offer OR "next steps" OR candidacy OR position) OR from:(greenhouse.io OR lever.co OR myworkday.com OR workday.com OR smartrecruiters.com OR icims.com OR ashbyhq.com OR jobvite.com OR successfactors.com OR taleo.net OR linkedin.com)) -category:promotions',
    "initial_lookback": "180d",     # first sync (or --full): how far back to read
    "incremental_lookback": "2d",   # later syncs: everything since the last sync, plus this much overlap
    "max_messages": 500,
    # Gmail limits API cost per user per minute. Each message fetch is paced to stay
    # under it, and rate-limit errors are retried with exponential backoff.
    "requests_per_second": 1,
    "max_retries": 5,
    # If Gmail still refuses after the quick retries, wait this many minutes before each
    # further try, then stop cleanly (the next run resumes).
    "cooldown_minutes": [1, 2, 3, 4, 5],
}

WEB_DEFAULTS = {"host": "127.0.0.1", "port": 8000}


def lookback_days(value: str) -> int:
    """'2d', '6m' or '1y' (Gmail's newer_than units) as a number of days."""
    m = re.fullmatch(r"\s*(\d+)\s*([dmy])\s*", str(value))
    if not m:
        raise ValueError(f"Lookback {value!r} must look like '2d', '6m' or '1y'")
    return int(m[1]) * {"d": 1, "m": 30, "y": 365}[m[2]]


def _merge(section: str, given: dict, defaults: dict, source: str) -> dict:
    unknown = set(given) - set(defaults)
    if unknown:
        raise ValueError(f"Unknown [{section}] setting(s) in {source}: {', '.join(sorted(unknown))}")
    return {**defaults, **given}


@dataclass
class Search:
    keywords: str
    location: str = ""
    experience: list[str] = field(default_factory=list)
    job_type: list[str] = field(default_factory=list)
    remote: list[str] = field(default_factory=list)


@dataclass
class Config:
    base: Path
    database: Path
    discovery: dict
    searches: list[Search]
    gmail: dict
    web: dict
    timezone: str = "America/Toronto"

    def path(self, p: str) -> Path:
        q = Path(p)
        return q if q.is_absolute() else self.base / q


def load(path: str | os.PathLike | None = None) -> Config:
    path = Path(path or os.environ.get("JOBTRACKER_CONFIG") or ROOT / "config.toml")
    if not path.exists():
        path = ROOT / "config.example.toml"
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    unknown = set(raw) - {"database", "timezone", "discovery", "gmail", "web"}
    if unknown:
        raise ValueError(f"Unknown top-level setting(s) in {path.name}: {', '.join(sorted(unknown))}")
    base = path.resolve().parent
    disc = dict(raw.get("discovery", {}))
    searches = [Search(**s) for s in disc.pop("searches", [])]
    jobspy = _merge("discovery.jobspy", disc.pop("jobspy", {}), JOBSPY_DEFAULTS, path.name)
    boards = _merge("discovery.boards", disc.pop("boards", {}), BOARDS_DEFAULTS, path.name)
    from .scrapers.boards import normalise_company

    companies = [normalise_company(c) for c in disc.pop("companies", [])]
    disc = _merge("discovery", disc, DISCOVERY_DEFAULTS, path.name)
    disc.update(jobspy=jobspy, boards=boards, companies=companies)
    if not disc["sources"]:
        raise ValueError('discovery.sources is empty, so discover has nothing to run. '
                         'List at least one, e.g. sources = ["boards", "jobspy:indeed", "jobspy:linkedin"]')
    for s in [*disc["sources"], *disc["source_caps"]]:
        if s not in ("linkedin", "boards") and not s.startswith("jobspy:"):
            raise ValueError(f"Unknown discovery source {s!r}: use linkedin, boards or jobspy:<site>")
    for c in companies:
        if c["ats"] not in ATS_KINDS:
            raise ValueError(f"[[discovery.companies]] entry {c} has ats = {c['ats']!r}; use one of {ATS_KINDS}")
    if "boards" in disc["sources"] and not companies:
        raise ValueError('discovery.sources includes "boards" but no [[discovery.companies]] are listed')
    if any(float(m) < 0 for m in disc["signin_retry_minutes"]):
        raise ValueError("discovery.signin_retry_minutes must be a list of minutes >= 0")
    lo, hi = (float(x) for x in disc["delay_seconds"])
    if not 0 <= lo <= hi:
        raise ValueError("discovery.delay_seconds must be [min, max] with 0 <= min <= max")
    gmail = _merge("gmail", raw.get("gmail", {}), GMAIL_DEFAULTS, path.name)
    for key in ("initial_lookback", "incremental_lookback"):
        lookback_days(gmail[key])  # fail early on a typo
    if any(float(m) <= 0 for m in gmail["cooldown_minutes"]):
        raise ValueError("gmail.cooldown_minutes must be a list of positive numbers")
    db = Path(os.environ.get("JOBTRACKER_DB") or raw.get("database", "data/jobtracker.db"))
    return Config(
        base=base,
        database=db if db.is_absolute() else base / db,
        discovery=disc,
        searches=searches,
        gmail=gmail,
        web=_merge("web", raw.get("web", {}), WEB_DEFAULTS, path.name),
        timezone=raw.get("timezone", "America/Toronto"),
    )
