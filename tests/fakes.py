"""In-memory stand-ins for the two remote calendars.

They emulate the parts of the real clients the engine depends on, including
incremental sync tokens, so the tests exercise the real engine code paths
(full syncs, deltas, tombstones) without network access.
"""

from __future__ import annotations

import itertools
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from calendar_sync.converter import group_to_google_payloads, ics_to_groups
from calendar_sync.google_client import GoogleDelta
from calendar_sync.models import EventGroup
from calendar_sync.synology_client import CalDAVObject, SynologyDelta

_START = datetime(2026, 1, 1, tzinfo=timezone.utc)


class FakeGoogleCalendar:
    """A minimal Google Calendar service with sync-token semantics."""

    def __init__(self):
        self.events: dict[str, dict] = {}
        self._ids = itertools.count(1)
        self._version = 0
        self._history: list[tuple[int, str]] = []
        self._tombstones: dict[str, dict] = {}
        self._clock = itertools.count(1)
        self.fail_imports = 0
        self.omit_icaluid_in_tombstones = False
        self.batch_calls = 0
        self.group_calls = 0
        self.fail_group_uid: str | None = None

    # -- test helpers -----------------------------------------------------

    def _now(self) -> str:
        return (_START + timedelta(seconds=next(self._clock))).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _bump(self, event_id: str) -> None:
        self._version += 1
        self._history.append((self._version, event_id))

    def add(self, event: dict) -> dict:
        event = deepcopy(event)
        event.setdefault("id", f"evt{next(self._ids)}")
        event.setdefault("iCalUID", event["id"])
        event.setdefault("status", "confirmed")
        event.setdefault("updated", self._now())
        self.events[event["id"]] = event
        self._bump(event["id"])
        return deepcopy(event)

    def update(self, event_id: str, **fields) -> dict:
        event = deepcopy(self.events[event_id])
        event.update(deepcopy(fields))
        event["updated"] = fields.get("updated", self._now())
        self.events[event_id] = event
        self._bump(event_id)
        return deepcopy(event)

    def delete_instance(self, master_id: str, original_start: dict) -> dict:
        """Delete one occurrence the way Google does: a cancelled exception."""
        master = self.events[master_id]
        stub = {
            "id": f"{master_id}_deleted{next(self._ids)}",
            "iCalUID": master["iCalUID"],
            "recurringEventId": master_id,
            "status": "cancelled",
            "originalStartTime": deepcopy(original_start),
            "start": deepcopy(original_start),
            "end": deepcopy(original_start),
            "updated": self._now(),
        }
        self.events[stub["id"]] = stub
        self._bump(stub["id"])
        return deepcopy(stub)

    def by_uid(self, uid: str) -> list[dict]:
        return [event for event in self.events.values() if event.get("iCalUID") == uid]

    def live_by_uid(self, uid: str) -> list[dict]:
        return [event for event in self.by_uid(uid) if event.get("status") != "cancelled"]

    # -- client interface -------------------------------------------------

    def fetch_changes(self, sync_token: str | None) -> GoogleDelta:
        if sync_token is None:
            # The real client lists with showDeleted=True; cancelled masters
            # become "absent" and cancelled exceptions become EXDATEs.
            return GoogleDelta(
                events=[deepcopy(event) for event in self.events.values()],
                sync_token=str(self._version),
                full=True,
            )

        since = int(sync_token)
        changed = {event_id for version, event_id in self._history if version > since}
        events: list[dict] = []
        for event_id in sorted(changed):
            if event_id in self.events:
                events.append(deepcopy(self.events[event_id]))
            else:
                stub = deepcopy(
                    self._tombstones.get(event_id, {"id": event_id, "status": "cancelled"})
                )
                if self.omit_icaluid_in_tombstones:
                    stub.pop("iCalUID", None)
                events.append(stub)
        return GoogleDelta(events=events, sync_token=str(self._version), full=False)

    def get_group_by_uid(self, uid: str) -> list[dict]:
        self.group_calls += 1
        return deepcopy(self.by_uid(uid))

    def get_groups_by_uids(self, uids: list[str]) -> dict[str, list[dict]]:
        self.batch_calls += 1
        if self.fail_group_uid is not None and self.fail_group_uid in uids:
            raise RuntimeError(
                f"simulated Google batch fetch failure for {self.fail_group_uid}"
            )
        return {uid: deepcopy(self.by_uid(uid)) for uid in uids}

    def get_event(self, event_id: str) -> dict | None:
        event = self.events.get(event_id)
        return deepcopy(event) if event is not None else None

    def import_event(self, body: dict) -> dict:
        if self.fail_imports > 0:
            self.fail_imports -= 1
            raise RuntimeError("simulated Google import failure")
        event = deepcopy(body)
        event.setdefault("id", f"evt{next(self._ids)}")
        event.setdefault("status", "confirmed")
        event.setdefault("updated", self._now())
        self.events[event["id"]] = event
        self._bump(event["id"])
        return deepcopy(event)

    def patch_event(self, event_id: str, body: dict) -> dict:
        if event_id not in self.events:
            raise KeyError(event_id)
        event = self.events[event_id]
        event.update(deepcopy(body))
        event["updated"] = self._now()
        self._bump(event_id)
        return deepcopy(event)

    def delete_event(self, event_id: str) -> None:
        event = self.events.pop(event_id, None)
        if event is None:
            return
        self._tombstones[event_id] = {
            "id": event_id,
            "iCalUID": event.get("iCalUID"),
            "status": "cancelled",
        }
        self._bump(event_id)
        children = [
            child_id
            for child_id, child in self.events.items()
            if child.get("recurringEventId") == event_id
        ]
        for child_id in children:
            child = self.events.pop(child_id)
            self._tombstones[child_id] = {
                "id": child_id,
                "iCalUID": child.get("iCalUID"),
                "recurringEventId": event_id,
                "originalStartTime": child.get("originalStartTime"),
                "status": "cancelled",
            }
            self._bump(child_id)

    def import_group(self, uid: str, group: EventGroup) -> dict:
        master_body, override_bodies = group_to_google_payloads(group)
        master_body["iCalUID"] = uid
        created = self.import_event(master_body)
        self._apply_overrides(created["id"], uid, override_bodies)
        return created

    def apply_group(self, master_id: str, uid: str, group: EventGroup) -> dict:
        master_body, override_bodies = group_to_google_payloads(group)
        if group.master.rrule is None:
            master_body["recurrence"] = []
        patched = self.patch_event(master_id, master_body)
        children = [
            child_id
            for child_id, child in self.events.items()
            if child.get("recurringEventId") == master_id
        ]
        for child_id in children:
            del self.events[child_id]
            self._bump(child_id)
        self._apply_overrides(master_id, uid, override_bodies)
        return patched

    def _apply_overrides(self, master_id: str, uid: str, bodies: list[dict]) -> None:
        for index, body in enumerate(bodies):
            event = deepcopy(body)
            event["id"] = f"{master_id}_o{index}"
            event["iCalUID"] = uid
            event["recurringEventId"] = master_id
            event.setdefault("status", "confirmed")
            event["updated"] = self._now()
            self.events[event["id"]] = event
            self._bump(event["id"])


def _uid_of(ics_data: str) -> str | None:
    groups = ics_to_groups(ics_data)
    return groups[0].uid if groups else None


class FakeSynologyCalendar:
    """A CalDAV calendar with versioned deltas and UID-conflict adoption."""

    def __init__(self):
        self.resources: dict[str, str] = {}
        self._ids = itertools.count(1)
        self._version = 0
        self._history: list[tuple[int, str]] = []
        self.fail_creates = 0
        self.raise_after_create = False
        self.full_only = False  # emulate a server without sync-token support

    # -- test helpers -----------------------------------------------------

    def seed(self, ics_data: str) -> str:
        href = f"/cal/{next(self._ids)}.ics"
        self.resources[href] = ics_data
        self._bump(href)
        return href

    def _bump(self, href: str) -> None:
        self._version += 1
        self._history.append((self._version, href))

    def href_for_uid(self, uid: str) -> str | None:
        for href, data in self.resources.items():
            if _uid_of(data) == uid:
                return href
        return None

    def group_for_uid(self, uid: str):
        href = self.href_for_uid(uid)
        if href is None:
            return None, None
        groups = ics_to_groups(self.resources[href])
        for group in groups:
            if group.uid == uid:
                return href, group
        return href, None

    # -- client interface -------------------------------------------------

    def fetch_changes(self, sync_token: str | None) -> SynologyDelta:
        token = f"t{self._version}"
        if self.full_only:
            if sync_token == token:
                return SynologyDelta(events=[], deleted_hrefs=set(), sync_token=token, full=False)
            return SynologyDelta(
                events=[CalDAVObject(href, None, data) for href, data in self.resources.items()],
                deleted_hrefs=set(),
                sync_token=token,
                full=True,
            )
        if sync_token is None:
            return SynologyDelta(
                events=[CalDAVObject(href, None, data) for href, data in self.resources.items()],
                deleted_hrefs=set(),
                sync_token=token,
                full=True,
            )
        if sync_token == token:
            return SynologyDelta(events=[], deleted_hrefs=set(), sync_token=token, full=False)
        since = int(sync_token.lstrip("t"))
        touched = {href for version, href in self._history if version > since}
        events = [
            CalDAVObject(href, None, self.resources[href])
            for href in sorted(touched)
            if href in self.resources
        ]
        deleted = {href for href in touched if href not in self.resources}
        return SynologyDelta(
            events=events, deleted_hrefs=deleted, sync_token=token, full=False
        )

    def create_event(self, ics_data: str, uid: str | None = None) -> CalDAVObject:
        if self.fail_creates > 0:
            self.fail_creates -= 1
            raise RuntimeError("simulated Synology create failure")
        if uid is not None:
            existing = self.href_for_uid(uid)
            if existing is not None:
                self.resources[existing] = ics_data
                self._bump(existing)
                if self.raise_after_create:
                    self.raise_after_create = False
                    raise RuntimeError("simulated crash after create")
                return CalDAVObject(existing, None, ics_data)
        href = f"/cal/{next(self._ids)}.ics"
        self.resources[href] = ics_data
        self._bump(href)
        if self.raise_after_create:
            self.raise_after_create = False
            raise RuntimeError("simulated crash after create")
        return CalDAVObject(href, None, ics_data)

    def update_event(self, href: str, ics_data: str) -> CalDAVObject:
        if href not in self.resources:
            raise KeyError(href)
        self.resources[href] = ics_data
        self._bump(href)
        return CalDAVObject(href, None, ics_data)

    def delete_event(self, href: str) -> None:
        if self.resources.pop(href, None) is not None:
            self._bump(href)
