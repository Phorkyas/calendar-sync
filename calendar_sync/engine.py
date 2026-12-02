"""Two-way synchronization engine.

The engine compares the last committed state (SQLite) with fresh data from
both calendars, then applies the minimal set of writes needed to bring them
together. Change detection is semantic: each side is reduced to the normalized
model and hashed, so format round-trips do not cause update loops.

Rules:

* A server-side deletion always wins over a concurrent edit on the other side.
* Two concurrent edits are resolved last-write-wins by the event's
  ``LAST-MODIFIED``/``updated`` timestamp (Google wins ties).
* Events present on both sides but missing from the state file are adopted
  without touching either side when their content matches.
* State and sync tokens are committed only after every operation succeeded.
  On failure nothing is committed; the next run replays the deltas and
  re-adopts already-created events by UID.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from googleapiclient.errors import HttpError

from .converter import (
    google_events_to_group,
    group_to_ics,
    ics_to_groups,
    select_google_master,
)
from .google_client import GoogleCalendarClient, GoogleDelta
from .models import EventGroup
from .store import EventRow, Store
from .synology_client import CalDAVObject, SynologyCalendarClient, SynologyDelta

log = logging.getLogger(__name__)


class SyncError(RuntimeError):
    """Raised when one or more sync operations failed; nothing was committed."""


@dataclass
class SyncStats:
    dry_run: bool = False
    created_google: int = 0
    updated_google: int = 0
    deleted_google: int = 0
    created_synology: int = 0
    updated_synology: int = 0
    deleted_synology: int = 0
    adopted: int = 0
    conflicts: int = 0
    unchanged: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def changes(self) -> int:
        return (
            self.created_google
            + self.updated_google
            + self.deleted_google
            + self.created_synology
            + self.updated_synology
            + self.deleted_synology
            + self.adopted
            + self.conflicts
        )


@dataclass(frozen=True)
class _SideEvent:
    """What is currently known about one UID on one side."""

    present: bool
    content_hash: str | None = None
    identifier: str | None = None
    group: EventGroup | None = None


_ABSENT = _SideEvent(False)


def _syncable(event: dict) -> bool:
    """Only ordinary events are synced; birthdays/working-location are not."""
    return (event.get("eventType") or "default") == "default"


def _google_group(uid: str, events: list[dict]) -> tuple[EventGroup | None, str | None]:
    usable = [event for event in events if _syncable(event)]
    master = select_google_master(usable)
    group = google_events_to_group(uid, usable)
    master_id = master.get("id") if master is not None else None
    return group, master_id


def _describe(side_event: _SideEvent) -> str:
    if side_event.group is not None:
        summary = side_event.group.master.summary.strip()
        return summary[:60] if summary else "(no title)"
    return side_event.identifier or "?"


def _google_wins(google_side: _SideEvent, synology_side: _SideEvent) -> bool:
    google_stamp = google_side.group.last_modified if google_side.group else None
    synology_stamp = synology_side.group.last_modified if synology_side.group else None
    if google_stamp is None and synology_stamp is None:
        return True
    if google_stamp is None:
        return False
    if synology_stamp is None:
        return True
    return google_stamp >= synology_stamp


def _hash_ics(ics_data: str, uid: str) -> str | None:
    for group in ics_to_groups(ics_data):
        if group.uid == uid:
            return group.content_hash()
    return None


def _parse_synology_resource(obj: CalDAVObject) -> tuple[str, EventGroup] | None:
    groups = ics_to_groups(obj.data)
    if not groups:
        return None
    if len(groups) > 1:
        log.warning(
            "Synology resource %s contains %d events; only %s is synced",
            obj.href,
            len(groups),
            groups[0].uid,
        )
    return groups[0].uid, groups[0]


class SyncEngine:
    def __init__(
        self,
        google: GoogleCalendarClient,
        synology: SynologyCalendarClient,
        store: Store,
        *,
        dry_run: bool = False,
    ):
        self.google = google
        self.synology = synology
        self.store = store
        self.dry_run = dry_run
        self.stats = SyncStats(dry_run=dry_run)
        self.rows: dict[str, EventRow] = {}
        self.new_rows: dict[str, EventRow] = {}
        self._google_id_to_uid: dict[str, str] = {}

    # -- orchestration ----------------------------------------------------

    def run(self, *, full: bool = False) -> SyncStats:
        self.rows = self.store.load_rows()
        self.new_rows = {
            uid: EventRow(
                uid=row.uid,
                google_id=row.google_id,
                google_hash=row.google_hash,
                synology_href=row.synology_href,
                synology_hash=row.synology_hash,
            )
            for uid, row in self.rows.items()
        }
        self._google_id_to_uid = {
            row.google_id: uid for uid, row in self.rows.items() if row.google_id
        }

        tokens = self.store.get_tokens()
        google_token = None if full else tokens["google"]
        synology_token = None if full else tokens["synology"]
        google_delta, synology_delta = self._fetch_deltas(google_token, synology_token)

        google_view = self._build_google_view(google_delta)
        synology_view = self._build_synology_view(synology_delta)
        for uid in set(google_view) | set(synology_view):
            google_view.setdefault(uid, _ABSENT)
            synology_view.setdefault(uid, _ABSENT)

        uids = sorted(set(self.rows) | set(google_view) | set(synology_view))
        for uid in uids:
            try:
                self._process(uid, google_view[uid], synology_view[uid])
            except Exception as exc:  # collect and keep going; commit is skipped
                message = f"{uid}: {exc}"
                log.error("Sync failed for %s", message)
                self.stats.errors.append(message)

        if self.stats.errors:
            raise SyncError(
                f"{len(self.stats.errors)} operation(s) failed; no state was committed. "
                "The next run will retry. First error: " + self.stats.errors[0]
            )
        if not self.dry_run:
            # Remember which calendar the configured name resolved to, so the
            # next run can skip the CalDAV principal enumeration. Test fakes
            # carry neither attribute; they simply do not update the cache.
            href = getattr(self.synology, "calendar_href", None)
            name = getattr(self.synology, "calendar_name", None)
            self.store.commit(
                self.new_rows,
                google_delta.sync_token,
                synology_delta.sync_token,
                synology_calendar=(name, href) if name and href else None,
            )
        return self.stats

    def _fetch_deltas(
        self, google_token: str | None, synology_token: str | None
    ) -> tuple[GoogleDelta, SynologyDelta]:
        """Fetch both sides concurrently; their HTTP stacks are independent."""
        with ThreadPoolExecutor(max_workers=2) as pool:
            google_future = pool.submit(self.google.fetch_changes, google_token)
            synology_future = pool.submit(self.synology.fetch_changes, synology_token)
            # Await Google first so a failure surfaces as it did when the two
            # fetches ran serially (Google was always contacted first).
            google_delta = google_future.result()
            synology_delta = synology_future.result()
        return google_delta, synology_delta

    # -- current-state views ---------------------------------------------

    def _build_google_view(self, delta: GoogleDelta) -> dict[str, _SideEvent]:
        view: dict[str, _SideEvent] = {}
        if delta.full:
            by_uid: dict[str, list[dict]] = {}
            for event in delta.events:
                if not _syncable(event):
                    continue
                uid = event.get("iCalUID")
                if not uid:
                    log.debug("Google event %s has no iCalUID; skipped", event.get("id"))
                    continue
                by_uid.setdefault(uid, []).append(event)
            for uid, group_events in by_uid.items():
                group, master_id = _google_group(uid, group_events)
                if group is not None:
                    view[uid] = _SideEvent(True, group.content_hash(), master_id, group)
                else:
                    view[uid] = _ABSENT
            for uid in self.rows:
                view.setdefault(uid, _ABSENT)
            return view

        touched: set[str] = set()
        for event in delta.events:
            if not _syncable(event):
                continue
            uid = event.get("iCalUID") or self._uid_for_google_event(event)
            if uid is None:
                log.debug("Cannot map changed Google event %s to a UID", event.get("id"))
                continue
            touched.add(uid)

        for uid, row in self.rows.items():
            if uid in touched or row.google_hash is None:
                continue
            view[uid] = _SideEvent(True, row.google_hash, row.google_id)
        touched_uids = sorted(touched)
        if touched_uids:
            groups = self.google.get_groups_by_uids(touched_uids)
            for uid in touched_uids:
                group, master_id = _google_group(uid, groups[uid])
                if group is None:
                    view[uid] = _ABSENT
                else:
                    view[uid] = _SideEvent(True, group.content_hash(), master_id, group)
        return view

    def _uid_for_google_event(self, event: dict) -> str | None:
        """Map a deletion stub without ``iCalUID`` back to a stored UID."""
        for key in ("recurringEventId", "id"):
            event_id = event.get(key)
            if event_id and event_id in self._google_id_to_uid:
                return self._google_id_to_uid[event_id]
        return None

    def _build_synology_view(self, delta: SynologyDelta) -> dict[str, _SideEvent]:
        view: dict[str, _SideEvent] = {}
        href_to_uid = {
            row.synology_href: uid for uid, row in self.rows.items() if row.synology_href
        }
        if delta.full:
            for uid in self.rows:
                view[uid] = _ABSENT
        else:
            for uid, row in self.rows.items():
                if row.synology_hash is not None:
                    view[uid] = _SideEvent(True, row.synology_hash, row.synology_href)
                else:
                    view[uid] = _ABSENT

        deleted_hrefs = set(delta.deleted_hrefs)
        parsed_hrefs: set[str] = set()
        for obj in delta.events:
            parsed = _parse_synology_resource(obj)
            if parsed is None:
                log.warning("Skipping unparseable Synology resource %s", obj.href)
                continue
            uid, group = parsed
            parsed_hrefs.add(obj.href)
            existing = view.get(uid)
            if (
                existing is not None
                and existing.present
                and existing.identifier != obj.href
                and existing.identifier not in deleted_hrefs
            ):
                log.warning(
                    "Duplicate UID %s on Synology (%s and %s); %s is left alone",
                    uid,
                    existing.identifier,
                    obj.href,
                    obj.href,
                )
                continue
            view[uid] = _SideEvent(True, group.content_hash(), obj.href, group)

        for href in deleted_hrefs:
            if href in parsed_hrefs:
                continue
            uid = href_to_uid.get(href)
            if uid is None:
                log.debug("Deleted Synology object %s was not tracked; ignored", href)
                continue
            current = view.get(uid)
            if (
                current is not None
                and current.present
                and current.identifier in parsed_hrefs
            ):
                # The same UID reappeared at a new href (delete + recreate):
                # that is a move, not a deletion.
                log.debug(
                    "Synology object %s was replaced by %s; not a deletion",
                    href,
                    current.identifier,
                )
                continue
            view[uid] = _ABSENT
        return view

    # -- per-event decisions ---------------------------------------------

    def _process(self, uid: str, google_side: _SideEvent, synology_side: _SideEvent) -> None:
        row = self.rows.get(uid)
        google_changed = google_side.present and (
            row is None or row.google_hash != google_side.content_hash
        )
        synology_changed = synology_side.present and (
            row is None or row.synology_hash != synology_side.content_hash
        )
        google_gone = (
            not google_side.present and row is not None and row.google_hash is not None
        )
        synology_gone = (
            not synology_side.present and row is not None and row.synology_hash is not None
        )

        if google_side.present and synology_side.present:
            if google_side.content_hash == synology_side.content_hash:
                if google_changed or synology_changed or row is None:
                    self._adopt(uid, google_side, synology_side)
                else:
                    self._refresh_row(uid, google_side, synology_side)
                return
            if google_changed and synology_changed:
                self.stats.conflicts += 1
                if _google_wins(google_side, synology_side):
                    log.info(
                        "Conflict for %r (%s): Google is newer, pushing to Synology",
                        _describe(google_side),
                        uid,
                    )
                    self._push_to_synology(uid, google_side, synology_side)
                else:
                    log.info(
                        "Conflict for %r (%s): Synology is newer, pushing to Google",
                        _describe(synology_side),
                        uid,
                    )
                    self._push_to_google(uid, synology_side, google_side)
            elif google_changed:
                self._push_to_synology(uid, google_side, synology_side)
            elif synology_changed:
                self._push_to_google(uid, synology_side, google_side)
            else:
                self._refresh_row(uid, google_side, synology_side)
            return

        if google_side.present:  # Synology does not have it
            if synology_gone:
                log.info(
                    "Deletion wins for %r (%s): removing it from Google",
                    _describe(google_side),
                    uid,
                )
                self._delete_on_google(uid, google_side)
            else:
                self._push_to_synology(uid, google_side, synology_side)
            return

        if synology_side.present:  # Google does not have it
            if google_gone:
                log.info(
                    "Deletion wins for %r (%s): removing it from Synology",
                    _describe(synology_side),
                    uid,
                )
                self._delete_on_synology(uid, synology_side)
            else:
                self._push_to_google(uid, synology_side, google_side)
            return

        if row is not None:
            log.debug("Both sides no longer have %s; dropping its mapping", uid)
            self.new_rows.pop(uid, None)

    def _adopt(self, uid: str, google_side: _SideEvent, synology_side: _SideEvent) -> None:
        self.stats.adopted += 1
        log.debug("Adopting existing event %s on both sides", uid)
        self._store_row(uid, google_side, synology_side)

    def _refresh_row(
        self, uid: str, google_side: _SideEvent, synology_side: _SideEvent
    ) -> None:
        """Keep stored identifiers current when the content did not change."""
        row = self.rows.get(uid)
        if (
            row is not None
            and row.google_id == google_side.identifier
            and row.synology_href == synology_side.identifier
        ):
            self.stats.unchanged += 1
            return
        log.debug("Refreshing stored identifiers for %s", uid)
        self._store_row(uid, google_side, synology_side)

    def _store_row(
        self, uid: str, google_side: _SideEvent, synology_side: _SideEvent
    ) -> None:
        self.new_rows[uid] = EventRow(
            uid=uid,
            google_id=google_side.identifier,
            google_hash=google_side.content_hash,
            synology_href=synology_side.identifier,
            synology_hash=synology_side.content_hash,
        )

    # -- writes -----------------------------------------------------------

    def _push_to_synology(
        self, uid: str, google_side: _SideEvent, synology_side: _SideEvent
    ) -> None:
        group = google_side.group
        if group is None:
            raise RuntimeError("current Google data is unavailable")
        creating = not synology_side.present
        log.info(
            "Google -> Synology: %s %r (%s)",
            "create" if creating else "update",
            _describe(google_side),
            uid,
        )
        if self.dry_run:
            if creating:
                self.stats.created_synology += 1
            else:
                self.stats.updated_synology += 1
            return

        ics_data = group_to_ics(group)
        if creating:
            obj = self.synology.create_event(ics_data, uid=uid)
            href = obj.href
            self.stats.created_synology += 1
        else:
            if not synology_side.identifier:
                raise RuntimeError("Synology event href is unknown")
            obj = self.synology.update_event(synology_side.identifier, ics_data)
            href = obj.href
            self.stats.updated_synology += 1
        self.new_rows[uid] = EventRow(
            uid=uid,
            google_id=google_side.identifier,
            google_hash=google_side.content_hash,
            synology_href=href,
            synology_hash=_hash_ics(ics_data, uid) or group.content_hash(),
        )

    def _push_to_google(
        self, uid: str, synology_side: _SideEvent, google_side: _SideEvent
    ) -> None:
        group = synology_side.group
        if group is None:
            raise RuntimeError("current Synology data is unavailable")
        creating = not google_side.present
        log.info(
            "Synology -> Google: %s %r (%s)",
            "create" if creating else "update",
            _describe(synology_side),
            uid,
        )
        if self.dry_run:
            if creating:
                self.stats.created_google += 1
            else:
                self.stats.updated_google += 1
            return

        if creating:
            master_id = self._import_to_google(uid, group)
            self.stats.created_google += 1
        else:
            if not google_side.identifier:
                raise RuntimeError("Google event id is unknown")
            self.google.apply_group(google_side.identifier, uid, group)
            master_id = google_side.identifier
            self.stats.updated_google += 1

        # Read back Google's actual state: content may have been normalized or
        # partially applied (e.g. a rejected exception). Storing the observed
        # hash keeps the next run from echoing the push back.
        events = self.google.get_group_by_uid(uid)
        current, observed_master_id = _google_group(uid, events)
        if current is None or (observed_master_id or master_id) is None:
            raise RuntimeError("event disappeared from Google right after being written")
        self.new_rows[uid] = EventRow(
            uid=uid,
            google_id=observed_master_id or master_id,
            google_hash=current.content_hash(),
            synology_href=synology_side.identifier,
            synology_hash=synology_side.content_hash,
        )

    def _import_to_google(self, uid: str, group: EventGroup) -> str:
        try:
            created = self.google.import_group(uid, group)
            return created["id"]
        except HttpError as exc:
            if getattr(exc.resp, "status", None) != 409:
                raise
            # A previous run already imported this event but did not commit.
            log.info("Google already has UID %s; updating it instead", uid)
            events = self.google.get_group_by_uid(uid)
            current, master_id = _google_group(uid, events)
            if current is None or not master_id:
                raise
            self.google.apply_group(master_id, uid, group)
            return master_id

    def _delete_on_google(self, uid: str, google_side: _SideEvent) -> None:
        if self.dry_run:
            self.stats.deleted_google += 1
            return
        if not google_side.identifier:
            raise RuntimeError("Google event id is unknown")
        self.google.delete_event(google_side.identifier)
        self.stats.deleted_google += 1
        self.new_rows.pop(uid, None)

    def _delete_on_synology(self, uid: str, synology_side: _SideEvent) -> None:
        if self.dry_run:
            self.stats.deleted_synology += 1
            return
        if not synology_side.identifier:
            raise RuntimeError("Synology event href is unknown")
        self.synology.delete_event(synology_side.identifier)
        self.stats.deleted_synology += 1
        self.new_rows.pop(uid, None)
