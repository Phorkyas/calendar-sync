"""Tests for URL normalization in configuration."""

from __future__ import annotations

from calendar_sync.config import load_config


def _set_env(monkeypatch, url: str) -> None:
    monkeypatch.setenv("SYNOLOGY_URL", url)
    monkeypatch.setenv("SYNOLOGY_USERNAME", "user")
    monkeypatch.setenv("SYNOLOGY_PASSWORD", "pass")
    monkeypatch.setenv("SYNOLOGY_CALENDAR", "cal")


def test_synology_url_keeps_trailing_slash(monkeypatch):
    # Synology's nginx answers PROPFIND on /caldav with 405 Not Allowed.
    _set_env(monkeypatch, "http://nas:5000/caldav/")
    assert load_config("/nonexistent/.env").synology_url == "http://nas:5000/caldav/"


def test_synology_url_gains_trailing_slash(monkeypatch):
    _set_env(monkeypatch, "http://nas:5000/caldav")
    assert load_config("/nonexistent/.env").synology_url == "http://nas:5000/caldav/"
