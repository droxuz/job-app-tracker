"""Pacing for application forms hosted on a job board you're signed in to (Indeed Apply).

`check` answers go (slot reserved), wait N seconds, or handoff (two human checks today).
`challenge` records a human check: back off 10 minutes and double the gap; counts reset daily (local time).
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


def _today(now: datetime, tz: str) -> str:
    return now.astimezone(ZoneInfo(tz)).date().isoformat()


def _strikes(conn, site: str, today: str) -> int:
    if db.get_state(conn, _key(site, "day")) != today:
        return 0
    return int(db.get_state(conn, _key(site, "strikes"), "0"))


def check(conn, site: str, *, now: datetime, tz: str = "America/Toronto", rng=random) -> tuple[str, int]:
    strikes = _strikes(conn, site, _today(now, tz))
    if strikes >= CHALLENGES_PER_DAY:
        return "handoff", 0
    next_at = db.get_state(conn, _key(site, "next_at"))
    if next_at and (next_dt := datetime.fromisoformat(next_at)) > now:
        return "wait", max(1, int((next_dt - now).total_seconds()))
    gap = rng.uniform(*GAP_MINUTES) * (2 ** strikes)
    db.set_state(conn, _key(site, "next_at"), (now + timedelta(minutes=gap)).isoformat())
    conn.commit()
    return "go", 0


def challenge(conn, site: str, *, now: datetime, tz: str = "America/Toronto") -> tuple[str, int]:
    today = _today(now, tz)
    strikes = _strikes(conn, site, today) + 1
    backoff = CHALLENGE_BACKOFF_MINUTES * strikes
    db.set_state(conn, _key(site, "day"), today)
    db.set_state(conn, _key(site, "strikes"), str(strikes))
    db.set_state(conn, _key(site, "next_at"), (now + timedelta(minutes=backoff)).isoformat())
    conn.commit()
    if strikes >= CHALLENGES_PER_DAY:
        return "handoff", 0
    return "wait", backoff * 60
