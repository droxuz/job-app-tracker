"""Job boards through the python-jobspy library (pip install python-jobspy).

Configured as "jobspy:<site>" in [discovery] sources, e.g. "jobspy:indeed". Each site is
its own source, so a block on one doesn't pause the others. Jobs are stored under the
site's own name, so "jobspy:linkedin" results are recognised as the same jobs the
built-in LinkedIn scraper finds.

Heads-up: JobSpy makes its requests look like a regular browser, and Indeed's and
LinkedIn's terms forbid scraping. JobSpy supports proxies; this tracker doesn't use
them. A rate-limit error is treated like any other block: discovery pauses that source.
"""
from __future__ import annotations

import logging
import math
import re
from datetime import date, datetime, timezone
from typing import Callable, Iterator

from .base import JobPosting, SourceBlocked

log = logging.getLogger(__name__)

# LinkedIn-style codes used in [[discovery.searches]] job_type -> JobSpy job types.
JOB_TYPES = {"F": "fulltime", "P": "parttime", "C": "contract", "T": "temporary", "I": "internship",
             "V": "volunteer"}
ID_PREFIX = {"linkedin": "li-"}  # strip so ids match the built-in LinkedIn scraper's


def _v(x):
    """pandas gives NaN/NaT/None for missing values."""
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return None
    if type(x).__name__ in ("NaTType", "NAType"):
        return None
    return x if x != "" else None


def _posted(v) -> str | None:
    v = _v(v)
    if v is None:
        return None
    if isinstance(v, datetime):
        d = v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    elif isinstance(v, date):
        d = datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    else:
        d = datetime.fromisoformat(str(v)[:10]).replace(tzinfo=timezone.utc)
    return d.replace(microsecond=0).isoformat()


def _salary(r: dict) -> str | None:
    lo, hi = _v(r.get("min_amount")), _v(r.get("max_amount"))
    if lo is None and hi is None:
        return None
    rng = "-".join(f"{float(v):,.0f}" for v in (lo, hi) if v is not None)
    return " ".join(x for x in (_v(r.get("currency")), rng,
                                f"/{_v(r.get('interval'))}" if _v(r.get("interval")) else None) if x)


def to_posting(site: str, r: dict, keywords: str) -> JobPosting:
    ext = str(_v(r.get("id")) or r.get("job_url"))
    prefix = ID_PREFIX.get(site)
    if prefix and ext.startswith(prefix):
        ext = ext[len(prefix):]
    jt = _v(r.get("job_type"))
    remote = _v(r.get("is_remote"))
    return JobPosting(
        source=site, external_id=ext, title=str(r.get("title") or ""), company=str(_v(r.get("company")) or ""),
        url=_v(r.get("job_url")), location=_v(r.get("location")), posted_at=_posted(r.get("date_posted")),
        employment_type=", ".join(t.strip().capitalize() for t in str(jt).split(",")) if jt else None,
        seniority=_v(r.get("job_level")), description=_v(r.get("description")), search_keywords=keywords,
        company_url=_v(r.get("company_url_direct")) or _v(r.get("company_url")),
        workplace_type="Remote" if remote is True else _v(r.get("work_from_home_type")), salary=_salary(r),
        industries=_v(r.get("company_industry")), job_function=_v(r.get("job_function")),
        apply_type="offsite" if _v(r.get("job_url_direct")) else None,
        extra={"job_url_direct": _v(r.get("job_url_direct")), "emails": _v(r.get("emails"))},
    )


def _scrape_jobs(**kw):
    try:
        from jobspy import scrape_jobs
    except ImportError as e:
        raise SystemExit("JobSpy isn't installed. Run: pip install python-jobspy") from e
    return scrape_jobs(**kw)


class JobSpySource:
    def __init__(self, site: str, *, country: str = "canada", distance_miles: int = 50,
                 fetch_description: bool = True, scrape: Callable[..., object] | None = None):
        self.site = site
        self.name = site
        self.country = country
        self.distance = distance_miles
        self.fetch_description = fetch_description
        self.scrape = scrape or _scrape_jobs
        self.page_loads = 0

    def search(self, keywords: str, location: str, *, max_age_days: int = 7, limit: int = 10,
               seen: Callable[[str], bool] = lambda _id: False, experience=(), job_type=(), remote=(),
               ) -> Iterator[JobPosting]:
        types = {JOB_TYPES[t] for t in job_type if t in JOB_TYPES}
        df = self.scrape(
            site_name=[self.site], search_term=keywords, location=location or None, distance=self.distance,
            is_remote="2" in remote and len(remote) == 1, job_type=types.pop() if len(types) == 1 else None,
            results_wanted=min(max(limit * 3, 10), 50), hours_old=max_age_days * 24, country_indeed=self.country,
            description_format="markdown", fetch_description=self.fetch_description, verbose=0,
        )
        self.page_loads += 1
        errors = (getattr(df, "attrs", {}) or {}).get("errors") or {}
        for site, msg in errors.items():
            text = str(msg)
            if re.search(r"\b429\b|rate.?limit|too many requests|blocked", text, re.I):
                raise SourceBlocked(f"JobSpy {site}: {text}")
            log.warning("JobSpy %s: %s", site, text)
        rows = df.to_dict("records") if hasattr(df, "to_dict") else list(df)
        n = 0
        for r in rows:
            if n >= limit:
                return
            p = to_posting(self.site, r, keywords)
            if not p.title or seen(p.external_id):
                continue
            n += 1
            yield p

    def close(self) -> None:
        pass
