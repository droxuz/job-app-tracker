import os

from .base import JobPosting, JobSource, PageBudgetExhausted, SignInWall, SourceBlocked, is_internship

__all__ = ["JobPosting", "JobSource", "PageBudgetExhausted", "SignInWall", "SourceBlocked", "is_internship",
           "make_source"]


def make_source(name: str, discovery_cfg: dict, base_path=None):
    if name == "linkedin":
        from .linkedin import LinkedInSource

        state = discovery_cfg["storage_state"] or None
        if state and base_path is not None:
            from pathlib import Path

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
    raise ValueError(f"unknown source {name!r}")
