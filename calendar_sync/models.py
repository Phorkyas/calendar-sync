"""Format-neutral normalized event model.

Both Google Calendar API events and CalDAV VEVENTs are mapped into this
representation. Content hashes computed here drive change detection, so the
same logical event must hash identically regardless of which format it came
from.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo


def utc_stamp(value: datetime) -> str:
    """Stable UTC stamp (``YYYYMMDDTHHMMSSZ``) for comparisons and Google IDs."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def value_key(value: date | datetime | None) -> str:
    """Stable, comparable key for a date or datetime."""
    if value is None:
        return "-"
    if isinstance(value, datetime):
        return "T:" + utc_stamp(value)
    return "D:" + value.strftime("%Y%m%d")


@dataclass(frozen=True)
class RecurrenceLine:
    """One RRULE/EXDATE/RDATE property, close to its iCalendar wire form."""

    name: str  # "RRULE" | "EXDATE" | "RDATE"
    value: str
    params: tuple[tuple[str, str], ...] = ()

    def to_ical_line(self) -> str:
        rendered = "".join(f";{key}={val}" for key, val in self.params)
        return f"{self.name}{rendered}:{self.value}"

    def _instant_key(self, raw: str) -> str:
        raw = raw.strip().upper()
        params = dict(self.params)
        tzid = params.get("TZID")
        try:
            if len(raw) == 8 and raw.isdigit():
                return "D:" + raw
            if raw.endswith("Z"):
                dt = datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            else:
                dt = datetime.strptime(raw, "%Y%m%dT%H%M%S")
                if tzid:
                    dt = dt.replace(tzinfo=ZoneInfo(tzid))
                else:
                    dt = dt.replace(tzinfo=timezone.utc)
            return "T:" + utc_stamp(dt)
        except (ValueError, KeyError):
            # Unknown timezone or unparseable value: compare the raw text.
            return raw

    def instant_keys(self) -> set[str]:
        """UTC-normalized keys for every value in this line."""
        return {
            self._instant_key(part)
            for part in self.value.split(",")
            if part.strip()
        }

    def sort_key(self) -> str:
        if self.name == "RRULE":
            parts = sorted(
                part.strip().upper() for part in self.value.split(";") if part.strip()
            )
            value_key_ = ";".join(parts)
        else:
            value_key_ = ",".join(
                sorted(self._instant_key(part) for part in self.value.split(","))
            )
        return json.dumps([self.name, value_key_, sorted(self.params)])


@dataclass(frozen=True)
class EventTime:
    """A DTSTART/DTEND/RECURRENCE-ID value."""

    date_value: date | None = None
    datetime_value: datetime | None = None
    tzid: str | None = None

    def key(self) -> str:
        if self.date_value is not None:
            return "D:" + self.date_value.strftime("%Y%m%d")
        if self.datetime_value is None:
            return "-"
        dt = self.datetime_value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.strftime("%Y%m%dT%H%M%S")
        return f"T:{utc_stamp(dt)}:{local}:{self.tzid or ''}"


@dataclass(frozen=True)
class EventComponent:
    """One VEVENT: a single event, a recurring master, or an exception."""

    start: EventTime
    end: EventTime | None = None
    summary: str = ""
    description: str = ""
    location: str = ""
    status: str = "CONFIRMED"
    transparency: str = "OPAQUE"
    rrule: RecurrenceLine | None = None
    exdates: tuple[RecurrenceLine, ...] = ()
    rdates: tuple[RecurrenceLine, ...] = ()
    recurrence_id: date | datetime | None = None
    recurrence_id_tzid: str | None = None
    last_modified: datetime | None = None

    @property
    def all_day(self) -> bool:
        return self.start.date_value is not None

    def sort_key(self) -> str:
        payload = {
            "summary": self.summary,
            "description": self.description,
            "location": self.location,
            "start": self.start.key(),
            "end": self.end.key() if self.end is not None else "-",
            "status": self.status.upper(),
            "transp": self.transparency.upper(),
            "rrule": self.rrule.sort_key() if self.rrule is not None else "",
            "exdates": sorted(line.sort_key() for line in self.exdates),
            "rdates": sorted(line.sort_key() for line in self.rdates),
            "recur_id": value_key(self.recurrence_id),
        }
        return json.dumps(payload, sort_keys=True)


@dataclass(frozen=True)
class EventGroup:
    """A master VEVENT plus its recurrence exceptions, stored as one unit.

    CalDAV stores a recurring event and its modified instances in a single
    iCalendar resource, so this is the natural unit of synchronization.
    """

    uid: str
    master: EventComponent
    overrides: tuple[EventComponent, ...] = ()

    @property
    def last_modified(self) -> datetime | None:
        stamps = [
            stamp
            for stamp in (self.master.last_modified, *(o.last_modified for o in self.overrides))
            if stamp is not None
        ]
        if not stamps:
            return None
        aware = [s if s.tzinfo is not None else s.replace(tzinfo=timezone.utc) for s in stamps]
        return max(aware)

    def sorted_overrides(self) -> tuple[EventComponent, ...]:
        return tuple(sorted(self.overrides, key=lambda o: value_key(o.recurrence_id)))

    @property
    def is_recurring(self) -> bool:
        return self.master.rrule is not None or bool(self.overrides)

    def content_hash(self) -> str:
        payload = {
            "uid": self.uid,
            "master": self.master.sort_key(),
            "overrides": [override.sort_key() for override in self.sorted_overrides()],
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
