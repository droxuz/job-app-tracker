"""LinkedIn job search via Playwright.

Heads-up: LinkedIn's User Agreement prohibits automated scraping and LinkedIn
actively blocks bots. This module is deliberately low-volume (a handful of pages
a day, randomised delays, one browser, no proxies or fingerprint tricks) and it
stops as soon as it sees a login wall or captcha instead of trying to get around
it. Use at your own risk; if you sign in with storage_state, the risk is to your
own LinkedIn account.

Flow:
  1. Open the public search page with f_TPR=r{seconds} (posted within N days),
     sorted by most recent.
  2. Read the result cards (title, company, location, posted date, job id).
  3. For each new card, open the job page and read employment type, seniority,
     description and "Meet the hiring team" when LinkedIn shows it.
"""
from __future__ import annotations

import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator
from urllib.parse import urlencode

from .base import JobPosting, SourceBlocked

log = logging.getLogger(__name__)

SEARCH_URL = "https://www.linkedin.com/jobs/search/"
VIEW_URL = "https://www.linkedin.com/jobs/view/{id}/"

# JS run inside the page. Kept as plain DOM code so the same extractor works on
# saved HTML fixtures in tests. Several selectors per field because the guest
# and signed-in layouts differ and LinkedIn renames classes from time to time.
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
    out.push({
      id,
      url: href ? href.split('?')[0] : null,
      title: txt(root.querySelector('.base-search-card__title, .job-card-list__title, .job-card-list__title--link strong, h3')),
      company: txt(root.querySelector('.base-search-card__subtitle, .job-card-container__primary-description, .artdeco-entity-lockup__subtitle, h4')),
      location: txt(root.querySelector('.job-search-card__location, .job-card-container__metadata-item, .artdeco-entity-lockup__caption')),
      posted: t ? (t.getAttribute('datetime') || null) : null,
      posted_text: txt(t),
    });
  }
  return out;
}
"""

EXTRACT_DETAIL_JS = r"""
() => {
  const txt = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);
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
  const body = document.body ? document.body.innerText.slice(0, 4000) : '';
  return {
    criteria, pills, hiring: hm,
    description: desc ? desc.innerText.trim().slice(0, 20000) : null,
    posted_text: txt(posted),
    title: txt(document.querySelector('h1')),
    company: txt(document.querySelector('a.topcard__org-name-link, .topcard__flavor a, .job-details-jobs-unified-top-card__company-name')),
    location: txt(document.querySelector('.topcard__flavor--bullet, .job-details-jobs-unified-top-card__primary-description-container .tvm__text')),
    blocked: /security verification|let'?s do a quick security check|unusual activity|are you a robot|captcha/i.test(body),
  };
}
"""


def relative_to_datetime(text: str | None, now: datetime | None = None) -> datetime | None:
    """'3 days ago', '1 week ago', '5 hours ago', 'Reposted 2 weeks ago' -> datetime (UTC)."""
    if not text:
        return None
    now = now or datetime.now(timezone.utc)
    m = re.search(r"(\d+)\s*(minute|min|hour|hr|day|week|month|year)s?\b", text, re.I)
    if not m:
        if re.search(r"just now|today|moments? ago", text, re.I):
            return now
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    delta = {
        "minute": timedelta(minutes=n), "min": timedelta(minutes=n),
        "hour": timedelta(hours=n), "hr": timedelta(hours=n),
        "day": timedelta(days=n), "week": timedelta(weeks=n),
        "month": timedelta(days=30 * n), "year": timedelta(days=365 * n),
    }[unit]
    return now - delta


def parse_posted(card_datetime: str | None, text: str | None, now: datetime | None = None) -> datetime | None:
    if card_datetime:
        try:
            d = datetime.fromisoformat(card_datetime)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return relative_to_datetime(text, now)


def build_search_url(keywords: str, location: str, max_age_days: int, *, experience=(), job_type=(), remote=()) -> str:
    params = {
        "keywords": keywords,
        "location": location,
        "f_TPR": f"r{int(max_age_days) * 86400}",
        "sortBy": "DD",
    }
    if experience:
        params["f_E"] = ",".join(experience)
    if job_type:
        params["f_JT"] = ",".join(job_type)
    if remote:
        params["f_WT"] = ",".join(remote)
    return SEARCH_URL + "?" + urlencode(params)


def _check_blocked(page) -> None:
    url = page.url
    if any(s in url for s in ("/authwall", "/checkpoint", "/uas/login", "/login")):
        raise SourceBlocked(f"LinkedIn redirected to a login/verification page ({url}). Stopping for today.")


class LinkedInSource:
    name = "linkedin"

    def __init__(self, *, headless: bool = True, delay_seconds=(4, 9), storage_state: str | None = None,
                 browser_executable: str | None = None):
        self.headless = headless
        self.delay = tuple(delay_seconds)
        self.storage_state = storage_state or None
        self.browser_executable = browser_executable
        self._pw = self._browser = self._ctx = None

    # ---- browser lifecycle ----
    def _context(self):
        if self._ctx is None:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            kw = {"headless": self.headless}
            if self.browser_executable:
                kw["executable_path"] = self.browser_executable
            self._browser = self._pw.chromium.launch(**kw)
            self._ctx = self._browser.new_context(
                storage_state=self.storage_state,
                locale="en-CA",
                timezone_id="America/Toronto",
                viewport={"width": 1280, "height": 900},
            )
        return self._ctx

    def close(self) -> None:
        for obj, meth in ((self._ctx, "close"), (self._browser, "close"), (self._pw, "stop")):
            try:
                if obj:
                    getattr(obj, meth)()
            except Exception:  # noqa: BLE001
                pass
        self._pw = self._browser = self._ctx = None

    def _pause(self):
        time.sleep(random.uniform(*self.delay))

    # ---- scraping ----
    def search(self, keywords: str, location: str, *, max_age_days: int = 7, limit: int = 10,
               seen: Callable[[str], bool] = lambda _id: False, experience=(), job_type=(), remote=(),
               ) -> Iterator[JobPosting]:
        ctx = self._context()
        page = ctx.new_page()
        try:
            url = build_search_url(keywords, location, max_age_days, experience=experience, job_type=job_type, remote=remote)
            log.info("LinkedIn search: %s", url)
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            _check_blocked(page)
            try:
                page.wait_for_selector("ul.jobs-search__results-list li, li[data-occludable-job-id], div.base-card", timeout=15000)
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
                self._pause()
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
        url = VIEW_URL.format(id=card["id"])
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            _check_blocked(page)
            try:
                page.wait_for_selector("h1", timeout=10000)
            except Exception:  # noqa: BLE001
                pass
            # Expand "show more" so the description is complete; ignore if absent.
            try:
                page.locator("button.show-more-less-html__button--more").first.click(timeout=1500)
            except Exception:  # noqa: BLE001
                pass
            d = page.evaluate(EXTRACT_DETAIL_JS)
        finally:
            page.close()
        if d.get("blocked"):
            raise SourceBlocked("LinkedIn showed a security check. Stopping for today.")
        return merge_card_and_detail(card, d, keywords)


def merge_card_and_detail(card: dict, d: dict, keywords: str | None = None, now: datetime | None = None) -> JobPosting:
    crit = d.get("criteria") or {}
    emp = crit.get("employment type")
    pills = d.get("pills") or []
    if not emp:
        emp = next((p for p in pills if re.search(r"full-time|part-time|internship|contract|temporary", p, re.I)), None)
    posted = parse_posted(card.get("posted"), card.get("posted_text"), now)
    detail_posted = relative_to_datetime(d.get("posted_text"), now)
    # The card's <time datetime> is a date only; a relative time from the detail page is more precise.
    if detail_posted and (not posted or abs((detail_posted - posted).days) <= 1):
        posted = detail_posted
    hm = d.get("hiring") or {}
    return JobPosting(
        source="linkedin",
        external_id=str(card["id"]),
        url=VIEW_URL.format(id=card["id"]),
        title=card.get("title") or d.get("title") or "(untitled)",
        company=card.get("company") or d.get("company") or "(unknown)",
        location=card.get("location") or d.get("location"),
        posted_at=posted.replace(microsecond=0).isoformat() if posted else None,
        employment_type=emp,
        seniority=crit.get("seniority level"),
        hiring_manager=hm.get("name") or None,
        hiring_manager_title=hm.get("title") or None,
        hiring_manager_url=hm.get("url") or None,
        description=d.get("description"),
        search_keywords=keywords,
    )


def interactive_login(storage_state_path: str, browser_executable: str | None = None) -> None:
    """Open a visible browser, let the user sign in by hand, then save cookies."""
    from pathlib import Path

    from playwright.sync_api import sync_playwright

    Path(storage_state_path).parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        kw = {"headless": False}
        if browser_executable:
            kw["executable_path"] = browser_executable
        browser = pw.chromium.launch(**kw)
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto("https://www.linkedin.com/login")
        input("Sign in to LinkedIn in the browser window, then press Enter here... ")
        ctx.storage_state(path=storage_state_path)
        browser.close()
    print(f"Saved session to {storage_state_path}")
