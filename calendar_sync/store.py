"""SQLite-backed sync state.

Two tables:

* ``event_map`` — one row per logical event (UID), holding the identifiers and
  the *content hash* last observed on each side. Hashes, not server etags, are
  what drive change detection, so the two sides may use different content
  representations without causing sync loops.
* ``sync_state`` — the per-side incremental-sync token to use on the next run.

Rows and tokens are written in a single transaction at the end of a successful
run. If a run fails or crashes, nothing is committed: the next run replays the
same deltas and re-adopts events by UID, which is idempotent.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_map (
    uid            TEXT PRIMARY KEY,
    google_id      TEXT,
    google_hash    TEXT,
    synology_href  TEXT,
    synology_hash  TEXT
);
CREATE TABLE IF NOT EXISTS sync_state (
    side  TEXT PRIMARY KEY,
    token TEXT
);
"""

# Cache of the Synology calendar the config name resolved to, so later runs can
# skip the CalDAV principal enumeration. Stored as a name/href pair: a config
# rename must trigger fresh enumeration instead of reusing the old calendar.
_SYNOLOGY_NAME_KEY = "synology_calendar_name"
_SYNOLOGY_HREF_KEY = "synology_calendar_href"


@dataclass
class EventRow:
    """Last synchronized state of one logical event."""

    uid: str
    google_id: str | None = None
    google_hash: str | None = None
    synology_href: str | None = None
    synology_hash: str | None = None

    @property
    def google_present(self) -> bool:
        return self.google_hash is not None

    @property
    def synology_present(self) -> bool:
        return self.synology_hash is not None


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if self.path.parent != Path(""):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def load_rows(self) -> dict[str, EventRow]:
        rows: dict[str, EventRow] = {}
        for record in self._conn.execute("SELECT * FROM event_map"):
            row = EventRow(
                uid=record["uid"],
                google_id=record["google_id"],
                google_hash=record["google_hash"],
                synology_href=record["synology_href"],
                synology_hash=record["synology_hash"],
            )
            rows[row.uid] = row
        return rows

    def get_tokens(self) -> dict[str, str | None]:
        tokens: dict[str, str | None] = {"google": None, "synology": None}
        for record in self._conn.execute("SELECT side, token FROM sync_state"):
            if record["side"] in tokens:
                tokens[record["side"]] = record["token"]
        return tokens

    def get_synology_calendar_href(self, expected_name: str) -> str | None:
        """Return the cached calendar address when it belongs to this name."""
        record = self._conn.execute(
            "SELECT token FROM sync_state WHERE side = ?", (_SYNOLOGY_NAME_KEY,)
        ).fetchone()
        if record is None or record["token"] != expected_name:
            return None
        record = self._conn.execute(
            "SELECT token FROM sync_state WHERE side = ?", (_SYNOLOGY_HREF_KEY,)
        ).fetchone()
        return record["token"] if record is not None else None

    def _set_state(self, key: str, value: str | None) -> None:
        self._conn.execute(
            "INSERT INTO sync_state (side, token) VALUES (?, ?) "
            "ON CONFLICT(side) DO UPDATE SET token = excluded.token",
            (key, value),
        )

    def commit(
        self,
        rows: dict[str, EventRow],
        google_token: str | None,
        synology_token: str | None,
        *,
        synology_calendar: tuple[str, str] | None = None,
    ) -> None:
        """Atomically replace the event map and advance the sync tokens."""
        with self._conn:
            self._conn.execute("DELETE FROM event_map")
            self._conn.executemany(
                "INSERT INTO event_map (uid, google_id, google_hash, synology_href, synology_hash) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (row.uid, row.google_id, row.google_hash, row.synology_href, row.synology_hash)
                    for row in rows.values()
                ],
            )
            self._set_state("google", google_token)
            self._set_state("synology", synology_token)
            if synology_calendar is not None:
                name, href = synology_calendar
                self._set_state(_SYNOLOGY_NAME_KEY, name)
                self._set_state(_SYNOLOGY_HREF_KEY, href)

    def status(self) -> dict:
        tokens = self.get_tokens()
        counting = self._conn.execute(
            "SELECT "
            "  COUNT(*) AS total, "
            "  SUM(google_hash IS NOT NULL) AS google_present, "
            "  SUM(synology_hash IS NOT NULL) AS synology_present "
            "FROM event_map"
        ).fetchone()
        return {
            "db_path": str(self.path),
            "events": counting["total"] or 0,
            "google_present": counting["google_present"] or 0,
            "synology_present": counting["synology_present"] or 0,
            "google_token": tokens["google"],
            "synology_token": tokens["synology"],
        }
