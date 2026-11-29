"""Thin wrapper around the Synology Calendar CalDAV server.

python-caldav's ``get_objects_by_sync_token`` performs an RFC 6578
sync-collection REPORT and falls back to full retrieval (with a fingerprint
token) when the server does not support sync tokens.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import caldav
from caldav.lib.error import NotFoundError, UidConflictError

from .config import Config

log = logging.getLogger(__name__)


class SynologyError(RuntimeError):
    """Raised when the Synology CalDAV server cannot be used."""


@dataclass
class CalDAVObject:
    href: str
    etag: str | None
    data: str


@dataclass
class SynologyDelta:
    """Objects fetched from the NAS plus the state token for the next run."""

    events: list[CalDAVObject]
    deleted_hrefs: set[str]
    sync_token: str | None
    full: bool  # True when this is a complete listing rather than a delta


def _canonical_href(url) -> str:
    try:
        return str(url.canonical())
    except AttributeError:
        return str(url)


def _display_name(calendar) -> str:
    try:
        return calendar.get_display_name() or ""
    except Exception:
        return ""


class SynologyCalendarClient:
    def __init__(self, calendar):
        self.calendar = calendar

    @classmethod
    def from_config(cls, config: Config) -> "SynologyCalendarClient":
        client = caldav.DAVClient(
            url=config.synology_url,
            username=config.synology_username,
            password=config.synology_password,
            ssl_verify_cert=config.synology_verify_ssl,
            timeout=60,
        )
        try:
            calendars = client.principal().calendars()
        except Exception as exc:
            raise SynologyError(
                f"Could not connect to the Synology CalDAV server at "
                f"{config.synology_url}: {exc}. Check SYNOLOGY_URL (use the CalDAV "
                "account URL from Calendar -> Settings -> CalDAV Account), credentials "
                "and SSL settings."
            ) from exc

        wanted = config.synology_calendar.strip().lower()
        available: list[str] = []
        selected = None
        for calendar in calendars:
            display = _display_name(calendar)
            available.append(display or _canonical_href(calendar.url))
            if wanted and wanted in {display.strip().lower(), _canonical_href(calendar.url).lower()}:
                selected = calendar
                break
        if selected is None:
            for calendar in calendars:
                if wanted and wanted in _canonical_href(calendar.url).lower():
                    selected = calendar
                    break
        if selected is None:
            raise SynologyError(
                f"Calendar {config.synology_calendar!r} was not found on the NAS. "
                f"Available calendars: {', '.join(available) or '(none)'}"
            )
        log.debug("Using Synology calendar %r", _canonical_href(selected.url))
        return cls(selected)

    def fetch_changes(self, sync_token: str | None) -> SynologyDelta:
        """List changed calendar objects since ``sync_token`` (or all if None)."""
        previous = sync_token
        try:
            collection = self.calendar.get_objects_by_sync_token(previous, load_objects=False)
        except Exception as exc:
            raise SynologyError(f"Could not list events from the Synology calendar: {exc}") from exc

        token = collection.sync_token
        token_str = str(token) if token is not None else None

        # The fallback mode uses a fingerprint token: an unchanged fingerprint
        # means "nothing changed" even though the object list is empty.
        if previous is not None and str(previous).startswith("fake-") and token_str == str(previous):
            return SynologyDelta(events=[], deleted_hrefs=set(), sync_token=token, full=False)

        deleted = {_canonical_href(url) for url in collection.deleted_urls}
        full = previous is None or token_str is None or token_str.startswith("fake-")

        candidates = [
            obj for obj in collection.objects if _canonical_href(obj.url) not in deleted
        ]
        events: list[CalDAVObject] = []
        if full:
            # A full sync: fetch any missing payloads in one request rather than
            # loading objects one by one.
            sources = {_canonical_href(obj.url): obj for obj in candidates if obj.data}
            if len(sources) < len(candidates):
                try:
                    for obj in self.calendar.get_events():
                        sources.setdefault(_canonical_href(obj.url), obj)
                except Exception as exc:
                    raise SynologyError(
                        f"Could not read events from the Synology calendar: {exc}"
                    ) from exc
            for obj in candidates:
                href = _canonical_href(obj.url)
                source = sources.get(href)
                if source is None or not source.data:
                    log.debug("Skipping Synology object without readable data: %s", href)
                    continue
                events.append(
                    CalDAVObject(href=href, etag=obj.etag or source.etag, data=source.data)
                )
        else:
            for obj in candidates:
                data = obj.data
                if not data:
                    try:
                        obj.load()
                    except NotFoundError:
                        deleted.add(_canonical_href(obj.url))
                        continue
                    data = obj.data
                if not data:
                    log.debug("Skipping Synology object without data: %s", _canonical_href(obj.url))
                    continue
                events.append(CalDAVObject(href=_canonical_href(obj.url), etag=obj.etag, data=data))

        return SynologyDelta(events=events, deleted_hrefs=deleted, sync_token=token, full=full)

    def create_event(self, ics_data: str, uid: str | None = None) -> CalDAVObject:
        try:
            event = self.calendar.add_event(ics_data, increase_seqno=False)
        except UidConflictError:
            # A previous run already created this event but crashed before the
            # state was committed; adopt the existing resource instead.
            if not uid:
                raise
            event = self.calendar.get_event_by_uid(uid)
            event.save(raw_data=ics_data.encode("utf-8"), increase_seqno=False)
        if event.url is None:
            raise SynologyError("Synology did not return a URL for the created event")
        return CalDAVObject(href=_canonical_href(event.url), etag=event.etag, data=ics_data)

    def update_event(self, href: str, ics_data: str) -> CalDAVObject:
        event = self.calendar.event_by_url(href)
        # raw_data is stored verbatim: no SEQUENCE bump, no re-serialization.
        event.save(raw_data=ics_data.encode("utf-8"), increase_seqno=False)
        return CalDAVObject(href=href, etag=event.etag, data=ics_data)

    def delete_event(self, href: str) -> None:
        try:
            event = self.calendar.event_by_url(href)
            event.delete()
        except NotFoundError:
            return
