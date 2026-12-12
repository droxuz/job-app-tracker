"""Job boards through python-jobspy, configured as "jobspy:<site>" (e.g. "jobspy:indeed").

Each site is its own source so a block on one doesn't pause the others, and jobs are stored
under the site's own name so "jobspy:linkedin" results match the built-in LinkedIn scraper's.
Indeed's and LinkedIn's terms forbid scraping; a rate-limit error pauses the source like any block.
"""
from __future__ import annotations

import logging
import math
import re
from datetime import date, datetime, timezone
from typing import Callable, Iterator

from .base import JobPosting, SourceBlocked, salary_text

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
    lo, hi = (None if v is None else float(v) for v in (_v(r.get("min_amount")), _v(r.get("max_amount"))))
    return salary_text(lo, hi, _v(r.get("currency")), _v(r.get("interval")))


def to_posting(site: str, r: dict, keywords: str) -> JobPosting:
    ext = str(_v(r.get("id")) or r.get("job_url"))
    prefix = ID_PREFIX.get(site)
    if prefix and ext.startswith(prefix):
        ext = ext[len(prefix):]
    jt = _v(r.get("job_type"))
    direct = _v(r.get("job_url_direct"))
    return JobPosting(
        source=site, external_id=ext, title=str(r.get("title") or ""), company=str(_v(r.get("company")) or ""),
        url=_v(r.get("job_url")), location=_v(r.get("location")), posted_at=_posted(r.get("date_posted")),
        employment_type=", ".join(t.strip().capitalize() for t in str(jt).split(",")) if jt else None,
        seniority=_v(r.get("job_level")), description=_v(r.get("description")), search_keywords=keywords,
        company_url=_v(r.get("company_url_direct")) or _v(r.get("company_url")),
        workplace_type="Remote" if _v(r.get("is_remote")) is True else _v(r.get("work_from_home_type")),
        salary=_salary(r), industries=_v(r.get("company_industry")), job_function=_v(r.get("job_function")),
        apply_type="offsite" if direct else None,
        extra={"job_url_direct": direct, "emails": _v(r.get("emails"))},
    )


def _scrape_jobs(**kw):
    try:
        from jobspy import scrape_jobs
    except ImportError as e:
        raise SystemExit("JobSpy isn't installed. Run: pip install python-jobspy") from e
    return scrape_jobs(**kw)


class JobSpySource:
    def __init__(self, site: str, *, country: str = "canada", distance_miles: int = 50,
                 fetch_description: bool = True, max_results_per_search: int = 150,
                 scrape: Callable[..., object] | None = None):
        self.site = self.name = site
        self.max_results = max(int(max_results_per_search), 1)
        self.country = country
        self.distance = distance_miles
        self.fetch_description = fetch_description
        self.scrape = scrape or _scrape_jobs
        self.page_loads = 0

    def search(self, keywords: str, location: str, *, max_age_days: int = 7, limit: int = 10,
               seen: Callable[[str], bool] = lambda _id: False, experience=(), job_type=(), remote=(),
               ) -> Iterator[JobPosting]:
        """Sites rank by relevance, so the first page is mostly postings saved on earlier days.
        Keep paging (offset) past those until `limit` unseen ones turn up, the site runs out,
        or max_results_per_search rows have been read."""
        if limit <= 0:
            return
        types = {JOB_TYPES[t] for t in job_type if t in JOB_TYPES}
        one_type = next(iter(types)) if len(types) == 1 else None
        page = min(max(limit * 3, 10), 50)
        offset = found = 0
        while offset < self.max_results:
            size = min(page, self.max_results - offset)
            df = self.scrape(
                site_name=[self.site], search_term=keywords, location=location or None, distance=self.distance,
                is_remote="2" in remote and len(remote) == 1, job_type=one_type,
                results_wanted=size, offset=offset, hours_old=max_age_days * 24, country_indeed=self.country,
                description_format="markdown", fetch_description=self.fetch_description, verbose=0,
            )
            self.page_loads += 1
            for site, msg in ((getattr(df, "attrs", {}) or {}).get("errors") or {}).items():
                text = str(msg)
                if re.search(r"\b429\b|rate.?limit|too many requests|blocked", text, re.I):
                    raise SourceBlocked(f"JobSpy {site}: {text}")
                log.warning("JobSpy %s: %s", site, text)
            rows = df.to_dict("records") if hasattr(df, "to_dict") else list(df)
            for r in rows:
                p = to_posting(self.site, r, keywords)
                if p.title and not seen(p.external_id):
                    yield p
                    found += 1
                    if found >= limit:
                        return
            if len(rows) < size:  # the site has nothing further
                return
            offset += len(rows)

    def close(self) -> None:
        pass
