"""Company career boards through the public job-board feeds their hiring systems publish.

Greenhouse, Lever and Ashby each publish a company's open jobs as public JSON, meant
for showing them on other sites. Workday career sites load their listings from a JSON
endpoint on the company's own myworkdayjobs.com site. Nothing here signs in or gets
around anything, so these feeds don't get the blocks LinkedIn gives scrapers.

Each board lists all of a company's openings, so jobs are kept only if they match
[discovery.boards] title_keywords and locations, were posted within max_age_days,
and aren't in the database yet. Every company is fetched once per run.

    [[discovery.companies]]
    url = "https://jobs.ashbyhq.com/wealthsimple/1234-abcd"   # any job or board link; ats + slug are worked out

    [[discovery.companies]]
    name = "TD"                                               # optional; defaults to the slug
    url = "https://td.wd3.myworkdayjobs.com/en-US/TD_Bank_Careers/job/Toronto/Engineer_R123"

    [[discovery.companies]]
    ats = "greenhouse"       # or give ats + slug yourself: greenhouse | lever | ashby | workday
    slug = "exampleco"
"""
from __future__ import annotations

import html
import json
import logging
import random
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator
from urllib.parse import urlparse

from .base import JobPosting, SourceBlocked

log = logging.getLogger(__name__)
USER_AGENT = "job-app-tracker/1.0 (personal job tracker)"


def html_to_text(s: str | None) -> str | None:
    if not s:
        return s
    s = html.unescape(s)  # Greenhouse sends the HTML itself HTML-escaped
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h\d>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat() if dt else None


def _parse_time(v) -> datetime | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):  # Lever: ms since epoch
        return datetime.fromtimestamp(v / 1000, timezone.utc)
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def workday_posted(text: str | None, now: datetime | None = None) -> datetime | None:
    """Workday's 'Posted Today' / 'Posted Yesterday' / 'Posted 3 Days Ago' / 'Posted 30+ Days Ago'."""
    now = now or datetime.now(timezone.utc)
    t = (text or "").lower()
    if "today" in t:
        return now
    if "yesterday" in t:
        return now - timedelta(days=1)
    m = re.search(r"(\d+)\+?\s*days?", t)
    return now - timedelta(days=int(m.group(1))) if m else None


def _salary_text(lo, hi, currency, interval) -> str | None:
    if lo is None and hi is None:
        return None
    rng = "-".join(f"{v:,.0f}" for v in (lo, hi) if v is not None)
    return " ".join(x for x in (currency, rng, f"/{interval}" if interval else None) if x)


# ---- one parser per hiring system: raw feed -> list of JobPosting (unfiltered) ----

def parse_greenhouse(company: dict, data: dict) -> list[JobPosting]:
    out = []
    for j in data.get("jobs", []):
        out.append(JobPosting(
            source="boards", external_id=f"greenhouse:{company['slug']}:{j['id']}", title=j.get("title", ""),
            company=company.get("name") or j.get("company_name") or company["slug"], url=j.get("absolute_url"),
            location=(j.get("location") or {}).get("name"),
            posted_at=_iso(_parse_time(j.get("first_published") or j.get("updated_at"))),
            description=html_to_text(j.get("content")), apply_type="offsite"))
    return out


def parse_lever(company: dict, data: list) -> list[JobPosting]:
    out = []
    for j in data:
        cat = j.get("categories") or {}
        sal = j.get("salaryRange") or {}
        out.append(JobPosting(
            source="boards", external_id=f"lever:{company['slug']}:{j['id']}", title=j.get("text", ""),
            company=company.get("name") or company["slug"], url=j.get("hostedUrl"), location=cat.get("location"),
            posted_at=_iso(_parse_time(j.get("createdAt"))), employment_type=cat.get("commitment"),
            job_function=cat.get("team"), description=j.get("descriptionPlain"),
            workplace_type={"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}.get(j.get("workplaceType")),
            salary=_salary_text(sal.get("min"), sal.get("max"), sal.get("currency"), sal.get("interval")),
            apply_type="offsite"))
    return out


def parse_ashby(company: dict, data: dict) -> list[JobPosting]:
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        wt = (j.get("workplaceType") or "").lower()
        out.append(JobPosting(
            source="boards", external_id=f"ashby:{company['slug']}:{j['id']}", title=j.get("title", ""),
            company=company.get("name") or company["slug"], url=j.get("jobUrl"), location=j.get("location"),
            posted_at=_iso(_parse_time(j.get("publishedAt"))), employment_type=j.get("employmentType"),
            job_function=j.get("department") or j.get("team"), description=j.get("descriptionPlain"),
            workplace_type="Remote" if j.get("isRemote") or wt == "remote" else
            {"hybrid": "Hybrid", "onsite": "On-site"}.get(wt),
            salary=((j.get("compensation") or {}).get("compensationTierSummary")), apply_type="offsite"))
    return out


_BOARD_HOSTS = {
    "greenhouse": re.compile(r"^(?:job-boards|boards|boards-api)\.(?:eu\.)?greenhouse\.io$"),
    "lever": re.compile(r"^jobs\.(?:eu\.)?lever\.co$"),
    "ashby": re.compile(r"^jobs\.ashbyhq\.com$"),
}


def detect_board(url: str) -> tuple[str, str]:
    """A careers or job link -> (ats, slug). For Workday the slug is the site URL."""
    u = urlparse(url if "//" in url else "https://" + url)
    host = u.netloc.lower()
    parts = [p for p in u.path.split("/") if p]
    if host.endswith("myworkdayjobs.com"):
        return "workday", workday_api(url)[0]
    for ats, pattern in _BOARD_HOSTS.items():
        if pattern.match(host):
            if ats == "greenhouse" and parts[:2] == ["v1", "boards"]:
                parts = parts[2:]
            if ats == "greenhouse" and parts and parts[0] == "embed":  # embed/job_board?for=slug
                m = re.search(r"(?:^|&)for=([\w-]+)", u.query)
                parts = [m.group(1)] if m else []
            if parts:
                return ats, parts[0]
    raise ValueError(f"Can't tell which job board {url} is. Paste a link from a page on greenhouse.io, "
                     "lever.co, ashbyhq.com or myworkdayjobs.com (open any job on the careers page), or set "
                     "ats and slug yourself.")


def normalise_company(c: dict) -> dict:
    """Fill in ats/slug from url, and a display name, for one [[discovery.companies]] entry."""
    c = dict(c)
    if not c.get("ats"):
        if not c.get("url"):
            raise ValueError(f"[[discovery.companies]] entry {c} needs a url (or ats + slug)")
        c["ats"], slug = detect_board(c["url"])
        if c["ats"] == "workday":
            c["url"] = slug
        else:
            c["slug"] = slug
    elif c["ats"] == "workday":
        if not c.get("url"):
            raise ValueError(f"[[discovery.companies]] workday entry {c} needs the careers site url")
        c["url"] = workday_api(c["url"])[0]
    elif not c.get("slug"):
        if not c.get("url"):
            raise ValueError(f"[[discovery.companies]] entry {c} needs a slug or url")
        c["slug"] = detect_board(c["url"])[1]
    if not c.get("name"):
        c["name"] = c.get("slug") or urlparse(c["url"]).netloc.split(".")[0]
    return c


def workday_api(url: str) -> tuple[str, str]:
    """https://td.wd3.myworkdayjobs.com/en-US/TD_Bank_Careers -> (site base, cxs jobs endpoint)."""
    u = urlparse(url)
    parts = [p for p in u.path.split("/") if p]
    if parts and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", parts[0]):  # optional locale prefix
        parts = parts[1:]
    if not u.netloc.endswith("myworkdayjobs.com") or not parts:
        raise ValueError(f"Not a Workday careers URL: {url}")
    tenant, site = u.netloc.split(".")[0], parts[0]
    base = f"{u.scheme or 'https'}://{u.netloc}"
    return f"{base}/{site}", f"{base}/wday/cxs/{tenant}/{site}/jobs"


def parse_workday(company: dict, data: dict, now: datetime | None = None) -> list[JobPosting]:
    site_url, _ = workday_api(company["url"])
    out = []
    for j in data.get("jobPostings", []):
        path = j.get("externalPath") or ""
        ext = (j.get("bulletFields") or [path])[0]
        out.append(JobPosting(
            source="boards", external_id=f"workday:{site_url.split('//')[1]}:{ext}", title=j.get("title", ""),
            company=company.get("name") or site_url.split("//")[1].split(".")[0], url=site_url + path,
            location=j.get("locationsText"), posted_at=_iso(workday_posted(j.get("postedOn"), now)),
            apply_type="offsite"))
    return out


class BoardsSource:
    """discovery calls search() once per [[discovery.searches]] entry; boards ignore the
    keywords (they use title_keywords/locations instead) and fetch each company only once."""

    name = "boards"
    uses_searches = False

    def __init__(self, companies: list[dict], *, title_keywords=(), locations=(), delay_seconds=(1, 3),
                 timeout_seconds: float = 30, fetch: Callable[..., object] | None = None):
        self.companies = companies
        self.title_words = [w.lower() for w in title_keywords]
        self.locations = [loc.lower() for loc in locations]
        self.delay = tuple(delay_seconds)
        self.timeout = timeout_seconds
        self.fetch = fetch or self._fetch
        self.page_loads = 0
        self._postings: list[JobPosting] | None = None

    # ---- HTTP ----
    def _fetch(self, url: str, body: dict | None = None):
        if self.page_loads:
            time.sleep(random.uniform(*self.delay))
        self.page_loads += 1
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                              **({"Content-Type": "application/json"} if body is not None else {})})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise SourceBlocked(f"{urlparse(url).netloc} answered HTTP 429 (rate limited). Stopping.") from e
            raise

    def _company_postings(self, c: dict, max_age_days: int) -> list[JobPosting]:
        ats = c["ats"]
        if ats == "greenhouse":
            return parse_greenhouse(c, self.fetch(f"https://boards-api.greenhouse.io/v1/boards/{c['slug']}/jobs?content=true"))
        if ats == "lever":
            return parse_lever(c, self.fetch(f"https://api.lever.co/v0/postings/{c['slug']}?mode=json"))
        if ats == "ashby":
            return parse_ashby(c, self.fetch(
                f"https://api.ashbyhq.com/posting-api/job-board/{c['slug']}?includeCompensation=true"))
        if ats == "workday":
            _, api = workday_api(c["url"])
            out: list[JobPosting] = []
            cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
            for offset in range(0, 100, 20):  # newest first; stop once a page is all older than the window
                page = parse_workday(c, self.fetch(api, {"appliedFacets": {}, "limit": 20, "offset": offset,
                                                         "searchText": c.get("search", "")}))
                out += page
                if len(page) < 20 or all(p.posted_datetime() and p.posted_datetime() < cutoff for p in page):
                    break
            return out
        raise ValueError(f"unknown ats {ats!r}")

    def _all(self, max_age_days: int) -> list[JobPosting]:
        if self._postings is None:
            self._postings = []
            for c in self.companies:
                try:
                    self._postings += self._company_postings(c, max_age_days)
                except SourceBlocked:
                    raise
                except Exception as e:  # noqa: BLE001 - one bad company shouldn't stop the rest
                    log.warning("Skipping %s (%s): %s", c.get("name") or c.get("slug") or c.get("url"), c["ats"], e)
            self._postings.sort(key=lambda p: p.posted_at or "", reverse=True)
        return self._postings

    def wanted(self, p: JobPosting) -> bool:
        title, loc = p.title.lower(), (p.location or "").lower()
        if self.title_words and not any(re.search(rf"\b{re.escape(w)}", title) for w in self.title_words):
            return False
        return not self.locations or any(loc_word in loc for loc_word in self.locations)

    def search(self, keywords: str, location: str, *, max_age_days: int = 7, limit: int = 10,
               seen: Callable[[str], bool] = lambda _id: False, **_filters) -> Iterator[JobPosting]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        n = 0
        for p in self._all(max_age_days):
            if n >= limit:
                return
            posted = p.posted_datetime()
            if (posted and posted < cutoff) or not self.wanted(p) or seen(p.external_id):
                continue
            p.search_keywords = "company boards"
            n += 1
            yield p

    def close(self) -> None:
        self._postings = None
