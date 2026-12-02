"""Command-line interface: ``sync``, ``auth`` and ``status`` subcommands."""

from __future__ import annotations

import argparse
import logging
import sys

from .config import Config, ConfigError, load_config
from .engine import SyncEngine, SyncError, SyncStats
from .google_auth import GoogleAuthError, run_oauth_flow
from .google_client import GoogleCalendarClient
from .store import Store
from .synology_client import SynologyCalendarClient, SynologyError

log = logging.getLogger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="calendar-sync",
        description="Two-way sync between Google Calendar and Synology Calendar (CalDAV).",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="enable debug logging")
    parser.add_argument(
        "--env-file", default=None, help="path to the .env file (default: ./.env)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sync_parser = sub.add_parser("sync", help="run one synchronization pass")
    sync_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would change without writing anything or committing state",
    )
    sync_parser.add_argument(
        "--full",
        action="store_true",
        help="ignore stored sync tokens and read both calendars completely",
    )

    sub.add_parser("auth", help="run the Google OAuth consent flow")
    sub.add_parser("status", help="show the stored sync state")
    return parser


def _format_summary(stats: SyncStats) -> str:
    entries = [
        (stats.created_google, "created on Google"),
        (stats.updated_google, "updated on Google"),
        (stats.deleted_google, "deleted on Google"),
        (stats.created_synology, "created on Synology"),
        (stats.updated_synology, "updated on Synology"),
        (stats.deleted_synology, "deleted on Synology"),
        (stats.adopted, "adopted"),
        (stats.conflicts, "conflicts resolved"),
    ]
    parts = [f"{count} {label}" for count, label in entries if count]
    prefix = "Dry run" if stats.dry_run else "Sync complete"
    if not parts:
        return f"{prefix}: no changes"
    return f"{prefix}: " + ", ".join(parts)


def _cmd_auth(config: Config) -> int:
    token_file = run_oauth_flow(config)
    print(f"Saved Google credentials to {token_file}")
    return 0


def _cmd_status(config: Config) -> int:
    if not config.db_path.exists():
        print(f"No sync state at {config.db_path} yet (run a sync first).")
        return 0
    with Store(config.db_path) as store:
        info = store.status()
    print(f"State file:       {info['db_path']}")
    print(
        f"Tracked events:   {info['events']} "
        f"(present on Google: {info['google_present']}, "
        f"present on Synology: {info['synology_present']})"
    )
    print(
        "Google token:     "
        + ("stored (incremental sync)" if info["google_token"] else "none (next run reads everything)")
    )
    print(
        "Synology token:   "
        + ("stored (incremental sync)" if info["synology_token"] else "none (next run reads everything)")
    )
    return 0


def _cmd_sync(args: argparse.Namespace, config: Config) -> int:
    with Store(config.db_path) as store:
        google = GoogleCalendarClient.from_config(config)
        cached_href = store.get_synology_calendar_href(
            config.synology_calendar.strip().lower()
        )
        synology = SynologyCalendarClient.from_config(config, cached_href=cached_href)
        engine = SyncEngine(google, synology, store, dry_run=args.dry_run)
        stats = engine.run(full=args.full)
    print(_format_summary(stats))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    try:
        config = load_config(args.env_file)
        if args.command == "auth":
            return _cmd_auth(config)
        if args.command == "status":
            return _cmd_status(config)
        return _cmd_sync(args, config)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except (GoogleAuthError, SynologyError, SyncError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted. No state was committed; the next run will retry.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
