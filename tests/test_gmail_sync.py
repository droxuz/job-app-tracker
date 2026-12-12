"""Gmail sync against a fake Gmail API: pacing, rate-limit handling, and resuming."""
import base64
import json

import httplib2
import pytest
from googleapiclient.errors import HttpError

from jobtracker import db
from jobtracker.config import DISCOVERY_DEFAULTS, GMAIL_DEFAULTS, WEB_DEFAULTS, Config
from jobtracker.gmail import sync

RATE_LIMIT = json.dumps({"error": {"errors": [{"reason": "rateLimitExceeded"}], "code": 403}}).encode()


def _raw(subject, body, sender="Acme Recruiting <jobs@acme.com>"):
    return {"payload": {"headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": subject}],
                        "mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()}}}


class Req:
    def __init__(self, fn):
        self.fn = fn

    def execute(self, num_retries=0):
        return self.fn()


class FakeGmail:
    """messages().list/get; `fail_on` makes a get raise a rate-limit error that many times."""

    def __init__(self, msgs, fail_on=None, fail_times=1):
        self.msgs = msgs  # id -> raw message, newest first
        self.gets = []
        self.fail_on, self.fail_left = fail_on, fail_times

    def users(self):
        return self

    def messages(self):
        return self

    def list(self, userId, q, pageToken, maxResults):
        return Req(lambda: {"messages": [{"id": i} for i in self.msgs]})

    def get(self, userId, id, format):
        def run():
            self.gets.append(id)
            if id == self.fail_on and self.fail_left > 0:
                self.fail_left -= 1
                raise HttpError(httplib2.Response({"status": 403}), RATE_LIMIT)
            m = dict(self.msgs[id], id=id, threadId=id, internalDate=str(1780000000000 + int(id) * 1000))
            return m
        return Req(run)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(sync.time, "sleep", lambda s: None)
    return Config(base=tmp_path, database=tmp_path / "t.db", discovery=dict(DISCOVERY_DEFAULTS), searches=[],
                  gmail={**GMAIL_DEFAULTS, "requests_per_second": 0}, web=dict(WEB_DEFAULTS))


MSGS = {
    "3": _raw("Acme | Interview invitation", "We'd like to invite you to an interview for the Developer role. Please share your availability."),
    "2": _raw("Weekly newsletter", "Read our blog"),
    "1": _raw("Thank you for applying to Acme", "We received your application for the Developer position."),
}


def test_rate_limit_waits_and_retries(cfg, monkeypatch):
    fake = FakeGmail(MSGS, fail_on="2", fail_times=1)
    monkeypatch.setattr(sync, "_service", lambda c: fake)
    stats = sync.sync_gmail(cfg)
    assert fake.gets == ["1", "2", "2", "3"]          # oldest first, "2" retried once
    assert stats["updated"] == 2 and stats["skipped"] == 1
    with db.session(cfg.database) as conn:
        assert conn.execute("SELECT status FROM applications").fetchone()[0] == "interview"


def test_interrupted_sync_resumes_without_refetching(cfg, monkeypatch):
    fake = FakeGmail(MSGS, fail_on="3", fail_times=99)   # quota never recovers during this run
    monkeypatch.setattr(sync, "_service", lambda c: fake)
    stats = sync.sync_gmail(cfg, batch_size=1)
    assert stats["stopped_early"] and stats["remaining"] == 1   # stops cleanly instead of crashing
    with db.session(cfg.database) as conn:
        assert db.get_state(conn, "gmail_last_sync") is None   # next run still uses the long lookback
        assert conn.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0] == 2

    fake2 = FakeGmail(MSGS)
    monkeypatch.setattr(sync, "_service", lambda c: fake2)
    stats = sync.sync_gmail(cfg)
    assert fake2.gets == ["3"]                           # only the message that wasn't done
    assert stats["duplicates"] == 2 and stats["updated"] == 1
    fake3 = FakeGmail(MSGS)
    monkeypatch.setattr(sync, "_service", lambda c: fake3)
    sync.sync_gmail(cfg)
    assert fake3.gets == []                              # nothing new: no fetches at all


def test_pace_halves_on_each_rate_limit(cfg, monkeypatch):
    fake = FakeGmail(MSGS, fail_on="2", fail_times=2)
    monkeypatch.setattr(sync, "_service", lambda c: fake)
    seen = []
    orig = sync._Pacer.slow_down
    monkeypatch.setattr(sync._Pacer, "slow_down", lambda self: (orig(self), seen.append(self.per_second)))
    cfg.gmail["requests_per_second"] = 2
    stats = sync.sync_gmail(cfg)
    assert seen == [1.0, 0.5] and "stopped_early" not in stats


def test_unknown_top_level_key_rejected(tmp_path):
    from jobtracker.config import load

    p = tmp_path / "config.toml"
    p.write_text('timzone = "America/Toronto"\n')
    with pytest.raises(ValueError, match="timzone"):
        load(p)


def test_query_matches_content_not_senders(tmp_path):
    from jobtracker.config import _OLD_GMAIL_QUERY, GMAIL_QUERY, load

    assert '"thank you for your application"' in GMAIL_QUERY and "-from:(jobalerts-noreply@linkedin.com" in GMAIL_QUERY
    # A config.toml copied from the old example still carries the sender-list query; it gets the new one.
    p = tmp_path / "config.toml"
    p.write_text("[gmail]\nquery = '%s'\n" % _OLD_GMAIL_QUERY)
    assert load(p).gmail["query"] == GMAIL_QUERY
    p.write_text("[gmail]\nquery = 'label:jobs'\n")
    assert load(p).gmail["query"] == "label:jobs"


def test_search_window():
    g = dict(GMAIL_DEFAULTS)
    assert sync.search_window(g, None) == "newer_than:180d"                        # first sync
    assert sync.search_window(g, "2026-12-08T12:00:00+00:00", full=True) == "newer_than:180d"
    # later syncs: since the last finished sync, minus 2 days of overlap
    assert sync.search_window(g, "2026-12-08T12:00:00+00:00") == "after:1796558400"  # 2026-12-06T12:00Z
    assert sync.search_window({**g, "initial_lookback": "6m"}, None) == "newer_than:180d"


def test_cooldowns_come_from_config(cfg, monkeypatch):
    waits = []
    monkeypatch.setattr(sync.time, "sleep", waits.append)
    fake = FakeGmail(MSGS, fail_on="1", fail_times=99)
    monkeypatch.setattr(sync, "_service", lambda c: fake)
    stats = sync.sync_gmail(cfg)
    assert waits == [60, 120, 180, 240, 300] and stats["stopped_early"]


def test_bad_lookback_rejected(tmp_path):
    from jobtracker.config import load

    p = tmp_path / "config.toml"
    p.write_text('[gmail]\nincremental_lookback = "2 days"\n')
    with pytest.raises(ValueError, match="2 days"):
        load(p)


def test_replies_in_a_thread_share_one_application(tmp_path):
    confirmation = {
        "id": "a", "thread_id": "t1", "date": "2026-11-01T12:00:00Z",
        "from": '"Mackenzie Investments @ icims" <mackenzieinvestments+autoreply@talent.icims.com>',
        "subject": "Thank you for applying at CA-ON-Greater Toronto Area",
        "body": "Thank you very much for your recent application to the Summer Intern 2027 - Data Engineering "
                "position at Mackenzie Investments.",
    }
    reply = {
        "id": "b", "thread_id": "t1", "date": "2026-11-08T12:00:00Z",
        "from": "Jane Doe <jane.doe@igmfinancial.com>", "subject": "Re: Thank you for applying",
        "body": "Hi Andrew, we'd like to invite you to an interview for the Data Engineering Intern role at "
                "IGM Financial. Please share your availability.",
    }
    # On its own the reply names another company and role, so it would start a new application.
    assert sync.classify(reply["subject"], reply["body"], reply["from"]).company == "IGM Financial"
    with db.session(tmp_path / "t.db") as conn:
        stats = sync.import_messages(conn, [reply, confirmation])
        rows = [tuple(r) for r in conn.execute("SELECT company, title, status FROM applications")]
    assert stats["created"] == 1 and stats["matched"] == 1
    assert rows == [("Mackenzie Investments", "Summer Intern 2027 - Data Engineering", "interview")]


def test_old_database_gets_thread_column(tmp_path):
    import sqlite3

    old = sqlite3.connect(tmp_path / "old.db")
    old.execute("CREATE TABLE status_events (id INTEGER PRIMARY KEY, application_id INTEGER NOT NULL, "
                "status TEXT NOT NULL, occurred_at TEXT NOT NULL, source TEXT NOT NULL, email_id TEXT UNIQUE)")
    old.close()
    with db.session(tmp_path / "old.db") as conn:
        assert "thread_id" in {r[1] for r in conn.execute("PRAGMA table_info(status_events)")}


def test_role_only_email_joins_the_one_application_with_that_role(tmp_path):
    generac = {"id": "g", "thread_id": "tg", "date": "2026-12-10T03:01:37Z", "from": "generac@myworkday.com",
               "subject": "Your application for Software Engineer co-op is on its way",
               "body": "Thank you for applying to the Software Engineer co-op and for your interest in Generac."}
    indeed = {"id": "i", "thread_id": "ti", "date": "2026-12-10T03:05:00Z", "from": "Indeed Apply <indeedapply@indeed.com>",
              "subject": "Indeed Application: Software Engineer co-op",
              "body": "Your application has been submitted. Good luck! If you notice an error, please Contact Indeed."}
    unknown = dict(indeed, id="u", thread_id="tu", subject="Indeed Application: Backend Developer")
    c = sync.classify(indeed["subject"], indeed["body"], indeed["from"])
    assert c.company is None and c.title == "Software Engineer co-op"  # the job board isn't the employer
    with db.session(tmp_path / "t.db") as conn:
        stats = sync.import_messages(conn, [generac, indeed, unknown])
        rows = [tuple(r) for r in conn.execute("SELECT company, title FROM applications")]
        events = conn.execute("SELECT count(*) FROM status_events").fetchone()[0]
    assert rows == [("Generac", "Software Engineer co-op")] and events == 2
    assert stats["skipped"] == 1  # no application has the Backend Developer role, so nothing to join
