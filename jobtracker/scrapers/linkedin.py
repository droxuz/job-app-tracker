"""LinkedIn job search via Playwright.

LinkedIn's User Agreement prohibits scraping and it blocks bots, so this stays low-volume
(a page budget, random delays, one browser, no proxies) and stops at the first login wall,
captcha or HTTP 429/999 instead of getting around it. A guest sign-in page is retried after
signin_retry_minutes before counting as a block. Known jobs are skipped before their page opens.
"""
from __future__ import annotations

import logging
import random
import re
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator
from urllib.parse import urlencode

from .base import JobPosting, PageBudgetExhausted, SignInWall, SourceBlocked

log = logging.getLogger(__name__)

SEARCH_URL = "https://www.linkedin.com/jobs/search/"
VIEW_URL = "https://www.linkedin.com/jobs/view/{id}/"

# Plain DOM code so it also runs on saved HTML fixtures; several selectors per field
# because the guest and signed-in layouts differ and LinkedIn renames classes.
EXTRACT_CARDS_JS = r"""
() => {
  const txt = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);
  const cards = document.querySelectorAll(
    'ul.jobs-search__results-list > li, div.base-card[data-entity-urn], li[data-occludable-job-id], div.job-card-container');
  const out = []; const seen = new Set();
  for (const li of cards) {
    const root = li.matches('div.base-card') ? li : (li.querySelector('div.base-card, div.job-card-container') || li);
    const urn = root.getAttribute('data-entity-urn') || li.getAttribute('data-occludable-job-id') || root.getAttribute('data-job-id') || '';
    let id = (urn.match(/(\d{6,})/) || [])[1];
    const a = root.querySelector('a.base-card__full-link, a.job-card-list__title, a.job-card-container__link, a[href*="/jobs/view/"]');
    const href = a ? a.getAttribute('href') : null;
    if (!id && href) id = (href.match(/(?:view\/|-)(\d{6,})/) || [])[1];
    if (!id || seen.has(id)) continue; seen.add(id);
    const t = root.querySelector('time');
    const co = root.querySelector('.base-search-card__subtitle a, h4 a[href*="/company/"]');
    out.push({
      id,
      url: href ? href.split('?')[0] : null,
      title: txt(root.querySelector('.base-search-card__title, .job-card-list__title, .job-card-list__title--link strong, h3')),
      company: txt(root.querySelector('.base-search-card__subtitle, .job-card-container__primary-description, .artdeco-entity-lockup__subtitle, h4')),
      company_url: co && co.getAttribute('href') ? co.getAttribute('href').split('?')[0] : null,
      location: txt(root.querySelector('.job-search-card__location, .job-card-container__metadata-item, .artdeco-entity-lockup__caption')),
      posted: t ? (t.getAttribute('datetime') || null) : null,
      posted_text: txt(t),
      // Badges such as "Actively Hiring" and "Be an early applicant".
      insights: [...root.querySelectorAll('.job-posting-benefits__text, .job-card-container__footer-item')].map(txt).filter(Boolean),
    });
  }
  return out;
}
"""

EXTRACT_DETAIL_JS = r"""
() => {
  const txt = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);
  // querySelector('a, b') returns whichever comes first in the page; this tries them in order.
  const pick = (...sels) => { for (const s of sels) { const el = document.querySelector(s); if (el) return el; } return null; };
  const criteria = {};
  for (const li of document.querySelectorAll('li.description__job-criteria-item')) {
    const k = txt(li.querySelector('h3, .description__job-criteria-subheader'));
    const v = txt(li.querySelector('span, .description__job-criteria-text'));
    if (k) criteria[k.toLowerCase()] = v;
  }
  // Signed-in layout puts workplace/type in pill buttons.
  const pills = [...document.querySelectorAll('.job-details-preferences-and-skills__pill, .job-details-jobs-unified-top-card__job-insight span, .job-details-fit-level-preferences button')]
     .map(txt).filter(Boolean);
  let hm = null;
  const team = document.querySelector('.message-the-recruiter, .hirer-card__hirer-information, .job-details-people-who-can-help__section--two-pane, section[class*="hiring-team"], div[class*="hirer-card"]');
  if (team) {
    const name = team.querySelector('.base-main-card__title, .jobs-poster__name, .hirer-card__hirer-information strong, a[href*="/in/"] strong, .t-black.jobs-poster__name, span[aria-hidden="true"]');
    const sub = team.querySelector('.base-main-card__subtitle, .hirer-card__hirer-job-title, .linked-area .text-body-small, .t-14.t-normal');
    const link = team.querySelector('a[href*="/in/"]');
    hm = { name: txt(name), title: txt(sub), url: link ? link.getAttribute('href').split('?')[0] : null };
  }
  const desc = document.querySelector('.show-more-less-html__markup, #job-details, .jobs-description__content, .description__text');
  const posted = document.querySelector('.posted-time-ago__text, .jobs-unified-top-card__posted-date, .tvm__text--positive');
  const org = document.querySelector('a.topcard__org-name-link, .topcard__flavor a, .job-details-jobs-unified-top-card__company-name a');
  // Primary apply button: "Easy Apply" stays on LinkedIn; "Apply" with the
  // offsite icon goes to the company's own site.
  const cta = document.querySelector('.top-card-layout__cta--primary, .jobs-apply-button');
  let apply_type = null;
  if (cta) {
    if (/easy apply/i.test(cta.textContent)) apply_type = 'easy_apply';
    else if (cta.querySelector('[data-svg-class-name*="offsite"], [class*="offsite"]') || /apply/i.test(cta.textContent)) apply_type = 'offsite';
  }
  const body = document.body ? document.body.innerText.slice(0, 4000) : '';
  return {
    criteria, pills, hiring: hm,
    description: desc ? desc.innerText.trim().slice(0, 20000) : null,
    posted_text: txt(posted),
    // The search page's own <h1> is the results header, so prefer the top card title.
    title: txt(pick('.top-card-layout__title', '.topcard__title', '.job-details-jobs-unified-top-card__job-title', 'h1')),
    company: txt(org) || txt(document.querySelector('.job-details-jobs-unified-top-card__company-name')),
    company_url: org && org.getAttribute('href') ? org.getAttribute('href').split('?')[0] : null,
    location: txt(document.querySelector('.topcard__flavor--bullet, .job-details-jobs-unified-top-card__primary-description-container .tvm__text')),
    applicants_text: txt(document.querySelector('.num-applicants__caption, .num-applicants__figure')),
    salary_text: txt(document.querySelector('.compensation__salary')),
    apply_type,
    blocked: /security verification|let'?s do a quick security check|unusual activity|are you a robot|captcha/i.test(body),
  };
}
"""


_UNIT_MINUTES = {"minute": 1, "min": 1, "hour": 60, "hr": 60, "day": 1440, "week": 10080,
                 "month": 30 * 1440, "year": 365 * 1440}


def relative_to_datetime(text: str | None, now: datetime | None = None) -> datetime | None:
    """'3 days ago', '1 week ago', '5 hours ago', 'Reposted 2 weeks ago' -> datetime (UTC)."""
    if not text:
        return None
    now = now or datetime.now(timezone.utc)
    m = re.search(r"(\d+)\s*(minute|min|hour|hr|day|week|month|year)s?\b", text, re.I)
    if m:
        return now - timedelta(minutes=int(m.group(1)) * _UNIT_MINUTES[m.group(2).lower()])
    return now if re.search(r"just now|today|moments? ago", text, re.I) else None


def parse_posted(card_datetime: str | None, text: str | None, now: datetime | None = None) -> datetime | None:
    # The card's <time datetime> is a date only, so for recent posts the relative text is more precise.
    if text and re.search(r"\d+\s*(minute|min|hour|hr)s?\b|just now|moments? ago", text, re.I):
        return relative_to_datetime(text, now)
    if card_datetime:
        with suppress(ValueError):
            d = datetime.fromisoformat(card_datetime)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return relative_to_datetime(text, now)


def build_search_url(keywords: str, location: str, max_age_days: int, *, experience=(), job_type=(), remote=()) -> str:
    params = {"keywords": keywords, "location": location, "f_TPR": f"r{int(max_age_days) * 86400}", "sortBy": "DD"}
    for key, values in (("f_E", experience), ("f_JT", job_type), ("f_WT", remote)):
        if values:
            params[key] = ",".join(values)
    return SEARCH_URL + "?" + urlencode(params)


def parse_applicants(text: str | None) -> int | None:
    """'90 applicants' -> 90, 'Over 200 applicants' -> 200, 'Be among the first 25 applicants' -> 25."""
    m = re.search(r"(\d[\d,]*)", text or "")
    return int(m.group(1).replace(",", "")) if m else None


_PAY_UNIT = r"(?:\s*(?:/|per|an|a)\s*(?:hour|hr|year|yr|annum|annually|month))?"
_PAY_NUM = r"\$\s?\d[\d,]*(?:\.\d{1,2})?(?:\s?[kK])?" + _PAY_UNIT
_PAY_RE = re.compile(_PAY_NUM + r"(?:\s*(?:-|–|—|to)\s*\$?\s?\d[\d,]*(?:\.\d{1,2})?(?:\s?[kK])?" + _PAY_UNIT + r")?"
                     r"(?:\s*(?:CAD|USD|CDN))?")
_PAY_CUE = re.compile(r"salary|pay range|pay rate|base pay|compensation|hourly rate|wage|\$\s?\d[\d,.]*\s*(?:/|per)\s*(?:hour|hr)",
                      re.I)


def find_salary(salary_block: str | None, description: str | None) -> str | None:
    """LinkedIn's own pay block if shown, else the first dollar range written near a pay word in the description."""
    if salary_block:
        return salary_block
    text = description or ""
    for cue in _PAY_CUE.finditer(text):
        m = _PAY_RE.search(text, cue.start(), cue.start() + 200)
        if m:
            return re.sub(r"\s+", " ", m.group(0)).strip()
    return None


_HEAD_WORKPLACE = (("Remote", r"\bremote\b"), ("Hybrid", r"\bhybrid\b"), ("On-site", r"\bon-?site\b"))
_DESC_WORKPLACE = (
    ("Hybrid", r"\bhybrid\b"),
    ("Remote", r"\b(fully remote|100% remote|remote[- ]first|remote (?:role|position|opportunity)|work from home)\b"),
    ("On-site", r"\b(on-?site|in[- ]office)\b"),
)


def guess_workplace(location: str | None, title: str | None, description: str | None) -> str | None:
    """Best guess at Remote / Hybrid / On-site; LinkedIn only shows it to signed-in users."""
    for text, rules in ((f"{location or ''} {title or ''}", _HEAD_WORKPLACE), (description or "", _DESC_WORKPLACE)):
        for label, pat in rules:
            if re.search(pat, text, re.I):
                return label
    return None


def _check_blocked(page, response=None) -> None:
    url = page.url
    if "/checkpoint" in url:
        raise SourceBlocked(f"LinkedIn redirected to a security check ({url}). Stopping.")
    if any(s in url for s in ("/authwall", "/uas/login", "/login", "/signup")):
        raise SignInWall(f"LinkedIn showed a sign-in page instead of results ({url}).")
    # 999 is LinkedIn's own "request denied" for suspected bots.
    if response is not None and response.status in (429, 999):
        raise SourceBlocked(f"LinkedIn answered HTTP {response.status} (rate limited). Stopping for today.")


def _launch_kw(headless: bool, browser_executable: str | None) -> dict:
    kw = {"headless": headless}
    if browser_executable:
        kw["executable_path"] = browser_executable
    return kw


class LinkedInSource:
    name = "linkedin"

    def __init__(self, *, headless: bool, delay_seconds, page_timeout_seconds: float,
                 storage_state: str | None = None, browser_executable: str | None = None,
                 max_page_loads: int | None = None, signin_retry_minutes=()):
        self.headless = headless
        self.delay = tuple(delay_seconds)
        self.timeout_ms = int(page_timeout_seconds * 1000)
        self.storage_state = storage_state or None
        self.browser_executable = browser_executable
        self.max_page_loads = max_page_loads  # pages left for this run; None = no limit
        self.page_loads = 0
        self.signin_retry_minutes = tuple(float(m) for m in signin_retry_minutes)
        self._pw = self._browser = self._ctx = None

    def _context(self):
        if self._ctx is None:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(**_launch_kw(self.headless, self.browser_executable))
            self._ctx = self._browser.new_context(storage_state=self.storage_state, locale="en-CA",
                                                  timezone_id="America/Toronto", viewport={"width": 1280, "height": 900})
        return self._ctx

    def close(self) -> None:
        for obj, meth in ((self._ctx, "close"), (self._browser, "close"), (self._pw, "stop")):
            with suppress(Exception):
                if obj:
                    getattr(obj, meth)()
        self._pw = self._browser = self._ctx = None

    def _pause(self):
        time.sleep(random.uniform(*self.delay))

    def _goto(self, page, url: str) -> None:
        """Every page load goes through here: budget check, random wait, block check, sign-in retries."""
        for wait_min in (*self.signin_retry_minutes, None):
            if self.max_page_loads is not None and self.page_loads >= self.max_page_loads:
                raise PageBudgetExhausted(f"Used the page-load budget ({self.max_page_loads}) for today.")
            if self.page_loads:
                self._pause()
            self.page_loads += 1
            response = page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            try:
                _check_blocked(page, response)
                return
            except SignInWall as e:
                if wait_min is None:
                    raise SourceBlocked(f"{e} Still there after {len(self.signin_retry_minutes)} retries.") from e
                log.info("%s Trying again in %g min.", e, wait_min)
                time.sleep(wait_min * 60)

    def search(self, keywords: str, location: str, *, max_age_days: int = 7, limit: int = 10,
               seen: Callable[[str], bool] = lambda _id: False, experience=(), job_type=(), remote=(),
               ) -> Iterator[JobPosting]:
        ctx = self._context()
        page = ctx.new_page()
        try:
            url = build_search_url(keywords, location, max_age_days, experience=experience, job_type=job_type, remote=remote)
            log.info("LinkedIn search: %s", url)
            self._goto(page, url)
            try:
                page.wait_for_selector("ul.jobs-search__results-list li, li[data-occludable-job-id], div.base-card",
                                       timeout=self.timeout_ms // 3)
            except Exception:  # noqa: BLE001
                log.warning("No result cards found for %r (layout change or empty search)", keywords)
                return
            cards = page.evaluate(EXTRACT_CARDS_JS)
            log.info("Found %d cards", len(cards))
            cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
            yielded = 0
            for c in cards:
                if yielded >= limit:
                    break
                if seen(c["id"]):
                    continue
                posted = parse_posted(c.get("posted"), c.get("posted_text"))
                if posted and posted < cutoff:
                    continue
                job = self._detail(ctx, c, keywords)
                if job is None:
                    continue
                p = job.posted_datetime()
                if p and p < cutoff:
                    continue
                yielded += 1
                yield job
        finally:
            page.close()

    def _detail(self, ctx, card: dict, keywords: str) -> JobPosting | None:
        page = ctx.new_page()
        try:
            self._goto(page, VIEW_URL.format(id=card["id"]))
            with suppress(Exception):
                page.wait_for_selector(".top-card-layout__title, h1", timeout=self.timeout_ms // 4)
            with suppress(Exception):  # expand "show more" so the description is complete
                page.locator("button.show-more-less-html__button--more").first.click(timeout=1500)
            d = page.evaluate(EXTRACT_DETAIL_JS)
        finally:
            page.close()
        if d.get("blocked"):
            raise SourceBlocked("LinkedIn showed a security check. Stopping for today.")
        return merge_card_and_detail(card, d, keywords)


def merge_card_and_detail(card: dict, d: dict, keywords: str | None = None, now: datetime | None = None) -> JobPosting:
    crit = d.get("criteria") or {}
    pills = d.get("pills") or []
    emp = crit.get("employment type") or next(
        (p for p in pills if re.search(r"full-time|part-time|internship|contract|temporary", p, re.I)), None)
    posted = parse_posted(card.get("posted"), card.get("posted_text"), now)
    detail_posted = relative_to_datetime(d.get("posted_text"), now)
    if detail_posted and (not posted or abs((detail_posted - posted).days) <= 1):
        posted = detail_posted
    hm = d.get("hiring") or {}
    title = card.get("title") or d.get("title") or "(untitled)"
    location = card.get("location") or d.get("location")
    description = d.get("description")
    workplace = next((p for p in pills if re.fullmatch(r"remote|hybrid|on-site", p.strip(), re.I)), None)
    company_url = card.get("company_url") or d.get("company_url")
    return JobPosting(
        source="linkedin",
        external_id=str(card["id"]),
        url=VIEW_URL.format(id=card["id"]),
        title=title,
        company=card.get("company") or d.get("company") or "(unknown)",
        location=location,
        posted_at=posted.replace(microsecond=0).isoformat() if posted else None,
        employment_type=emp,
        seniority=crit.get("seniority level"),
        hiring_manager=hm.get("name") or None,
        hiring_manager_title=hm.get("title") or None,
        hiring_manager_url=hm.get("url") or None,
        description=description,
        search_keywords=keywords,
        company_url=re.sub(r"^https?://[a-z]{2,3}\.linkedin\.com", "https://www.linkedin.com", company_url) if company_url else None,
        workplace_type=workplace.strip().capitalize() if workplace else guess_workplace(location, title, description),
        salary=find_salary(d.get("salary_text"), description),
        applicants=parse_applicants(d.get("applicants_text")),
        apply_type=d.get("apply_type"),
        industries=crit.get("industries"),
        job_function=crit.get("job function"),
        insights="; ".join(card.get("insights") or []) or None,
    )


def interactive_login(storage_state_path: str, browser_executable: str | None = None) -> None:
    """Open a visible browser, let the user sign in by hand, then save cookies."""
    from pathlib import Path

    from playwright.sync_api import sync_playwright

    Path(storage_state_path).parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(**_launch_kw(False, browser_executable))
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto("https://www.linkedin.com/login")
        input("Sign in to LinkedIn in the browser window, then press Enter here... ")
        ctx.storage_state(path=storage_state_path)
        browser.close()
    print(f"Saved session to {storage_state_path}")
