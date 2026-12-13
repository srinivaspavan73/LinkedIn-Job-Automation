"""Centralized configuration loaded from environment variables (.env)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _resolve_path(raw_path: str) -> Path:
    """Resolve a relative path against PROJECT_ROOT or return an absolute Path."""
    p = Path(raw_path)
    return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()


def _get_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "y", "on"}


def _get_int(name: str, default: int) -> int:
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    return int(val.strip())


def _get_float(name: str, default: float) -> float:
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    return float(val.strip())


@dataclass(frozen=True)
class Settings:
    """Typed application settings loaded from .env."""

    # Paths & browser
    browser_profile_dir: Path
    browser_channel: str | None
    db_path: Path
    excel_path: Path
    target_config_path: Path

    # Stage 1: Harvester
    max_harvest_per_run: int
    harvest_scroll_delay_min: float
    harvest_scroll_delay_max: float
    harvest_max_stall_scrolls: int

    # Stage 2: Enrichment
    max_profiles_per_day: int
    enrich_delay_min: float
    enrich_delay_max: float
    enrich_break_every_min: int
    enrich_break_every_max: int
    enrich_break_seconds_min: float
    enrich_break_seconds_max: float

    # Stage 3: Outreach
    dry_run: bool
    send_only_approved: bool
    min_match_score: int
    max_emails_per_run: int
    email_delay_min: float
    email_delay_max: float
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    smtp_from_name: str


def load_settings(env_file: Path | None = None) -> Settings:
    """Load settings from .env (if present) and environment variables."""
    dotenv_path = env_file or (PROJECT_ROOT / ".env")
    if dotenv_path.exists():
        load_dotenv(dotenv_path=dotenv_path, override=False)

    channel = (os.getenv("BROWSER_CHANNEL") or "").strip() or None

    return Settings(
        browser_profile_dir=_resolve_path(os.getenv("BROWSER_PROFILE_DIR", "./browser_profile")),
        browser_channel=channel,
        db_path=_resolve_path(os.getenv("DB_PATH", "./output/pipeline_state.db")),
        excel_path=_resolve_path(os.getenv("EXCEL_PATH", "./output/linkedin_connections_enriched.xlsx")),
        target_config_path=_resolve_path(os.getenv("TARGET_CONFIG_PATH", "./input/target_config.json")),
        max_harvest_per_run=_get_int("MAX_HARVEST_PER_RUN", 250),
        harvest_scroll_delay_min=_get_float("HARVEST_SCROLL_DELAY_MIN", 2.5),
        harvest_scroll_delay_max=_get_float("HARVEST_SCROLL_DELAY_MAX", 5.5),
        harvest_max_stall_scrolls=_get_int("HARVEST_MAX_STALL_SCROLLS", 5),
        max_profiles_per_day=_get_int("MAX_PROFILES_PER_DAY", 60),
        enrich_delay_min=_get_float("ENRICH_DELAY_MIN", 25.0),
        enrich_delay_max=_get_float("ENRICH_DELAY_MAX", 65.0),
        enrich_break_every_min=_get_int("ENRICH_BREAK_EVERY_MIN", 15),
        enrich_break_every_max=_get_int("ENRICH_BREAK_EVERY_MAX", 20),
        enrich_break_seconds_min=_get_float("ENRICH_BREAK_SECONDS_MIN", 120.0),
        enrich_break_seconds_max=_get_float("ENRICH_BREAK_SECONDS_MAX", 240.0),
        dry_run=_get_bool("DRY_RUN", True),
        send_only_approved=_get_bool("SEND_ONLY_APPROVED", False),
        min_match_score=_get_int("MIN_MATCH_SCORE", 0),
        max_emails_per_run=_get_int("MAX_EMAILS_PER_RUN", 25),
        email_delay_min=_get_float("EMAIL_DELAY_MIN", 45.0),
        email_delay_max=_get_float("EMAIL_DELAY_MAX", 90.0),
        smtp_host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip(),
        smtp_port=_get_int("SMTP_PORT", 587),
        smtp_user=os.getenv("SMTP_USER", "").strip(),
        smtp_password=os.getenv("SMTP_PASSWORD", "").strip(),
        smtp_from_name=os.getenv("SMTP_FROM_NAME", "").strip(),
    )
