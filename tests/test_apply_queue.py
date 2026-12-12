"""Apply queue, mark, per-source caps and the morning/evening run order."""
from datetime import datetime, timedelta, timezone

from jobtracker import db, discovery
from jobtracker.apply import queue
from jobtracker.config import DISCOVERY_DEFAULTS, GMAIL_DEFAULTS, WEB_DEFAULTS, Config, Search
from jobtracker.scrapers.base import JobPosting

RECENT = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()


def add_job(conn, ext, company, title, **kw):
    job_id, _ = db.upsert_job(conn, JobPosting("indeed", ext, title, company, url=f"https://x/{ext}",
                                               posted_at=RECENT, **kw).to_row())
    return job_id


def test_queue_skips_applied_and_marked(tmp_path):
    with db.session(tmp_path / "t.db") as conn:
        a = add_job(conn, "1", "Sun Life", "Software Developer Intern")
        b = add_job(conn, "2", "Sun Life", "Data Analyst Intern")
        c = add_job(conn, "3", "Shopify", "Developer Intern")
        d = add_job(conn, "4", "TD", "Software Engineer Intern")
        old = db.upsert_job(conn, JobPosting("indeed", "5", "Dev", "Old Co", posted_at="2020-01-01T00:00:00+00:00")
                            .to_row())[0]
        # Gmail saw a confirmation for the Sun Life developer role ("Sunlife" spelling).
        app = db.create_application(conn, company="Sunlife", title="Software Developer Intern", origin="gmail")
        db.record_status(conn, app, "applied", source="gmail")
        queue.mark(conn, c, "prepared", resume="resumes/tailored/3-shopify.md")
        conn.commit()

        q = queue.build(conn)
        ids = [x["job_id"] for x in q]
        assert a not in ids and c not in ids and old not in ids   # applied, prepared, too old
        assert set(ids) == {b, d}
        sun = next(x for x in q if x["job_id"] == b)
        assert sun["applied_there_before"] == ["Software Developer Intern"] and sun["internship"]
        assert "applied here before" in queue.to_markdown(q)

        queue.mark(conn, d, "applied")
        row = conn.execute("SELECT status, origin FROM applications WHERE job_id=?", (d,)).fetchone()
        assert row["status"] == "applied" and row["origin"] == "claude-apply"
        assert [x["job_id"] for x in queue.build(conn)] == [b]


def test_old_handoff_rows_stay_out_of_the_queue(tmp_path):
    with db.session(tmp_path / "t.db") as conn:
        j = add_job(conn, "1", "RBC", "Data Intern")
        conn.execute("UPDATE jobs SET apply_state='handoff' WHERE id=?", (j,))
        assert queue.build(conn) == []
        import pytest
        with pytest.raises(ValueError):
            queue.mark(conn, j, "handoff")


class Many:
    def __init__(self, name, n):
        self.name, self.n = name, n

    def search(self, keywords, location, *, max_age_days, limit, seen, **kw):
        count = 0
        for i in range(self.n):
            if count >= limit:
                return
            if not seen(str(i)):
                count += 1
                yield JobPosting(self.name, str(i), f"Role {self.name} {i}", f"Co {self.name} {i}", posted_at=RECENT)

    def close(self):
        pass


def test_source_caps_keep_linkedin_small(tmp_path):
    c = Config(base=tmp_path, database=tmp_path / "t.db",
               discovery={**DISCOVERY_DEFAULTS, "max_jobs_per_day": 30, "sources": ["linkedin", "jobspy:indeed"],
                          "source_caps": {"linkedin": 5}},
               searches=[Search("dev", "Toronto")], gmail=dict(GMAIL_DEFAULTS), web=dict(WEB_DEFAULTS))
    made = {"linkedin": Many("linkedin", 50), "jobspy:indeed": Many("indeed", 50)}
    orig = discovery.run
    discovery.run = lambda cfg, **kw: orig(cfg, source=made[kw["source_name"]], **kw)
    try:
        s = discovery.run_all(c)
    finally:
        discovery.run = orig
    assert s["sources"]["linkedin"]["inserted"] == 5 and s["sources"]["jobspy:indeed"]["inserted"] == 25


def test_daily_runs_gmail_first_and_evening_only_gmail(tmp_path, monkeypatch):
    import jobtracker.__main__ as cli
    import jobtracker.gmail.sync as gsync

    order = []
    monkeypatch.setattr(gsync, "sync_gmail", lambda cfg: order.append("gmail") or {})
    monkeypatch.setattr(discovery, "run_all", lambda cfg: order.append("discover") or {})
    cfgfile = tmp_path / "config.toml"
    cfgfile.write_text(f'database = "{(tmp_path / "t.db").as_posix()}"\n')
    assert cli.main(["--config", str(cfgfile), "daily"]) == 0
    assert order == ["gmail", "discover"] and (tmp_path / "apply_queue.md").exists()
    order.clear()
    assert cli.main(["--config", str(cfgfile), "daily", "--evening"]) == 0
    assert order == ["gmail"]


def test_queue_not_written_when_gmail_sync_fails(tmp_path, monkeypatch):
    import jobtracker.__main__ as cli
    import jobtracker.gmail.sync as gsync

    def boom(cfg):
        raise RuntimeError("token expired")

    monkeypatch.setattr(gsync, "sync_gmail", boom)
    monkeypatch.setattr(discovery, "run_all", lambda cfg: {})
    cfgfile = tmp_path / "config.toml"
    cfgfile.write_text(f'database = "{(tmp_path / "t.db").as_posix()}"\n')
    assert cli.main(["--config", str(cfgfile), "daily"]) == 1
    assert not (tmp_path / "apply_queue.md").exists()
    monkeypatch.setattr(gsync, "sync_gmail", lambda cfg: {"stopped_early": True})
    cli.main(["--config", str(cfgfile), "daily"])
    assert not (tmp_path / "apply_queue.md").exists()


def test_empty_sources_is_an_error(tmp_path):
    import pytest

    from jobtracker.config import load

    cfg = tmp_path / "c.toml"
    cfg.write_text("[discovery]\nsources = []\n")
    with pytest.raises(ValueError, match="sources is empty"):
        load(cfg)


def test_limit_below_floor_lowers_target(tmp_path, caplog):
    from jobtracker.config import load

    path = tmp_path / "c.toml"
    path.write_text(f'database = "{tmp_path / "t.db"}"\n[discovery]\nsources = ["jobspy:indeed"]\n'
                    "min_jobs_per_day = 10\nmax_jobs_per_day = 60\n")
    cfg = load(path)
    with db.session(cfg.database) as conn:
        for i in range(5):
            add_job(conn, f"t{i}", f"Co {i}", f"Role {i}")
    caplog.set_level("INFO")
    out = discovery.run_all(cfg, limit=5)
    assert out["inserted"] == 0 and out["sources"]["jobspy:indeed"]["remaining_before"] == 0
    assert "target 10-5" not in caplog.text and "already met" in caplog.text
