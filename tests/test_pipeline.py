import json

from jobtracker import db, discovery, export
from jobtracker.config import Config, Search
from jobtracker.gmail.sync import import_messages
from jobtracker.scrapers.base import JobPosting


def cfg(tmp_path, cap=10):
    return Config(base=tmp_path, database=tmp_path / "t.db",
                  discovery={"max_jobs_per_day": cap, "min_jobs_per_day": 5, "max_age_days": 7},
                  searches=[Search("swe intern", "Toronto"), Search("swe", "Toronto")], gmail={}, web={})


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
