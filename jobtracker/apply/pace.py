"""Pacing for application forms hosted on a job board you're signed in to (Indeed Apply).

/apply asks before each such form:
  go         start the form now (the next one is allowed 2-3 minutes later, random)
  wait N     not yet; do a posting from another site, or `pace --sleep` and ask again
  handoff    the board showed a check twice today, so hand the rest to Andrew today

When the board shows a "verify you're human" check, a Cloudflare page or an unusual
activity warning, /apply reports it with `pace --challenge`. The first one today backs off
10 minutes and doubles the gap; the second one today stops form filling on that board
until tomorrow. Counts reset each day (local time).
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .. import db

SITES = {"indeed": ("indeed.com",)}
GAP_MINUTES = (2.0, 3.0)
CHALLENGE_BACKOFF_MINUTES = 10
CHALLENGES_PER_DAY = 2
MAX_SLEEP_SECONDS = 90   # one call stays under Claude Code's 2-minute command timeout


def site_for(url: str | None) -> str | None:
    return next((s for s, hosts in SITES.items() if any(h in (url or "") for h in hosts)), None)


def _key(site: str, name: str) -> str:
    return f"pace:{site}:{name}"


def _strikes(conn, site: str, today: str) -> int:
    if db.get_state(conn, _key(site, "day")) != today:
        return 0
    return int(db.get_state(conn, _key(site, "strikes"), "0"))


def check(conn, site: str, *, now: datetime, tz: str = "America/Toronto", rng=random) -> tuple[str, int]:
    """("go", 0) and reserve the slot, ("wait", seconds), or ("handoff", 0)."""
    today = now.astimezone(ZoneInfo(tz)).date().isoformat()
    strikes = _strikes(conn, site, today)
    if strikes >= CHALLENGES_PER_DAY:
        return "handoff", 0
    next_at = db.get_state(conn, _key(site, "next_at"))
    if next_at and datetime.fromisoformat(next_at) > now:
        return "wait", max(1, int((datetime.fromisoformat(next_at) - now).total_seconds()))
    gap = rng.uniform(*GAP_MINUTES) * (2 ** strikes)
    db.set_state(conn, _key(site, "next_at"), (now + timedelta(minutes=gap)).isoformat())
    conn.commit()
    return "go", 0


def challenge(conn, site: str, *, now: datetime, tz: str = "America/Toronto") -> tuple[str, int]:
    today = now.astimezone(ZoneInfo(tz)).date().isoformat()
    strikes = _strikes(conn, site, today) + 1
    db.set_state(conn, _key(site, "day"), today)
    db.set_state(conn, _key(site, "strikes"), str(strikes))
    db.set_state(conn, _key(site, "next_at"),
                 (now + timedelta(minutes=CHALLENGE_BACKOFF_MINUTES * strikes)).isoformat())
    conn.commit()
    if strikes >= CHALLENGES_PER_DAY:
        return "handoff", 0
    return "wait", CHALLENGE_BACKOFF_MINUTES * strikes * 60
