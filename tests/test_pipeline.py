import json

from jobtracker import db, discovery, export
from jobtracker.config import DISCOVERY_DEFAULTS, GMAIL_DEFAULTS, WEB_DEFAULTS, Config, Search
from jobtracker.gmail.sync import import_messages
from jobtracker.scrapers.base import JobPosting


def cfg(tmp_path, cap=10):
    return Config(base=tmp_path, database=tmp_path / "t.db",
                  discovery={**DISCOVERY_DEFAULTS, "max_jobs_per_day": cap},
                  searches=[Search("swe intern", "Toronto"), Search("swe", "Toronto")],
                  gmail=dict(GMAIL_DEFAULTS), web=dict(WEB_DEFAULTS))


class FakeSource:
    name = "linkedin"

    def __init__(self):
        self.n = 0

    def search(self, keywords, location, *, max_age_days, limit, seen, **kw):
        for _ in range(limit):
            self.n += 1
            ext = str(1000 + self.n)
            if seen(ext):
                continue
            yield JobPosting("linkedin", ext, f"{keywords} {self.n}", f"Co{self.n}", location=location,
                             posted_at=db.utcnow(), employment_type="Internship" if "intern" in keywords else "Full-time")

    def close(self):
        pass


def test_daily_cap(tmp_path):
    c = cfg(tmp_path, cap=7)
    s = discovery.run(c, source=FakeSource())
    assert s["inserted"] == 7
    again = discovery.run(c, source=FakeSource())
    assert again["inserted"] == 0 and again["remaining_before"] == 0
    with db.session(c.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE is_internship=1").fetchone()[0] == 4


class LimitedSource:
    """Each keyword has a fixed number of postings; records how many each search was asked for."""
    name = "linkedin"

    def __init__(self, available):
        self.available = available
        self.calls = []

    def search(self, keywords, location, *, max_age_days, limit, seen, **kw):
        self.calls.append((keywords, limit))
        out = 0
        for k in range(self.available[keywords]):
            ext = f"{keywords}-{k}"
            if out >= limit:
                return
            if seen(ext):
                continue
            out += 1
            yield JobPosting("linkedin", ext, f"{keywords} {k}", f"Co{k}", location=location,
                             posted_at=db.utcnow(), search_keywords=keywords)

    def close(self):
        pass


def three_search_cfg(tmp_path, cap=10):
    c = cfg(tmp_path, cap=cap)
    c.searches = [Search("a", "Toronto"), Search("b", "Toronto"), Search("c", "Toronto")]
    return c


def per_keyword(c):
    with db.session(c.database) as conn:
        return dict(conn.execute("SELECT search_keywords, COUNT(*) FROM jobs GROUP BY search_keywords").fetchall())


def test_split_quota():
    assert discovery.split_quota(10, 3) == [4, 3, 3]
    assert discovery.split_quota(10, 2) == [5, 5]
    assert discovery.split_quota(2, 3) == [1, 1, 0]
    assert all(sum(discovery.split_quota(t, n)) == t for t in range(0, 30) for n in range(1, 8))


def test_even_split_fills_quota(tmp_path):
    c = three_search_cfg(tmp_path)
    src = LimitedSource({"a": 50, "b": 50, "c": 50})
    assert discovery.run(c, source=src)["inserted"] == 10
    assert per_keyword(c) == {"a": 4, "b": 3, "c": 3}
    assert src.calls == [("a", 4), ("b", 3), ("c", 3)]


def test_short_search_is_topped_up_by_others(tmp_path):
    c = three_search_cfg(tmp_path)
    src = LimitedSource({"a": 50, "b": 1, "c": 50})
    assert discovery.run(c, source=src)["inserted"] == 10
    assert per_keyword(c) == {"a": 5, "b": 1, "c": 4}
    # b ran dry in round one and is not searched again.
    assert [k for k, _ in src.calls].count("b") == 1


def test_stops_when_every_search_is_exhausted(tmp_path):
    c = three_search_cfg(tmp_path)
    src = LimitedSource({"a": 2, "b": 1, "c": 3})
    assert discovery.run(c, source=src)["inserted"] == 6
    assert len(src.calls) <= 6


class BlockedSource:
    name = "linkedin"

    def __init__(self):
        self.calls = 0
        self.page_loads = 1

    def search(self, *a, **kw):
        self.calls += 1
        raise discovery.SourceBlocked("LinkedIn answered HTTP 999 (rate limited).")
        yield  # pragma: no cover

    def close(self):
        pass


def test_block_starts_cooldown_and_backoff_doubles(tmp_path):
    from datetime import datetime, timezone

    c = cfg(tmp_path)
    src = BlockedSource()
    s = discovery.run(c, source=src)
    assert "Paused until" in s["blocked"]
    # The next run doesn't touch LinkedIn at all.
    again = discovery.run(c, source=src)
    assert src.calls == 1 and again["blocked"].startswith("Cooling down")
    with db.session(c.database) as conn:
        first = datetime.fromisoformat(db.get_state(conn, "cooldown_until:linkedin"))
        assert 1.9 < (first - datetime.now(timezone.utc)).total_seconds() / 3600 <= 2
        db.set_state(conn, "cooldown_until:linkedin", "2000-01-01T00:00:00+00:00")  # cooldown over
    discovery.run(c, source=src)  # blocked again straight away
    with db.session(c.database) as conn:
        second = datetime.fromisoformat(db.get_state(conn, "cooldown_until:linkedin"))
        assert 3.9 < (second - datetime.now(timezone.utc)).total_seconds() / 3600 <= 4
        db.set_state(conn, "cooldown_until:linkedin", "2000-01-01T00:00:00+00:00")
    # A clean run resets the backoff.
    discovery.run(c, source=FakeSource())
    with db.session(c.database) as conn:
        assert db.get_state(conn, "block_streak:linkedin") == "0"


class BudgetedSource(FakeSource):
    """Charges one page load per job, like the real scraper's job pages."""

    def __init__(self):
        super().__init__()
        self.max_page_loads = None
        self.page_loads = 0

    def search(self, keywords, location, **kw):
        for job in super().search(keywords, location, **kw):
            if self.page_loads >= self.max_page_loads:
                raise discovery.PageBudgetExhausted("budget used")
            self.page_loads += 1
            yield job


def test_daily_page_budget_is_shared_across_runs(tmp_path):
    c = cfg(tmp_path)
    c.discovery["max_page_loads_per_day"] = 6
    s = discovery.run(c, source=BudgetedSource())
    assert s["inserted"] == 6 and s["page_loads"] == 6 and s["blocked"] is None
    # Budget spent: a second run the same day stops before opening anything.
    src = BudgetedSource()
    assert discovery.run(c, source=src)["inserted"] == 0 and src.page_loads == 0


def test_status_progression(tmp_path):
    msgs = [
        {"id": "m1", "from": "Shopify Recruiting <no-reply@greenhouse.io>", "subject": "Thank you for applying to Shopify",
         "date": "2026-11-01T10:00:00Z", "body": "We received your application for the Software Engineer Intern position."},
        {"id": "m2", "from": "Shopify Recruiting <no-reply@greenhouse.io>", "subject": "Shopify - Interview invitation",
         "date": "2026-11-10T10:00:00Z", "body": "We'd like to schedule a call to discuss your application. Share your availability."},
        # A late duplicate confirmation must not move it back to applied.
        {"id": "m3", "from": "Shopify Recruiting <no-reply@greenhouse.io>", "subject": "Thank you for applying to Shopify",
         "date": "2026-11-12T10:00:00Z", "body": "We received your application."},
    ]
    with db.session(tmp_path / "t.db") as conn:
        s = import_messages(conn, msgs)
        assert s["created"] == 1 and s["updated"] == 3
        a = conn.execute("SELECT * FROM applications").fetchone()
        assert a["status"] == "interview" and a["applied_at"].startswith("2026-11-01")
        assert a["title"] == "Software Engineer Intern"
        # Re-import is a no-op.
        assert import_messages(conn, msgs)["duplicates"] == 3
        rej = [{"id": "m4", "from": "Shopify <no-reply@greenhouse.io>", "subject": "Your application to Shopify",
                "date": "2026-11-20T10:00:00Z", "body": "Unfortunately we will not be moving forward."}]
        import_messages(conn, rej)
        assert conn.execute("SELECT status FROM applications").fetchone()[0] == "rejected"
        assert len(export.to_xlsx(conn)) > 1000
        assert "Shopify" in export.to_csv(conn, "events")


def test_web_smoke(tmp_path):
    from jobtracker.web.app import create_app

    c = cfg(tmp_path)
    discovery.run(c, source=FakeSource())
    client = create_app(c).test_client()
    assert client.get("/jobs").status_code == 200
    r = client.post("/applications", data={"company": "Acme", "title": "Dev", "status": "applied"})
    assert r.status_code == 302
    page = client.get("/").get_data(as_text=True)
    assert "Acme" in page
    client.post("/jobs/1/track", data={"status": "applied"})
    apps = json.loads(client.get("/api/applications").data)
    assert {a["company"] for a in apps} >= {"Acme", "Co1"}
    assert client.get("/applications/1").status_code == 200
    assert client.get("/export.xlsx").status_code == 200


def test_config_values_reach_scraper(tmp_path):
    import pytest

    from jobtracker.config import load
    from jobtracker.scrapers import make_source

    p = tmp_path / "config.toml"
    p.write_text('[discovery]\ndelay_seconds = [1, 2]\npage_timeout_seconds = 20\nmax_jobs_per_day = 6\n'
                 'signin_retry_minutes = [0.5, 1]\n'
                 '[[discovery.searches]]\nkeywords = "x"\n')
    c = load(p)
    src = make_source("linkedin", c.discovery, c.base)
    assert src.delay == (1, 2) and src.timeout_ms == 20000 and src.signin_retry_minutes == (0.5, 1)
    assert c.discovery["max_jobs_per_day"] == 6 and c.discovery["max_age_days"] == 7  # unset -> default
    p.write_text('[discovery]\ndelay_secs = [1, 2]\n')                                  # typo is caught
    with pytest.raises(ValueError, match="delay_secs"):
        load(p)


def test_linkedin_block_pauses_jobspy_linkedin_too(tmp_path):
    c = cfg(tmp_path)
    discovery.run(c, source=BlockedSource())                     # the built-in scraper gets a 429
    other = FakeSource()
    s = discovery.run(c, source_name="jobspy:linkedin", source=other)
    assert s["blocked"].startswith("Cooling down") and s["inserted"] == 0
    # Indeed is a different site and carries on.
    assert not discovery.run(c, source_name="jobspy:indeed", source=FakeSource())["blocked"]
