"""JobSpy and company-board sources, with canned responses (no network)."""
from datetime import date, datetime, timedelta, timezone

import pytest

from jobtracker import db, discovery
from jobtracker.config import DISCOVERY_DEFAULTS, GMAIL_DEFAULTS, WEB_DEFAULTS, Config, Search, load
from jobtracker.scrapers import make_source
from jobtracker.scrapers.base import SourceBlocked
from jobtracker.scrapers.boards import BoardsSource, workday_api, workday_posted
from jobtracker.scrapers.jobspy_source import JobSpySource

NOW = datetime.now(timezone.utc)
RECENT = (NOW - timedelta(days=2)).isoformat()
OLD = (NOW - timedelta(days=30)).isoformat()


class DF:
    """Just enough of a pandas DataFrame."""

    def __init__(self, rows, errors=None):
        self.rows, self.attrs = rows, {"errors": errors or {}}

    def to_dict(self, orient):
        return self.rows


def jobspy_row(i, **kw):
    return {"id": f"in-{i}", "site": "indeed", "job_url": f"https://ca.indeed.com/viewjob?jk={i}",
            "title": f"Software Developer Intern {i}", "company": "Acme", "location": "Toronto, ON, Canada",
            "date_posted": date.today(), "job_type": "internship", "min_amount": 25.0, "max_amount": 30.0,
            "currency": "CAD", "interval": "hourly", "is_remote": False, "description": "Build things",
            "job_url_direct": float("nan"), **kw}


def test_jobspy_maps_rows_and_skips_known():
    calls = []

    def scrape(**kw):
        calls.append(kw)
        return DF([jobspy_row(1), jobspy_row(2), jobspy_row(3)])

    src = JobSpySource("indeed", scrape=scrape)
    jobs = list(src.search("software intern", "Toronto", max_age_days=7, limit=2, seen=lambda e: e == "in-1",
                           job_type=["I"]))
    assert [j.external_id for j in jobs] == ["in-2", "in-3"]
    j = jobs[0]
    assert j.source == "indeed" and j.is_internship and j.employment_type == "Internship"
    assert j.salary == "CAD 25-30 /hourly" and j.posted_at.startswith(date.today().isoformat())
    assert j.apply_type is None  # NaN job_url_direct is treated as missing
    assert calls[0]["hours_old"] == 168 and calls[0]["job_type"] == "internship"
    assert calls[0]["country_indeed"] == "canada" and calls[0]["site_name"] == ["indeed"]


def test_jobspy_pages_past_known_postings():
    """The first page is all postings saved earlier, so the search reads on with an offset."""
    rows, calls = [jobspy_row(i) for i in range(100)], []

    def scrape(**kw):
        calls.append(kw)
        return DF(rows[kw["offset"]:kw["offset"] + kw["results_wanted"]])

    src = JobSpySource("indeed", scrape=scrape)
    jobs = list(src.search("x", "y", limit=3, seen=lambda e: int(e[3:]) < 25, job_type=["I"]))
    assert [j.external_id for j in jobs] == ["in-25", "in-26", "in-27"]
    assert [c["offset"] for c in calls] == [0, 10, 20] and src.page_loads == 3
    assert all(c["job_type"] == "internship" for c in calls)  # every page keeps the filter

    calls.clear()
    src = JobSpySource("indeed", max_results_per_search=30, scrape=scrape)
    assert list(src.search("x", "y", limit=3, seen=lambda e: True)) == []
    assert [c["offset"] for c in calls] == [0, 10, 20]  # stops at max_results_per_search


def test_jobspy_linkedin_ids_match_builtin_scraper():
    src = JobSpySource("linkedin", scrape=lambda **kw: DF([jobspy_row(1, id="li-4012345678", site="linkedin")]))
    assert next(src.search("x", "y")).external_id == "4012345678"


def test_jobspy_rate_limit_is_a_block():
    src = JobSpySource("indeed", scrape=lambda **kw: DF([], errors={"indeed": "HTTP 429 Too Many Requests"}))
    with pytest.raises(SourceBlocked):
        list(src.search("x", "y"))


FEEDS = {
    "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": {"jobs": [
        {"id": 11, "title": "Software Engineer Intern", "absolute_url": "https://boards.greenhouse.io/acme/jobs/11",
         "location": {"name": "Toronto, ON"}, "first_published": RECENT, "content": "&lt;p&gt;Hi&lt;/p&gt;"},
        {"id": 12, "title": "Account Executive", "location": {"name": "Toronto"}, "first_published": RECENT},
        {"id": 13, "title": "Software Engineer", "location": {"name": "Toronto"}, "first_published": OLD},
        {"id": 14, "title": "Software Engineer", "location": {"name": "Berlin"}, "first_published": RECENT},
    ]},
    "https://api.lever.co/v0/postings/beta?mode=json": [
        {"id": "abc", "text": "Data Engineer", "createdAt": int(NOW.timestamp() * 1000) - 86400000,
         "hostedUrl": "https://jobs.lever.co/beta/abc", "categories": {"location": "Remote - Canada",
                                                                       "commitment": "Full-time"},
         "workplaceType": "remote", "descriptionPlain": "Pipelines"},
    ],
    "https://api.ashbyhq.com/posting-api/job-board/gamma?includeCompensation=true": {"jobs": [
        {"id": "u1", "title": "Backend Developer (Co-op)", "location": "Toronto", "publishedAt": RECENT,
         "employmentType": "Intern", "jobUrl": "https://jobs.ashbyhq.com/gamma/u1", "isListed": True},
    ]},
    "https://td.wd3.myworkdayjobs.com/wday/cxs/td/TD_Bank_Careers/jobs": {"jobPostings": [
        {"title": "Software Engineer I", "externalPath": "/job/Toronto/Software-Engineer-I_R123",
         "locationsText": "Toronto, Ontario", "postedOn": "Posted 3 Days Ago", "bulletFields": ["R123"]},
        {"title": "Software Engineer II", "externalPath": "/job/x_R100", "locationsText": "Toronto",
         "postedOn": "Posted 30+ Days Ago", "bulletFields": ["R100"]},
    ]},
}

COMPANIES = [
    {"name": "Acme", "ats": "greenhouse", "slug": "acme"},
    {"name": "Beta", "ats": "lever", "slug": "beta"},
    {"name": "Gamma", "ats": "ashby", "slug": "gamma"},
    {"name": "TD", "ats": "workday", "url": "https://td.wd3.myworkdayjobs.com/en-US/TD_Bank_Careers"},
    {"name": "Broken", "ats": "greenhouse", "slug": "missing"},
]


def fake_fetch(url, body=None):
    if url not in FEEDS:
        raise RuntimeError("404")
    return FEEDS[url]


def boards(**kw):
    return BoardsSource(COMPANIES, title_keywords=["software", "developer", "data"],
                        locations=["toronto", "canada", "remote"], fetch=fake_fetch, **kw)


def test_boards_filter_by_title_location_and_age():
    jobs = list(boards().search("", "", max_age_days=7, limit=10))
    titles = sorted((j.company, j.title) for j in jobs)
    assert titles == [("Acme", "Software Engineer Intern"), ("Beta", "Data Engineer"),
                      ("Gamma", "Backend Developer (Co-op)"), ("TD", "Software Engineer I")]
    by = {j.company: j for j in jobs}
    assert by["Acme"].description == "Hi" and by["Acme"].is_internship
    assert by["Gamma"].is_internship and by["Beta"].workplace_type == "Remote"
    assert by["TD"].url == "https://td.wd3.myworkdayjobs.com/TD_Bank_Careers/job/Toronto/Software-Engineer-I_R123"


def test_boards_fetch_each_company_once_per_run():
    urls = []
    src = BoardsSource(COMPANIES[:1], fetch=lambda u, b=None: (urls.append(u), fake_fetch(u))[1])
    list(src.search("a", "", limit=1))
    list(src.search("b", "", limit=10, seen=lambda e: e.endswith(":11")))
    assert len(urls) == 1


def test_workday_helpers():
    assert workday_api("https://td.wd3.myworkdayjobs.com/en-US/TD_Bank_Careers") == (
        "https://td.wd3.myworkdayjobs.com/TD_Bank_Careers",
        "https://td.wd3.myworkdayjobs.com/wday/cxs/td/TD_Bank_Careers/jobs")
    assert workday_posted("Posted Yesterday", NOW) == NOW - timedelta(days=1)
    assert workday_posted("Posted 30+ Days Ago", NOW) == NOW - timedelta(days=30)


def test_sources_share_cap_and_skip_blocked(tmp_path):
    c = Config(base=tmp_path, database=tmp_path / "t.db",
               discovery={**DISCOVERY_DEFAULTS, "max_jobs_per_day": 3, "sources": ["boards", "jobspy:indeed"],
                          "companies": COMPANIES},
               searches=[Search("software intern", "Toronto")], gmail=dict(GMAIL_DEFAULTS), web=dict(WEB_DEFAULTS))
    made = {"boards": boards(), "jobspy:indeed": JobSpySource(
        "indeed", scrape=lambda **kw: DF([jobspy_row(i) for i in range(5)]))}
    orig = discovery.run
    discovery.run = lambda cfg, **kw: orig(cfg, source=made[kw["source_name"]], **kw)
    try:
        s = discovery.run_all(c)
    finally:
        discovery.run = orig
    # The cap is split between the sources (3 -> 2 + 1), not taken by the first one.
    assert s["inserted"] == 3 and s["sources"]["boards"]["inserted"] == 2
    assert s["sources"]["jobspy:indeed"]["inserted"] == 1

    c.discovery["max_jobs_per_day"] = 6
    made["boards"] = BoardsSource(COMPANIES, fetch=lambda u, b=None: (_ for _ in ()).throw(
        SourceBlocked("HTTP 429")))
    discovery.run = lambda cfg, **kw: orig(cfg, source=made[kw["source_name"]], **kw)
    try:
        s = discovery.run_all(c)
    finally:
        discovery.run = orig
    assert s["sources"]["boards"]["blocked"] and s["sources"]["jobspy:indeed"]["inserted"] == 3
    with db.session(c.database) as conn:
        assert {r[0] for r in conn.execute("SELECT DISTINCT source FROM jobs")} == {"boards", "indeed"}


def test_short_source_leaves_its_share_to_the_others(tmp_path):
    c = Config(base=tmp_path, database=tmp_path / "t.db",
               discovery={**DISCOVERY_DEFAULTS, "max_jobs_per_day": 8, "sources": ["jobspy:indeed", "jobspy:glassdoor"]},
               searches=[Search("software intern", "Toronto")], gmail=dict(GMAIL_DEFAULTS), web=dict(WEB_DEFAULTS))
    made = {"jobspy:indeed": JobSpySource("indeed", scrape=lambda **kw: DF([jobspy_row(i) for i in range(20)])),
            "jobspy:glassdoor": JobSpySource("glassdoor", scrape=lambda **kw: DF(
                [jobspy_row(i, id=f"gd-{i}", title=f"Backend Intern {i}", company=f"Gd{i}") for i in range(1)]))}
    orig = discovery.run
    discovery.run = lambda cfg, **kw: orig(cfg, source=made[kw["source_name"]], **kw)
    try:
        s = discovery.run_all(c)
    finally:
        discovery.run = orig
    assert s["inserted"] == 8
    assert s["sources"]["jobspy:glassdoor"]["inserted"] == 1 and s["sources"]["jobspy:indeed"]["inserted"] == 7


def test_results_that_dont_fit_the_search_are_skipped(tmp_path):
    c = Config(base=tmp_path, database=tmp_path / "t.db",
               discovery={**DISCOVERY_DEFAULTS, "max_jobs_per_day": 10, "sources": ["jobspy:indeed"]},
               searches=[Search("IT intern", "Toronto", job_type=["I", "F", "C"], remote=["1", "2", "3"])],
               gmail=dict(GMAIL_DEFAULTS), web=dict(WEB_DEFAULTS))
    rows = [jobspy_row(1, title="IT Support Analyst", job_type="fulltime"),
            jobspy_row(2, title="IT Intern (May 2027)", job_type=float("nan")),
            jobspy_row(3, title="Network Engineer", job_type=float("nan")),
            jobspy_row(4, title="Software Engineer - Co-op", job_type="fulltime"),
            jobspy_row(5, title="IT Operations Analyst II", job_type="internship")]  # typed as one by the site
    calls = []
    src = JobSpySource("indeed", scrape=lambda **kw: calls.append(kw) or DF(rows))
    s = discovery.run(c, source=src)
    with db.session(c.database) as conn:
        saved = sorted(r[0] for r in conn.execute("SELECT title FROM jobs"))
    assert saved == ["IT Intern (May 2027)", "IT Operations Analyst II", "Software Engineer - Co-op"]
    assert s["rejected"] == 2 and s["inserted"] == 3
    assert calls[0]["job_type"] is None  # three types: Indeed can't filter, so we do


def test_mismatch_checks_job_type_and_workplace():
    from jobtracker.scrapers.base import JobPosting

    def job(**kw):
        return JobPosting("indeed", "1", kw.pop("title", "Developer"), "Acme", **kw)

    s = Search("software developer", "Toronto", job_type=["F"])
    assert discovery.mismatch(job(employment_type="Contract"), s) == "employment type Contract"
    assert discovery.mismatch(job(employment_type="Full-time"), s) is None
    assert discovery.mismatch(job(employment_type="Fulltime, Contract"), s) is None
    assert discovery.mismatch(job(), s) is None  # unknown type passes
    # LinkedIn lists many internships as Full-time; asking for I still accepts them.
    i = Search("software intern", "Toronto", job_type=["I"])
    assert discovery.mismatch(job(title="Software Intern", employment_type="Full-time"), i) is None
    assert discovery.mismatch(job(employment_type="Internship"), i) is None
    r = Search("software developer", "Toronto", remote=["2"])
    assert discovery.mismatch(job(workplace_type="On-site"), r) == "workplace On-site"
    assert discovery.mismatch(job(workplace_type="Remote"), r) is None
    assert discovery.mismatch(job(), r) is None


def test_config_sources_and_companies(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('[discovery]\nsources = ["boards", "jobspy:indeed"]\n'
                 '[discovery.jobspy]\ncountry = "canada"\n'
                 '[discovery.boards]\ntitle_keywords = ["software"]\n'
                 '[[discovery.companies]]\nname = "Acme"\nats = "greenhouse"\nslug = "acme"\n')
    c = load(p)
    assert isinstance(make_source("boards", c.discovery), BoardsSource)
    js = make_source("jobspy:indeed", c.discovery)
    assert js.name == "indeed" and js.country == "canada"
    p.write_text('[discovery]\nsources = ["indeed"]\n')
    with pytest.raises(ValueError, match="indeed"):
        load(p)
    p.write_text('[discovery]\nsources = ["boards"]\n')
    with pytest.raises(ValueError, match="companies"):
        load(p)
    p.write_text('[[discovery.companies]]\nname = "X"\nats = "taleo"\nslug = "x"\n')
    with pytest.raises(ValueError, match="ats"):
        load(p)


def test_board_links_are_recognised():
    from jobtracker.scrapers.boards import detect_board, normalise_company

    assert detect_board("https://job-boards.greenhouse.io/acme/jobs/4012345") == ("greenhouse", "acme")
    assert detect_board("boards.greenhouse.io/embed/job_board?for=acme") == ("greenhouse", "acme")
    assert detect_board("https://jobs.lever.co/beta/9f1c-uuid") == ("lever", "beta")
    assert detect_board("https://jobs.ashbyhq.com/gamma/abc-123/application") == ("ashby", "gamma")
    assert detect_board("https://td.wd3.myworkdayjobs.com/en-US/TD_Bank_Careers/job/Toronto/Dev_R1") == (
        "workday", "https://td.wd3.myworkdayjobs.com/TD_Bank_Careers")
    with pytest.raises(ValueError, match="greenhouse.io"):
        detect_board("https://careers.example.com/jobs/123")
    c = normalise_company({"url": "https://jobs.lever.co/beta/9f1c"})
    assert c == {"url": "https://jobs.lever.co/beta/9f1c", "ats": "lever", "slug": "beta", "name": "beta"}
    assert normalise_company({"name": "TD", "url": "https://td.wd3.myworkdayjobs.com/en-US/TD_Bank_Careers"})[
        "url"] == "https://td.wd3.myworkdayjobs.com/TD_Bank_Careers"


def test_same_posting_from_two_sites_is_saved_once(tmp_path):
    from jobtracker.scrapers.base import JobPosting

    def posting(source, ext, company, title, location="Toronto, ON", **kw):
        return JobPosting(source, ext, title, company, location=location, posted_at=RECENT, **kw)

    class ListSource:
        def __init__(self, name, jobs):
            self.name, self.jobs = name, jobs

        def search(self, keywords, location, *, max_age_days, limit, seen, **kw):
            yield from (j for j in self.jobs if not seen(j.external_id))

        def close(self):
            pass

    c = Config(base=tmp_path, database=tmp_path / "t.db", discovery={**DISCOVERY_DEFAULTS, "max_jobs_per_day": 10},
               searches=[Search("dev", "Toronto")], gmail=dict(GMAIL_DEFAULTS), web=dict(WEB_DEFAULTS))
    discovery.run(c, source=ListSource("boards", [
        posting("boards", "gh:1", "Sun Life", "Software Developer Intern (Summer 2027)"),
        posting("boards", "gh:2", "Sun Life", "Software Engineer I")]))
    li = ListSource("linkedin", [
        posting("linkedin", "401", "Sunlife", "Software Developer Intern - Summer", hiring_manager="Pat Lee"),
        posting("linkedin", "402", "Sun Life", "Software Engineer II"),              # different job
        posting("linkedin", "403", "Sun Life", "Software Engineer I", location="Waterloo, ON"),  # other city
    ])
    s = discovery.run(c, source=li)
    assert s["duplicates"] == 1 and s["inserted"] == 2
    with db.session(c.database) as conn:
        assert conn.execute("SELECT hiring_manager FROM jobs WHERE external_id='gh:1'").fetchone()[0] == "Pat Lee"
        assert db.job_known(conn, "linkedin", "401")
    again = discovery.run(c, source=li)
    assert again["seen"] == 0  # the copy isn't looked at again


def test_copies_dont_use_up_a_search(tmp_path):
    from jobtracker.scrapers.base import JobPosting

    class Src:
        name = "linkedin"

        def __init__(self, jobs):
            self.jobs = jobs

        def search(self, keywords, location, *, max_age_days, limit, seen, **kw):
            n = 0
            for j in self.jobs:
                if n >= limit:
                    return
                if not seen(j.external_id):
                    n += 1
                    yield j

        def close(self):
            pass

    c = Config(base=tmp_path, database=tmp_path / "t.db", discovery={**DISCOVERY_DEFAULTS, "max_jobs_per_day": 3},
               searches=[Search("dev", "Toronto")], gmail=dict(GMAIL_DEFAULTS), web=dict(WEB_DEFAULTS))
    with db.session(c.database) as conn:  # one job saved from a company board today; 2 left of the cap
        db.upsert_job(conn, JobPosting("boards", "gh:1", "Developer", "Acme", location="Toronto").to_row())
        conn.commit()
    jobs = [JobPosting("linkedin", "1", "Developer", "Acme", location="Toronto", posted_at=RECENT),
            JobPosting("linkedin", "2", "Analyst", "Acme", location="Toronto", posted_at=RECENT),
            JobPosting("linkedin", "3", "Tester", "Acme", location="Toronto", posted_at=RECENT)]
    s = discovery.run(c, source=Src(jobs))
    assert s["duplicates"] == 1 and s["inserted"] == 2


def test_prune_removes_jobs_the_searches_would_not_save(tmp_path):
    c = Config(base=tmp_path, database=tmp_path / "t.db", discovery=dict(DISCOVERY_DEFAULTS),
               searches=[Search("IT intern", "Toronto", job_type=["I", "F", "C"])],
               gmail=dict(GMAIL_DEFAULTS), web=dict(WEB_DEFAULTS))
    with db.session(c.database) as conn:
        def add(i, title, kw="IT intern", **extra):
            row = {**dict.fromkeys(("url", "location", "employment_type", "seniority", "hiring_manager",
                                    "hiring_manager_title", "hiring_manager_url", "posted_at", "description",
                                    "company_url", "workplace_type", "salary", "applicants", "apply_type",
                                    "industries", "job_function", "insights")),
                   "source": "indeed", "external_id": str(i), "title": title, "company": f"Co{i}",
                   "search_keywords": kw, "is_internship": 0, **extra}
            return db.upsert_job(conn, row)[0]
        add(1, "IT Support Analyst")
        add(2, "IT Intern")
        add(3, "Help Desk Technician", kw="old search")
        acted = add(4, "Network Engineer")
        conn.execute("UPDATE jobs SET apply_state='applied' WHERE id=?", (acted,))
        add(5, "Account Executive", kw="")  # company board
        assert discovery.prune(conn, c.searches, dry_run=True) == {"would_remove": 2}
        assert discovery.prune(conn, c.searches) == {"removed": 2}
        left = sorted(r[0] for r in conn.execute("SELECT title FROM jobs"))
    assert left == ["Account Executive", "IT Intern", "Network Engineer"]
