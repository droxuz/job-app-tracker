"""Command line: python -m jobtracker <command>

  discover        Find up to max_jobs_per_day new LinkedIn postings (last 7 days)
  gmail-sync      Read application emails from Gmail and update statuses
  import-emails   Same as gmail-sync, from a JSON file of messages
  daily           discover + gmail-sync (what the scheduler runs)
  web             Start the web app
  export          Write an Excel workbook (or CSV with --csv)
  linkedin-login  Sign in once in a visible browser and save the session (optional)
  prune-jobs      Delete saved postings that the current [[discovery.searches]] wouldn't save
  apply           Auto-apply hook (not implemented; prints what would happen)
  init-db         Create the database
"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from . import db
from .config import load


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="jobtracker", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", help="path to config.toml")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("discover")
    d.add_argument("--limit", type=int, help="override today's cap (still counts jobs already saved today)")
    d.add_argument("--headed", action="store_true", help="show the browser")

    g = sub.add_parser("gmail-sync")
    g.add_argument("--full", action="store_true", help="re-scan initial_lookback instead of the incremental window")

    i = sub.add_parser("import-emails")
    i.add_argument("file", help="JSON list of {id, from, subject, date, body|snippet}")

    dl = sub.add_parser("daily", help="morning run: gmail-sync, then discover, then write the apply queue")
    dl.add_argument("--evening", action="store_true", help="evening run: gmail-sync only")

    q = sub.add_parser("apply-queue", help="postings you haven't applied to yet")
    q.add_argument("--limit", type=int, default=50)
    q.add_argument("--max-age-days", type=int, default=14)
    q.add_argument("--json", action="store_true", help="print JSON (what the /apply command reads)")
    q.add_argument("--write", action="store_true", help="also write data/apply_queue.md and .json")

    mk = sub.add_parser("mark", help="record what happened to a queued posting")
    mk.add_argument("--job-id", type=int, required=True)
    mk.add_argument("--state", choices=["prepared", "handoff", "skipped", "applied"], required=True,
                    help="handoff = resume tailored, you fill in the form (LinkedIn Easy Apply)")
    mk.add_argument("--note")
    mk.add_argument("--resume", help="path of the tailored resume used")

    pc = sub.add_parser("pace", help="/apply asks this before each form on a board you're signed in to (Indeed)")
    pc.add_argument("--site", choices=["indeed"], default="indeed")
    pc.add_argument("--challenge", action="store_true", help="the site showed a human check: back off")
    pc.add_argument("--sleep", action="store_true", help="if it says wait, sleep (up to 90 s) and ask again")
    pr = sub.add_parser("prune-jobs", help="delete saved postings that the current searches wouldn't save")
    pr.add_argument("--dry-run", action="store_true", help="list them without deleting")
    w = sub.add_parser("web")
    w.add_argument("--host")
    w.add_argument("--port", type=int)

    e = sub.add_parser("export")
    e.add_argument("-o", "--output", default="job-tracker.xlsx")
    e.add_argument("--csv", choices=["applications", "jobs", "events"])

    sub.add_parser("linkedin-login")
    a = sub.add_parser("apply")
    a.add_argument("--job-id", type=int, required=True)
    a.add_argument("--submit", action="store_true")
    sub.add_parser("init-db")

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    cfg = load(args.config)

    if args.cmd == "init-db":
        db.connect(cfg.database).close()
        print(f"Database ready at {cfg.database}")
    elif args.cmd == "discover":
        from . import discovery

        if args.headed:
            cfg.discovery["headless"] = False
        print(json.dumps(discovery.run_all(cfg, limit=args.limit), indent=2))
    elif args.cmd == "gmail-sync":
        from .gmail.sync import sync_gmail

        print(json.dumps(sync_gmail(cfg, full=args.full), indent=2))
    elif args.cmd == "import-emails":
        from .gmail.sync import import_messages

        with open(args.file, encoding="utf-8") as f:
            msgs = json.load(f)
        with db.session(cfg.database) as conn:
            print(json.dumps(import_messages(conn, msgs), indent=2))
    elif args.cmd == "daily":
        from . import discovery
        from .gmail.sync import sync_gmail

        def write_queue():
            from .apply import queue

            with db.session(cfg.database) as conn:
                return _write_queue(cfg, queue.build(conn))

        # Gmail first, so applications sent since the last run are known before the queue is built.
        steps = [("gmail-sync", lambda: sync_gmail(cfg))]
        if not args.evening:
            steps += [("discover", lambda: discovery.run_all(cfg)), ("apply-queue", write_queue)]
        rc = 0
        gmail_ok = False
        for name, fn in steps:
            if name == "apply-queue" and not gmail_ok:
                # Without a fresh Gmail sync, yesterday's applications might not be known yet.
                logging.warning("apply-queue skipped: Gmail sync didn't finish, so the queue could include "
                                "postings you've already applied to. /apply syncs Gmail itself before it starts.")
                continue
            try:
                result = fn()
                print(name, json.dumps(result))
                if name == "gmail-sync":
                    gmail_ok = not (result or {}).get("stopped_early")
            except SystemExit as ex:  # missing config for one half shouldn't stop the other
                logging.error("%s skipped: %s", name, ex)
                rc = 1
            except Exception:  # noqa: BLE001
                logging.exception("%s failed", name)
                rc = 1
        return rc
    elif args.cmd == "prune-jobs":
        from . import discovery

        with db.session(cfg.database) as conn:
            print(json.dumps(discovery.prune(conn, cfg.searches, dry_run=args.dry_run)))
    elif args.cmd == "apply-queue":
        from .apply import queue

        with db.session(cfg.database) as conn:
            items = queue.build(conn, limit=args.limit, max_age_days=args.max_age_days)
        if args.write:
            _write_queue(cfg, items)
        print(queue.dumps(items) if args.json else queue.to_markdown(items))
    elif args.cmd == "mark":
        from .apply import queue

        with db.session(cfg.database) as conn:
            queue.mark(conn, args.job_id, args.state, note=args.note, resume=args.resume)
        print(f"job {args.job_id}: {args.state}")
    elif args.cmd == "pace":
        import time
        from datetime import datetime, timezone

        from .apply import pace

        with db.session(cfg.database) as conn:
            now = lambda: datetime.now(timezone.utc)  # noqa: E731
            if args.challenge:
                verdict, secs = pace.challenge(conn, args.site, now=now(), tz=cfg.timezone)
            else:
                verdict, secs = pace.check(conn, args.site, now=now(), tz=cfg.timezone)
                if verdict == "wait" and args.sleep:
                    time.sleep(min(secs, pace.MAX_SLEEP_SECONDS))
                    verdict, secs = pace.check(conn, args.site, now=now(), tz=cfg.timezone)
        print(f"wait {secs}" if verdict == "wait" else verdict)
    elif args.cmd == "web":
        from .web.app import create_app

        app = create_app(cfg)
        app.run(host=args.host or cfg.web["host"], port=args.port or cfg.web["port"])
    elif args.cmd == "export":
        from . import export

        with db.session(cfg.database) as conn:
            if args.csv:
                out = args.output if args.output.endswith(".csv") else f"{args.csv}.csv"
                with open(out, "w", newline="", encoding="utf-8") as f:
                    f.write(export.to_csv(conn, args.csv))
            else:
                out = args.output
                export.to_xlsx(conn, out)
        print(f"Wrote {out}")
    elif args.cmd == "linkedin-login":
        from .scrapers.linkedin import interactive_login

        path = cfg.discovery.get("storage_state") or "secrets/linkedin_state.json"
        interactive_login(str(cfg.path(path)), cfg.discovery.get("browser_executable") or None)
        print('Set discovery.storage_state = "%s" in config.toml to use it.' % path)
    elif args.cmd == "apply":
        from .apply import apply_to_job

        with db.session(cfg.database) as conn:
            r = apply_to_job(conn, args.job_id, profile={}, submit=args.submit)
        print(r)
    return 0


def _write_queue(cfg, items) -> dict:
    from .apply import queue

    out = cfg.database.parent
    out.mkdir(parents=True, exist_ok=True)
    (out / "apply_queue.md").write_text(queue.to_markdown(items), encoding="utf-8")
    (out / "apply_queue.json").write_text(queue.dumps(items), encoding="utf-8")
    return {"queued": len(items), "file": str(out / "apply_queue.md")}


if __name__ == "__main__":
    sys.exit(main())
