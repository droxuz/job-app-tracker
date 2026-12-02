import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from jobtracker.scrapers.linkedin import (EXTRACT_CARDS_JS, EXTRACT_DETAIL_JS, build_search_url,
                                          merge_card_and_detail, relative_to_datetime)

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
