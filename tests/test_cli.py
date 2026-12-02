from pathlib import Path

from calendar_sync import cli
from calendar_sync.config import Config
from calendar_sync.synology_client import SynologyError


def make_config(tmp_path: Path) -> Config:
    return Config(
        google_client_secrets_file=Path("client_secret.json"),
        google_token_file=Path("token.json"),
        google_calendar_id="primary",
        synology_url="https://nas.example/caldav/",
        synology_username="user",
        synology_password="secret",
        synology_calendar="My Calendar",
        synology_verify_ssl=True,
        db_path=tmp_path / "state.sqlite3",
    )


def test_synology_error_is_reported_without_a_traceback(tmp_path, monkeypatch, capsys):
    config = make_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda env_file=None: config)
    monkeypatch.setattr(
        cli.GoogleCalendarClient, "from_config", classmethod(lambda cls, config: object())
    )

    def failing_from_config(cls, config, cached_href=None):
        raise SynologyError("could not reach the NAS")

    monkeypatch.setattr(
        cli.SynologyCalendarClient, "from_config", classmethod(failing_from_config)
    )

    assert cli.main(["sync"]) == 1
    assert "Error: could not reach the NAS" in capsys.readouterr().err
