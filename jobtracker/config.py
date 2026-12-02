from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Search:
    keywords: str
    location: str = ""
    experience: list[str] = field(default_factory=list)
    job_type: list[str] = field(default_factory=list)
    remote: list[str] = field(default_factory=list)


@dataclass
class Config:
    base: Path
    database: Path
    discovery: dict
    searches: list[Search]
    gmail: dict
    web: dict
    timezone: str = "America/Toronto"

    def path(self, p: str) -> Path:
        q = Path(p)
        return q if q.is_absolute() else self.base / q


def load(path: str | os.PathLike | None = None) -> Config:
    path = Path(path or os.environ.get("JOBTRACKER_CONFIG") or ROOT / "config.toml")
    if not path.exists():
        path = ROOT / "config.example.toml"
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    base = path.resolve().parent
    disc = raw.get("discovery", {})
    searches = [Search(**s) for s in disc.pop("searches", [])]
    db = Path(os.environ.get("JOBTRACKER_DB") or raw.get("database", "data/jobtracker.db"))
    return Config(
        base=base,
        database=db if db.is_absolute() else base / db,
        discovery=disc,
        searches=searches,
        gmail=raw.get("gmail", {}),
        web=raw.get("web", {}),
        timezone=raw.get("timezone", "America/Toronto"),
    )
