"""Google OAuth 2.0 helpers: token loading, refresh, and initial consent flow."""

from __future__ import annotations

import logging
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from .config import Config

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]

log = logging.getLogger(__name__)


class GoogleAuthError(RuntimeError):
    """Raised when Google credentials are missing or invalid."""


def load_credentials(config: Config) -> Credentials:
    """Load stored credentials, refreshing the access token if needed."""
    token_file = config.google_token_file
    if not token_file.exists():
        raise GoogleAuthError(
            f"No Google token file at {token_file}. Run `python sync.py auth` first."
        )
    try:
        credentials = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    except ValueError as exc:
        raise GoogleAuthError(f"Could not read {token_file}: {exc}") from exc

    if credentials.valid:
        return credentials
    if credentials.expired and credentials.refresh_token:
        log.debug("Refreshing Google access token")
        credentials.refresh(Request())
        token_file.write_text(credentials.to_json())
        return credentials
    raise GoogleAuthError(
        "Stored Google credentials are invalid and cannot be refreshed. "
        "Re-run `python sync.py auth`."
    )


def run_oauth_flow(config: Config) -> Path:
    """Run the interactive OAuth consent flow and save the resulting token."""
    secrets_file = config.google_client_secrets_file
    if not secrets_file.exists():
        raise GoogleAuthError(
            f"Google client secrets file not found: {secrets_file}. Create an OAuth "
            "client (type: Desktop app) in the Google Cloud Console, download it as "
            "client_secret.json, and place it here (or point "
            "GOOGLE_CLIENT_SECRETS_FILE at it)."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(secrets_file), SCOPES)
    credentials = flow.run_local_server(port=0)
    config.google_token_file.parent.mkdir(parents=True, exist_ok=True)
    config.google_token_file.write_text(credentials.to_json())
    return config.google_token_file
