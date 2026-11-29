"""Thin wrapper around the Google Calendar API v3.

Only the operations needed for synchronization are exposed. Change detection
relies on incremental listing with ``syncToken``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .config import Config
from .converter import (
    google_override_key,
    group_to_google_payloads,
    parse_google_datetime,
)
from .google_auth import load_credentials
from .models import EventGroup, value_key

log = logging.getLogger(__name__)

_PAGE_SIZE = 2500


@dataclass
class GoogleDelta:
    """Events fetched from Google plus the state token for the next run."""

    events: list[dict]
    sync_token: str | None
    full: bool  # True when this is a complete listing rather than a delta


class GoogleCalendarClient:
    def __init__(self, service, calendar_id: str):
        self._service = service
        self.calendar_id = calendar_id

    @classmethod
    def from_config(cls, config: Config) -> "GoogleCalendarClient":
        credentials = load_credentials(config)
        service = build("calendar", "v3", credentials=credentials, cache_discovery=False)
        return cls(service, config.google_calendar_id)

    # -- reading ----------------------------------------------------------

    def fetch_changes(self, sync_token: str | None) -> GoogleDelta:
        """List events changed since ``sync_token`` (or everything if None/expired)."""
        if sync_token:
            try:
                events, token = self._list_events(showDeleted=True, syncToken=sync_token)
                return GoogleDelta(events=events, sync_token=token, full=False)
            except HttpError as exc:
                status = getattr(exc.resp, "status", None)
                if status != 410:
                    raise
                log.info("Google sync token expired; falling back to a full listing")
        # showDeleted=True keeps cancelled exceptions, which carry the
        # "deleted instance" information for recurring events. Cancelled
        # masters are recognized as deletions by the converter/engine.
        events, token = self._list_events(showDeleted=True)
        return GoogleDelta(events=events, sync_token=token, full=True)

    def _list_events(self, **params) -> tuple[list[dict], str | None]:
        events: list[dict] = []
        page_token = None
        while True:
            response = (
                self._service.events()
                .list(
                    calendarId=self.calendar_id,
                    singleEvents=False,
                    maxResults=_PAGE_SIZE,
                    pageToken=page_token,
                    **params,
                )
                .execute()
            )
            events.extend(response.get("items", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                return events, response.get("nextSyncToken")

    def get_group_by_uid(self, uid: str) -> list[dict]:
        """Fetch the master and all exceptions of one logical event.

        Google's incremental delta can contain a lone exception without its
        master, so a change on an exception requires fetching the full group.
        """
        try:
            events, _ = self._list_events(iCalUID=uid, showDeleted=True)
        except HttpError as exc:
            if getattr(exc.resp, "status", None) != 400:
                raise
            events = []
        if not any(not event.get("recurringEventId") for event in events):
            log.debug("iCalUID lookup returned no master for %s; scanning full list", uid)
            all_events, _ = self._list_events(showDeleted=True)
            events = [event for event in all_events if event.get("iCalUID") == uid]
        return events

    def get_event(self, event_id: str) -> dict | None:
        try:
            return (
                self._service.events()
                .get(calendarId=self.calendar_id, eventId=event_id)
                .execute()
            )
        except HttpError as exc:
            if getattr(exc.resp, "status", None) in (404, 410):
                return None
            raise

    # -- writing ----------------------------------------------------------

    def import_event(self, body: dict) -> dict:
        """``events.import`` — the only way to create an event with a chosen iCalUID."""
        resource = self._service.events()
        method = getattr(resource, "import_", None) or getattr(resource, "import")
        return method(calendarId=self.calendar_id, body=body).execute()

    def patch_event(self, event_id: str, body: dict) -> dict:
        return (
            self._service.events()
            .patch(calendarId=self.calendar_id, eventId=event_id, body=body)
            .execute()
        )

    def delete_event(self, event_id: str) -> None:
        try:
            self._service.events().delete(
                calendarId=self.calendar_id, eventId=event_id
            ).execute()
        except HttpError as exc:
            if getattr(exc.resp, "status", None) not in (404, 410):
                raise

    # -- group-level operations ------------------------------------------

    def import_group(self, uid: str, group: EventGroup) -> dict:
        """Create a whole event group on Google, preserving the UID."""
        master_body, override_bodies = group_to_google_payloads(group)
        master_body["iCalUID"] = uid
        created = self.import_event(master_body)
        for body in override_bodies:
            self._write_override(created["id"], body)
        return created

    def apply_group(self, master_id: str, uid: str, group: EventGroup) -> dict:
        """Push a complete group state onto an existing Google event."""
        master_body, override_bodies = group_to_google_payloads(group)
        if group.master.rrule is None:
            # Explicitly clear recurrence when it was removed on the other side.
            master_body["recurrence"] = []
        # Fetch first so stale exceptions can be identified — also when the
        # series stopped recurring and its exceptions must be removed.
        current = self.get_group_by_uid(uid)
        patched = self.patch_event(master_id, master_body)
        self._reconcile_overrides(master_id, current, override_bodies)
        return patched

    def _reconcile_overrides(
        self, master_id: str, current: list[dict], override_bodies: list[dict]
    ) -> None:
        current_by_key: dict[str, dict] = {}
        for event in current:
            if event.get("recurringEventId") and event.get("status") != "cancelled":
                current_by_key[google_override_key(event)] = event
        for body in override_bodies:
            key = value_key(_original_start(body))
            existing = current_by_key.pop(key, None)
            if existing is not None:
                try:
                    self.patch_event(existing["id"], body)
                except HttpError as exc:
                    log.warning(
                        "Could not update recurrence exception %s: %s", existing.get("id"), exc
                    )
            else:
                self._write_override(master_id, body)
        for stale in current_by_key.values():
            try:
                self.delete_event(stale["id"])
            except HttpError as exc:
                log.warning("Could not delete recurrence exception %s: %s", stale.get("id"), exc)

    def _write_override(self, master_id: str, body: dict) -> dict | None:
        """Modify one instance of a series by patching its deterministic ID."""
        original = body.get("originalStartTime") or {}
        try:
            if "date" in original:
                stamp = date.fromisoformat(original["date"]).strftime("%Y%m%d")
            else:
                dt = datetime.fromisoformat(original["dateTime"].replace("Z", "+00:00"))
                stamp = dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        except (KeyError, ValueError):
            log.warning(
                "Cannot compute a Google instance ID for exception %r; skipped",
                body.get("summary"),
            )
            return None
        instance_id = f"{master_id}_{stamp}"
        try:
            return self.patch_event(instance_id, body)
        except HttpError as exc:
            log.warning(
                "Could not modify Google instance %s (%s); the exception was not applied",
                instance_id,
                exc,
            )
            return None

def _original_start(body: dict) -> date | datetime | None:
    parsed = parse_google_datetime(body.get("originalStartTime"))
    if parsed is None:
        return None
    return parsed.date_value if parsed.date_value is not None else parsed.datetime_value
