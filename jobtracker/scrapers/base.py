"""Pluggable job sources.

A source yields JobPosting objects; discovery.py handles the daily cap, the
7-day window, de-duplication and storage. To add Indeed, a company careers page,
or an RSS feed, subclass JobSource and register it in SOURCES.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Iterator, Protocol


class SourceBlocked(RuntimeError):
    """The site showed a login wall, captcha or rate-limit page. We stop rather than evade it."""


class SignInWall(SourceBlocked):
    """A sign-in page instead of results. For guests LinkedIn shows these at random, and
    loading the same page again a minute or two later usually works."""


class PageBudgetExhausted(RuntimeError):
    """The run used up its page-load allowance for the day. Not an error: it just stops early."""


@dataclass
class JobPosting:
    source: str
    external_id: str
    title: str
    company: str
    url: str | None = None
    location: str | None = None
    posted_at: str | None = None          # ISO-8601 UTC
    employment_type: str | None = None    # Internship, Full-time, ...
    seniority: str | None = None
    hiring_manager: str | None = None
    hiring_manager_title: str | None = None
    hiring_manager_url: str | None = None
    description: str | None = None
    search_keywords: str | None = None
    company_url: str | None = None
    workplace_type: str | None = None     # Remote | Hybrid | On-site (best guess)
    salary: str | None = None
    applicants: int | None = None
    apply_type: str | None = None         # easy_apply | offsite
    industries: str | None = None
    job_function: str | None = None
    insights: str | None = None
    extra: dict = field(default_factory=dict)

    @property
    def is_internship(self) -> bool:
        return is_internship(self.title, self.employment_type, self.seniority)

    def to_row(self) -> dict:
        d = asdict(self)
        d.pop("extra")
        d["is_internship"] = int(self.is_internship)
        return d

    def posted_datetime(self) -> datetime | None:
        if not self.posted_at:
            return None
        dt = datetime.fromisoformat(self.posted_at.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


_INTERN_RE = re.compile(r"\b(intern|interns|internship|co-?op|coop|student|placement|summer analyst|new grad intern)\b", re.I)


def mentions_internship(text: str | None) -> bool:
    """True for search keywords or a title like "software engineer intern" or "IT co-op"."""
    return bool(text and _INTERN_RE.search(text))


def is_internship(title: str | None, employment_type: str | None = None, seniority: str | None = None) -> bool:
    if employment_type and "intern" in employment_type.lower():
        return True
    if seniority and "intern" in seniority.lower():
        return True
    return mentions_internship(title)


class JobSource(Protocol):
    name: str

    def search(self, keywords: str, location: str, *, max_age_days: int, limit: int, **filters) -> Iterator[JobPosting]:
        """Yield up to `limit` postings newer than max_age_days, enriched with details."""
        ...

    def close(self) -> None: ...
