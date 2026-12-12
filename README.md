# Job Tracker

A personal job search pipeline:

1. **Discover**: each morning a Playwright scraper pulls 5 to 10 new LinkedIn postings from the last 7 days for your saved searches. For each one it records the title, company, location, posted time, internship vs full-time, work mode (remote/hybrid/on-site), pay when stated, applicant count, whether it's Easy Apply, industry, and the hiring manager when LinkedIn shows one.
2. **Track**: a Gmail sync reads application emails (confirmations, assessments, interviews, offers, rejections) and moves each application's status forward on its own.
3. **See**: a small web app to browse, edit and export applications (Excel/CSV), and a Grafana dashboard for the numbers.
4. **Apply (later)**: `jobtracker/apply/` holds the hook for auto-apply. Nothing gets submitted today.

Everything is stored in one SQLite file, `data/jobtracker.db`.

```
LinkedIn ──Playwright──► jobs ─┐
                               ├─► SQLite ──► web app (Flask, :8000)
Gmail ──classifier──► status ──┘          └─► Grafana (:3000)
```

## Why SQLite

This is a single-user tracker. SQLite gives you the whole database as one file you can back up or copy, with no server to run. The web app reads it, and Grafana reads it through the `frser-sqlite-datasource` plugin. Every query is plain SQL, so moving to Postgres later is mostly a matter of changing the connection.

## Setup (Windows, PowerShell)

```powershell
git clone <this repo> job-tracker; cd job-tracker
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
copy config.example.toml config.toml      # then edit the searches
python -m jobtracker init-db
```

macOS/Linux are the same, with `python3 -m venv .venv` and `source .venv/bin/activate`.

### 1. Job discovery (LinkedIn, Indeed, company boards)

Edit `[[discovery.searches]]` in `config.toml` (keywords, location, and optional LinkedIn filters). Then run:

```powershell
python -m jobtracker discover            # add --headed to watch the browser
```

What it does:
* It opens LinkedIn's public job search with `f_TPR=r604800` (posted in the past 7 days), sorted newest first, and drops anything older than `max_age_days` as a second check.
* It saves at most `max_jobs_per_day` new jobs per local day (Toronto time by default), split across your searches. Running it again the same day only fills the remaining quota.
* It opens each new posting to read the **employment type** and seniority. A posting counts as an internship when either of those says so, or when the title has intern/co-op/student in it (LinkedIn often labels co-ops as "Full-time").
* It also reads what LinkedIn shows signed-out visitors: applicant count ("Over 200 applicants"), Easy Apply vs apply on the company site, industry and job function, and badges like "Actively Hiring". Pay comes from LinkedIn's pay box when present, otherwise from a dollar range next to a pay word in the description. Work mode is a best guess from the location, title and description, because LinkedIn only shows it to signed-in users.
* It records **"Meet the hiring team"** when shown. LinkedIn often hides it from signed-out visitors, so expect this field to be blank for many postings.

> **LinkedIn risk.** LinkedIn's User Agreement forbids scraping, and LinkedIn blocks bots. The scraper keeps volume low on purpose: at most `max_page_loads_per_day` page loads (40 by default, shared by every run that day), 4 to 9 second random pauses before every page, and no proxies or stealth tricks. LinkedIn shows guests a sign-in page at random, so when that happens the scraper waits and loads the same page again (`signin_retry_minutes`: after 1, 2, 3, 4, then 5 minutes). If the sign-in page is still there after that, or it hits a security check, captcha, or HTTP 429/999, it **stops** and leaves LinkedIn alone for `cooldown_hours` (2h, doubling each time it's blocked again, up to 24h), and logs this in the *Scraper runs* table. It does not try to get around the block. `python -m jobtracker linkedin-login` lets you save a signed-in session, which shows hiring managers more often, but then the risk lands on your own account. Signed-out is the default.

#### More sources: Indeed (JobSpy) and company career boards

`[discovery] sources` picks where to look, for example `["boards", "jobspy:indeed", "linkedin"]`. The sources split the daily cap evenly (40 over two sources is 20 each). One that brings fewer than its share leaves the rest to the others, and a blocked source pauses on its own (same `cooldown_hours`) while the others carry on.

Sites treat search filters as hints: Indeed takes one job type at most and matches keywords loosely, so "IT intern" also brings back IT Support Analyst roles. Each result is checked against its search before it's saved. Keywords that mention intern or co-op keep only internships, and `job_type` and `remote` drop postings the site labels otherwise. Skipped postings show in the log as `- title | company (reason)`. After changing your searches, `python -m jobtracker prune-jobs --dry-run` lists saved postings they wouldn't save now; drop `--dry-run` to delete them. Postings you've acted on (any apply state, or linked to an application) and company-board postings are kept.

* **`boards`: company career boards.** Greenhouse, Lever and Ashby publish every company's open jobs as a public JSON feed meant for other sites to show, so there is no scraping and nothing to get blocked by. Workday career sites (the big banks and insurers) load their listings from a JSON endpoint on the company's own careers site. List the companies you care about under `[[discovery.companies]]`: no sign-in, just open any job on the company's careers page and paste its link as `url` if it's on greenhouse.io, lever.co, ashbyhq.com or myworkdayjobs.com. The tracker works out the board type from the link. Each company is fetched once per run, and jobs are kept when the title matches `[discovery.boards] title_keywords`, the location matches `locations`, and the job was posted within `max_age_days`.
* **`jobspy:<site>`: [JobSpy](https://github.com/speedyapply/JobSpy).** Install it into the project's virtual environment first (`uv pip install python-jobspy` if the venv was made with uv, which leaves pip out; otherwise `source .venv/bin/activate` then `pip install python-jobspy`. Installing outside the venv gives "externally-managed-environment"). `jobspy:indeed` searches Indeed Canada with your `[[discovery.searches]]`. JobSpy also offers `linkedin`, `glassdoor`, `google` and `zip_recruiter`. `jobspy:linkedin` hits the same public LinkedIn pages as the built-in scraper, so it gets the same rate limits, but its results are matched to the same jobs so nothing is saved twice. JobSpy doesn't return hiring managers. Like LinkedIn, Indeed's terms forbid scraping, and JobSpy makes its requests look like a regular browser. JobSpy supports proxies, but this tracker doesn't use them.

**The same job on several sites** is saved once. Before saving, the tracker looks for a job from another source in the last 30 days with the same company (so "Sunlife" matches "Sun Life"), the same title words (ignoring things like "Summer 2027", but "Software Engineer I" and "II" stay different) and the same city. If it finds one, it fills in anything the saved job is missing, such as a hiring manager from LinkedIn, and remembers the copy so it isn't checked again. Copies don't count toward the daily cap; they show up as `duplicates` in the run summary.

Other sources plug in through `jobtracker/scrapers/base.py` (`JobSource`). Write a class with `search()` and register it in `scrapers/__init__.py`.

### 2. Gmail status sync

You do this once. It gives the app **read-only** access to your Gmail:

1. Go to <https://console.cloud.google.com/> and create a project. Under **APIs & Services** enable the **Gmail API**.
2. Open **OAuth consent screen** (now called **Google Auth Platform**). Choose External and add your Gmail address under **Audience → Test users**. You can skip adding scopes: while the app is in Testing, the sync asks for read-only access itself when you sign in. If you'd rather add it, go to **Data access → Add or remove scopes** and paste the full URL `https://www.googleapis.com/auth/gmail.readonly` into **Manually add scopes**. A shortened `.../auth/gmail.readonly` is rejected as invalid, and the scope only shows up after the Gmail API is enabled (step 1).
3. Open **Credentials**, then **Create credentials**, then **OAuth client ID**, then **Desktop app**. Download the JSON to `secrets/gmail_credentials.json`.
4. Run `python -m jobtracker gmail-sync`. A browser opens for you to approve access. The token is saved to `secrets/gmail_token.json`, which git ignores.

The first sync looks back 180 days (`initial_lookback`). It counts as the first sync until one finishes, and `gmail-sync --full` repeats it. Later syncs read everything since the last finished sync plus 2 days of overlap (`incremental_lookback`), so a daily run reads about 3 days of mail and a run after a week off still covers the whole week. If Gmail's per-minute quota runs out, the sync waits 1, 2, 3, 4 and then 5 minutes (`cooldown_minutes`) and then stops; the next run carries on where it left off. Each email is processed once, keyed by its Gmail message id.

How statuses move:
* `saved → applied → assessment → interview → offer / rejected / withdrawn / ghosted`
* An email only moves an application **forward**. If a late "thanks for applying" arrives after an interview invite, it won't set the status back to applied. Edits you make in the web app always win.
* Emails are matched to applications by company and role. One company can have several applications (for example Sun Life API Developer and Sun Life DevOps), and each one is tracked separately.
* Which emails get read doesn't depend on who sent them: the Gmail search (`GMAIL_QUERY` in `jobtracker/config.py`) matches on what an email says ("thank you for your application", "interview", "your candidacy" ...), so an employer mailing from its own domain, like `noreply@deloitte.ca`, is read like Workday or Greenhouse mail. LinkedIn and Indeed job alerts are left out of the search. After upgrading from the old sender-list search, run `python -m jobtracker gmail-sync --full` once to pick up older mail it missed.
* The rules live in `jobtracker/gmail/classify.py` as plain regexes, tuned on real Workday, iCIMS, Greenhouse, Ashby, Dayforce, SuccessFactors, Oracle, ADP and Indeed mail. LinkedIn "jobs picked for you" and "X is hiring" alerts are ignored. If an email gets classified wrong, add it to `tests/test_classify.py` and adjust the rule.

You can also feed emails from another source with `python -m jobtracker import-emails messages.json`, where the file holds a list of `{id, from, subject, date, body}`.

### 3. Run it twice a day

* **Morning** (`python -m jobtracker daily`): Gmail sync first, so anything you applied to yesterday is known; then discovery; then the apply queue is written to `data/apply_queue.md`.
* **Evening** (`python -m jobtracker daily --evening`): Gmail sync only, to pick up the day's replies.

```powershell
.\scripts\register_task.ps1 -Morning "06:00" -Evening "18:00"                    # Windows, code checked out in Windows
.\scripts\register_task.ps1 -Wsl "/home/you/job-app-tracker"                      # Windows, code checked out in WSL
```
On macOS/Linux use the two cron lines at the top of `scripts/run_daily.sh`. Both runs log to `data/daily.log`. On WSL, cron only runs while WSL is up, so the Task Scheduler route with `-Wsl` is more reliable.

### 4. Web app

```powershell
python -m jobtracker web          # http://127.0.0.1:8000
```
* **Applications**: totals, response rate, status filters, search, and a status dropdown on every row. You can add applications by hand.
* **Application page**: details, notes, hiring manager, the job description, and a timeline of every status change with the email that caused it.
* **Discovered jobs**: today's LinkedIn finds, with internship and full-time filters. *Save* or *Applied* turns a job into an application.
* **Export Excel**: one workbook with Applications, Jobs and Status history sheets. CSV links are on each page, and `python -m jobtracker export` does the same from the command line.
* JSON is at `/api/applications` and `/api/jobs`.

### 5. Grafana

Needs Docker Desktop.

```powershell
docker compose up -d              # http://localhost:3000  (anonymous viewing on; admin/admin to edit)
```
The datasource and the **Job Tracker** dashboard load automatically. Panels: tracked/applied/response rate/interviews/offers, applications per week, current status, a funnel, jobs discovered per day (intern vs full-time), internship share, locations, a filterable applications table, recent status changes, newest jobs, and scraper runs. To change panels, edit `grafana/build_dashboard.py` and run it again.

### 6. Applying with Claude (you press submit)

1. Put your resume in `resumes/` as `base.tex` (LaTeX, best) or `base.md`, plus `base.pdf`, and copy `resumes/profile.example.md` to `resumes/profile.md` and fill it in. The folder is git-ignored. Extra versions go next to it as `base-<version>`, e.g. `base-data.tex`; `/apply 10 data` uses that one, plain `/apply 10` lets Claude pick per posting. See `resumes/README.md`.
2. After the morning run, open the repo in Claude Code (CLI or the desktop app's Code tab) with a browser connected, and run:
   ```
   /apply 10
   ```
   The command lives in `.claude/commands/apply.md`. For each posting in the apply queue, Claude opens the posting, writes a tailored resume to `resumes/tailored/` by rewording and reordering what's in your base resume (never adding to it), fills in the form from `profile.md`, and **stops on the final review page**. LinkedIn Easy Apply postings are the exception: LinkedIn's terms forbid automating your account, so Claude only tailors the resume, leaves the posting open and marks it `handoff` for you to fill in (a LinkedIn posting that links to the company's site is filled in there as usual). Indeed's own "Apply now" forms are filled in only if you're signed in to Indeed, and at most one every 2 to 3 minutes (`python -m jobtracker pace`). If Indeed shows a human check, Claude backs off 10 minutes and doubles the gap; after a second check that day it hands the remaining Indeed Apply postings to you until tomorrow. It never submits, signs in, creates accounts or solves captchas, and it leaves any question your profile doesn't answer blank. Then it gives you a table of tabs to review and anything that needs you.
3. Submit the ones you're happy with. The confirmation email marks the application as applied at the next Gmail sync, or run `python -m jobtracker mark --job-id N --state applied` right away.

The queue is every discovered posting from the last 14 days that isn't marked `prepared`, `handoff`, `skipped` or `applied`, and has no application for the same company and role at "applied" or later (Gmail sync is what records those). A different role at a company you've already applied to stays in the queue, marked "applied here before". `python -m jobtracker apply-queue` prints it any time.

**Volume.** For 50 to 100 postings a day, raise `max_jobs_per_day` and keep LinkedIn's share small with `source_caps`, so most of the volume comes from Indeed and your company boards:
```toml
max_jobs_per_day = 60
source_caps = { linkedin = 10, "jobspy:linkedin" = 10 }
```
LinkedIn jobs count together whichever of the two found them.

`jobtracker/apply/__init__.py` still has the `Applier` hook for scripted appliers. None is registered.

## Configuration

All settings live in `config.toml` (copy `config.example.toml`). Each section's defaults are defined once, in `jobtracker/config.py` (`DISCOVERY_DEFAULTS`, `GMAIL_DEFAULTS`, `WEB_DEFAULTS`). Anything you leave out of `config.toml` falls back to those defaults, and a misspelled key fails at startup with an error instead of being silently ignored. Environment variables only pick files: `JOBTRACKER_CONFIG` chooses which config file to load and `JOBTRACKER_DB` overrides the database path. Tuning values belong in the TOML.

## Tests

```bash
pytest -q
```
Covers the LinkedIn extractors (run in a real Chromium against saved HTML), the daily cap, the email classifier, status progression, export, and the web routes.

## Layout

```
jobtracker/
  db.py               schema, matching, status rules
  discovery.py        daily cap + 7-day window
  scrapers/           JobSource protocol, LinkedIn (Playwright), JobSpy, company boards
  gmail/              classifier + Gmail API sync
  web/                Flask app, templates, CSS
  apply/              auto-apply hook
  export.py           Excel / CSV
grafana/              provisioning + dashboard (generated by build_dashboard.py)
scripts/              daily runner + Windows Task Scheduler setup
```
