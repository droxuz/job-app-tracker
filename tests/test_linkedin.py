import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from jobtracker.scrapers.base import SignInWall, SourceBlocked
from jobtracker.scrapers.linkedin import (EXTRACT_CARDS_JS, EXTRACT_DETAIL_JS, LinkedInSource, _check_blocked, build_search_url,
                                          find_salary, guess_workplace, merge_card_and_detail, parse_applicants,
                                          parse_posted, relative_to_datetime)

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 1, 17, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def page():
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        exe = os.environ.get("PLAYWRIGHT_CHROMIUM")
        b = p.chromium.launch(**({"executable_path": exe} if exe else {}))
        pg = b.new_page()
        yield pg
        b.close()


def test_extract_cards_and_detail(page):
    page.set_content((FIX / "linkedin_search.html").read_text())
    cards = page.evaluate(EXTRACT_CARDS_JS)
    assert [c["id"] for c in cards] == ["4012345678", "4012399999"]
    c = cards[0]
    assert c["title"] == "Software Engineer Intern (Summer 2027)"
    assert c["company"] == "Shopify" and c["location"] == "Toronto, Ontario, Canada"
    assert c["posted"] == "2026-11-30" and "?" not in c["url"]

    page.set_content((FIX / "linkedin_job.html").read_text())
    d = page.evaluate(EXTRACT_DETAIL_JS)
    assert d["criteria"]["employment type"] == "Internship"
    assert d["hiring"] == {"name": "Jane Doe", "title": "Engineering Manager at Shopify",
                           "url": "https://ca.linkedin.com/in/jane-doe-123"}
    job = merge_card_and_detail(c, d, "software engineer intern", now=NOW)
    assert job.is_internship and job.employment_type == "Internship"
    assert job.hiring_manager == "Jane Doe"
    assert job.posted_at.startswith("2026-11-30")
    assert job.url == "https://www.linkedin.com/jobs/view/4012345678/"


def test_relative_dates():
    assert relative_to_datetime("Reposted 2 weeks ago", NOW).date().isoformat() == "2026-11-17"
    assert relative_to_datetime("5 hours ago", NOW).hour == 12
    assert relative_to_datetime("nonsense", NOW) is None


def test_search_url_has_week_filter():
    u = build_search_url("software engineer intern", "Toronto", 7, job_type=["I"])
    assert "f_TPR=r604800" in u and "sortBy=DD" in u and "f_JT=I" in u


def test_guest_search_page_fields(page):
    """Structure copied from a real signed-out search page with the first job's details open."""
    page.set_content((FIX / "linkedin_guest_search.html").read_text())
    cards = page.evaluate(EXTRACT_CARDS_JS)
    assert [c["id"] for c in cards] == ["4496961247", "4494869441"]
    assert cards[0]["company_url"] == "https://ca.linkedin.com/company/tmx-group"
    assert cards[0]["insights"] == [] and cards[1]["insights"] == ["Actively Hiring"]
    d = page.evaluate(EXTRACT_DETAIL_JS)
    # The page's <h1> is the results header, not the job.
    assert d["title"] == "Student Intern, Developer"
    assert d["applicants_text"] == "Over 200 applicants" and d["apply_type"] == "offsite"
    job = merge_card_and_detail(cards[0], d, "software developer intern", now=NOW)
    assert job.company_url == "https://www.linkedin.com/company/tmx-group"
    assert job.applicants == 200 and job.apply_type == "offsite"
    assert job.salary == "$26/hour-28/hour CAD" and job.workplace_type == "Hybrid"
    assert job.industries == "Financial Services"
    assert job.job_function == "Engineering and Information Technology"
    assert job.seniority == "Not Applicable" and job.employment_type == "Full-time"
    assert job.is_internship  # LinkedIn says Full-time; the title says intern
    assert job.posted_at == "2026-12-01T14:00:00+00:00"  # "3 hours ago", not the bare date
    other = merge_card_and_detail(cards[1], {}, None, now=NOW)
    assert other.insights == "Actively Hiring" and other.posted_at.startswith("2026-11-30")


def test_parse_applicants():
    assert parse_applicants("90 applicants") == 90
    assert parse_applicants("Over 200 applicants") == 200
    assert parse_applicants("Be among the first 25 applicants") == 25
    assert parse_applicants("1,204 applicants") == 1204
    assert parse_applicants(None) is None


def test_find_salary():
    assert find_salary("CA$80,000.00/yr - CA$95,000.00/yr", "anything") == "CA$80,000.00/yr - CA$95,000.00/yr"
    assert find_salary(None, "Salary Range: $26/hour-28/hour CAD. Please note") == "$26/hour-28/hour CAD"
    assert find_salary(None, "The base pay range is $85,000 - $105,000 per year plus bonus.") == "$85,000 - $105,000 per year"
    assert find_salary(None, "Pay: $22.50 per hour") == "$22.50 per hour"
    # A dollar figure with no pay word nearby is not a salary.
    assert find_salary(None, "We manage $5 billion in assets.") is None


def test_guess_workplace():
    assert guess_workplace("Toronto, ON (Remote)", "Dev", "") == "Remote"
    assert guess_workplace("Toronto", "Dev", "Hybrid (2-3 days/week in the office)") == "Hybrid"
    assert guess_workplace("Toronto", "Dev", "This is a fully remote role.") == "Remote"
    assert guess_workplace("Toronto", "Dev", "This role is on-site in Vaughan.") == "On-site"
    assert guess_workplace("Toronto", "Dev", "Remote monitoring tools experience") is None


def test_posted_prefers_precise_relative_text():
    assert parse_posted("2026-12-01", "10 minutes ago", NOW).isoformat() == "2026-12-01T16:50:00+00:00"
    assert parse_posted("2026-11-28", "3 days ago", NOW).date().isoformat() == "2026-11-28"


def test_rate_limit_status_is_a_block():
    class Page:
        url = "https://www.linkedin.com/jobs/search/?keywords=x"

    class Resp:
        def __init__(self, status):
            self.status = status

    _check_blocked(Page(), Resp(200))
    for status in (429, 999):
        with pytest.raises(SourceBlocked):
            _check_blocked(Page(), Resp(status))


def test_signin_page_is_a_soft_block():
    class Page:
        url = "https://www.linkedin.com/authwall?trk=x"

    with pytest.raises(SignInWall):
        _check_blocked(Page())
    Page.url = "https://www.linkedin.com/checkpoint/challenge"
    with pytest.raises(SourceBlocked) as e:
        _check_blocked(Page())
    assert not isinstance(e.value, SignInWall)


class WallPage:
    """goto lands on the sign-in page `walls` times, then on the real page."""

    def __init__(self, walls):
        self.walls, self.url, self.gotos = walls, "", 0

    def goto(self, url, **kw):
        self.gotos += 1
        self.url = "https://www.linkedin.com/authwall" if self.gotos <= self.walls else url
        return None


def _src(monkeypatch, waits, **kw):
    import jobtracker.scrapers.linkedin as li

    monkeypatch.setattr(li.time, "sleep", waits.append)
    return LinkedInSource(headless=True, delay_seconds=[0, 0], page_timeout_seconds=1, **kw)


def test_signin_page_is_retried_after_short_waits(monkeypatch):
    waits = []
    src = _src(monkeypatch, waits, signin_retry_minutes=[1, 2, 3, 4, 5])
    page = WallPage(walls=2)
    src._goto(page, "https://www.linkedin.com/jobs/search/?keywords=x")
    assert page.gotos == 3 and src.page_loads == 3
    assert [w for w in waits if w] == [60, 120]


def test_signin_page_that_stays_becomes_a_block(monkeypatch):
    waits = []
    src = _src(monkeypatch, waits, signin_retry_minutes=[1, 2])
    with pytest.raises(SourceBlocked) as e:
        src._goto(WallPage(walls=99), "https://www.linkedin.com/jobs/search/?keywords=x")
    assert not isinstance(e.value, SignInWall) and [w for w in waits if w] == [60, 120]


def test_signin_retries_respect_page_budget(monkeypatch):
    from jobtracker.scrapers.base import PageBudgetExhausted

    src = _src(monkeypatch, [], signin_retry_minutes=[1, 2, 3], max_page_loads=2)
    with pytest.raises(PageBudgetExhausted):
        src._goto(WallPage(walls=99), "https://www.linkedin.com/jobs/search/?keywords=x")
