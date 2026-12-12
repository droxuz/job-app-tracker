import os
from pathlib import Path

from .base import JobPosting, JobSource, PageBudgetExhausted, SignInWall, SourceBlocked, is_internship

__all__ = ["JobPosting", "JobSource", "PageBudgetExhausted", "SignInWall", "SourceBlocked", "is_internship",
           "make_source"]


def make_source(name: str, discovery_cfg: dict, base_path=None):
    if name == "linkedin":
        from .linkedin import LinkedInSource

        state = discovery_cfg["storage_state"] or None
        if state and base_path is not None:
            p = Path(state)
            state = str(p if p.is_absolute() else Path(base_path) / p)
        return LinkedInSource(
            headless=discovery_cfg["headless"],
            delay_seconds=discovery_cfg["delay_seconds"],
            page_timeout_seconds=discovery_cfg["page_timeout_seconds"],
            storage_state=state,
            browser_executable=discovery_cfg["browser_executable"] or os.environ.get("PLAYWRIGHT_CHROMIUM") or None,
            signin_retry_minutes=discovery_cfg["signin_retry_minutes"],
        )
    if name.startswith("jobspy:"):
        from ..config import JOBSPY_DEFAULTS
        from .jobspy_source import JobSpySource

        js = {**JOBSPY_DEFAULTS, **discovery_cfg.get("jobspy", {})}
        return JobSpySource(name.split(":", 1)[1], country=js["country"], distance_miles=js["distance_miles"],
                            fetch_description=js["fetch_description"],
                            max_results_per_search=js["max_results_per_search"])
    if name == "boards":
        from ..config import BOARDS_DEFAULTS
        from .boards import BoardsSource

        b = {**BOARDS_DEFAULTS, **discovery_cfg.get("boards", {})}
        return BoardsSource(discovery_cfg.get("companies", []), title_keywords=b["title_keywords"],
                            locations=b["locations"], delay_seconds=discovery_cfg["delay_seconds"],
                            timeout_seconds=discovery_cfg["page_timeout_seconds"])
    raise ValueError(f"unknown source {name!r}")
