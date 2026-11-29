"""Environment-driven configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class Config:
    google_client_secrets_file: Path
    google_token_file: Path
    google_calendar_id: str
    synology_url: str
    synology_username: str
    synology_password: str
    synology_calendar: str
    synology_verify_ssl: bool
    db_path: Path


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(
            f"Missing required environment variable {name}. "
            "Copy .env.example to .env and fill it in."
        )
    return value


def load_config(env_file: str | Path | None = None) -> Config:
    """Load configuration from the environment (optionally seeding it from .env)."""
    load_dotenv(env_file or ".env", override=False)

    verify_ssl = os.environ.get("SYNOLOGY_VERIFY_SSL", "true").strip().lower()
    return Config(
        google_client_secrets_file=Path(
            os.environ.get("GOOGLE_CLIENT_SECRETS_FILE", "client_secret.json")
        ),
        google_token_file=Path(os.environ.get("GOOGLE_TOKEN_FILE", "token.json")),
        google_calendar_id=os.environ.get("GOOGLE_CALENDAR_ID", "primary").strip(),
        # Synology's nginx only proxies the trailing-slash form (/caldav/);
        # a PROPFIND against /caldav is answered with "405 Not Allowed".
        synology_url=_required("SYNOLOGY_URL").rstrip("/") + "/",
        synology_username=_required("SYNOLOGY_USERNAME"),
        synology_password=_required("SYNOLOGY_PASSWORD"),
        synology_calendar=_required("SYNOLOGY_CALENDAR"),
        synology_verify_ssl=verify_ssl not in {"0", "false", "no", "off"},
        db_path=Path(os.environ.get("CALENDAR_SYNC_DB", "calendar-sync.sqlite3")),
    )
