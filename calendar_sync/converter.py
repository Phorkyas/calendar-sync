"""Conversion between Google Calendar API v3 events, iCalendar, and the
normalized model in :mod:`calendar_sync.models`."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import icalendar

from .models import (
    EventComponent,
    EventGroup,
    EventTime,
    RecurrenceLine,
    value_key,
)

log = logging.getLogger(__name__)

GOOGLE_TO_ICAL_STATUS = {
    "confirmed": "CONFIRMED",
    "tentative": "TENTATIVE",
    "cancelled": "CANCELLED",
}
ICAL_TO_GOOGLE_STATUS = {value: key for key, value in GOOGLE_TO_ICAL_STATUS.items()}


# ---------------------------------------------------------------------------
# Google -> normalized model
# ---------------------------------------------------------------------------

def parse_google_datetime(value: dict | None) -> EventTime | None:
    """Parse a Google ``start``/``end``/``originalStartTime`` object."""
    if not value:
        return None
    if "date" in value:
        return EventTime(date_value=date.fromisoformat(value["date"]))
    raw = value.get("dateTime")
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    tzid = value.get("timeZone")
    if tzid:
        try:
            dt = dt.astimezone(ZoneInfo(tzid))
        except Exception:  # unknown timezone: keep the parsed offset
            log.debug("Unknown timezone %r in Google event; keeping %s", tzid, dt.tzinfo)
    else:
        tzid = getattr(dt.tzinfo, "key", None)
    return EventTime(datetime_value=dt, tzid=tzid)


def parse_recurrence_line(raw: str) -> RecurrenceLine | None:
    """Parse a Google ``recurrence`` entry (an iCalendar property line)."""
    head, sep, value = raw.strip().partition(":")
    if not sep:
        return None
    bits = head.split(";")
    name = bits[0].strip().upper()
    params = []
    for bit in bits[1:]:
        if "=" in bit:
            key, _, val = bit.partition("=")
            params.append((key.strip().upper(), val.strip()))
    return RecurrenceLine(name=name, value=value.strip(), params=tuple(sorted(params)))


def google_event_to_component(event: dict) -> EventComponent:
    start = parse_google_datetime(event.get("start"))
    if start is None:
        raise ValueError(f"Google event {event.get('id')!r} has no start time")
    end = parse_google_datetime(event.get("end"))

    rrule = None
    exdates: list[RecurrenceLine] = []
    rdates: list[RecurrenceLine] = []
    for raw in event.get("recurrence") or []:
        line = parse_recurrence_line(raw)
        if line is None:
            continue
        if line.name == "RRULE" and rrule is None:
            rrule = line
        elif line.name == "EXDATE":
            exdates.append(line)
        elif line.name == "RDATE":
            rdates.append(line)

    recurrence_id = None
    recurrence_id_tzid = None
    if event.get("originalStartTime"):
        original = parse_google_datetime(event["originalStartTime"])
        if original is not None:
            recurrence_id = (
                original.date_value
                if original.date_value is not None
                else original.datetime_value
            )
            recurrence_id_tzid = original.tzid

    last_modified = None
    if event.get("updated"):
        try:
            last_modified = datetime.fromisoformat(event["updated"].replace("Z", "+00:00"))
        except ValueError:
            pass

    return EventComponent(
        start=start,
        end=end,
        summary=event.get("summary") or "",
        description=event.get("description") or "",
        location=event.get("location") or "",
        status=GOOGLE_TO_ICAL_STATUS.get(event.get("status") or "confirmed", "CONFIRMED"),
        transparency="TRANSPARENT" if event.get("transparency") == "transparent" else "OPAQUE",
        rrule=rrule,
        exdates=tuple(exdates),
        rdates=tuple(rdates),
        recurrence_id=recurrence_id,
        recurrence_id_tzid=recurrence_id_tzid,
        last_modified=last_modified,
    )


def select_google_master(events: list[dict]) -> dict | None:
    """Return the master event of a group (the one without ``recurringEventId``).

    Prefers a live master over a cancelled tombstone.
    """
    master: dict | None = None
    for event in events:
        if event.get("recurringEventId"):
            continue
        if master is None or (
            master.get("status") == "cancelled" and event.get("status") != "cancelled"
        ):
            master = event
    return master


def _exdate_for(original: EventTime) -> RecurrenceLine:
    """An EXDATE matching a recurrence instance start."""
    if original.date_value is not None:
        return RecurrenceLine(
            "EXDATE", original.date_value.strftime("%Y%m%d"), (("VALUE", "DATE"),)
        )
    dt = original.datetime_value
    if dt is None:
        raise ValueError("recurrence instance start without a value")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if original.tzid:
        try:
            local = dt.astimezone(ZoneInfo(original.tzid))
            return RecurrenceLine(
                "EXDATE", local.strftime("%Y%m%dT%H%M%S"), (("TZID", original.tzid),)
            )
        except Exception:
            pass
    return RecurrenceLine("EXDATE", dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))


def _merge_exdates(
    existing: tuple[RecurrenceLine, ...], extra: list[RecurrenceLine]
) -> tuple[RecurrenceLine, ...]:
    """Add EXDATE lines that exclude an instance not already excluded."""
    lines = list(existing)
    seen: set[str] = set()
    for line in lines:
        seen |= line.instant_keys()
    for line in extra:
        keys = line.instant_keys()
        if keys and keys <= seen:
            continue
        lines.append(line)
        seen |= keys
    return tuple(lines)


def google_events_to_group(uid: str, events: list[dict]) -> EventGroup | None:
    """Build a group from all Google events sharing one iCalUID.

    Returns ``None`` when the series/event was deleted (the master is
    cancelled) or when no master is present.

    Google marks a deleted recurrence instance with a *cancelled exception*;
    iCalendar represents the same thing with an EXDATE on the master. Those
    exceptions are converted to EXDATEs here so both sides stay equivalent.
    """
    master_event = select_google_master(events)
    overrides: list[EventComponent] = []
    excluded: list[RecurrenceLine] = []
    for event in events:
        if not event.get("recurringEventId"):
            continue
        if event.get("status") == "cancelled":
            original = parse_google_datetime(event.get("originalStartTime"))
            if original is not None:
                excluded.append(_exdate_for(original))
            continue
        overrides.append(google_event_to_component(event))
    if master_event is None or master_event.get("status") == "cancelled":
        return None
    master = google_event_to_component(master_event)
    if excluded:
        master = replace(master, exdates=_merge_exdates(master.exdates, excluded))
    overrides.sort(key=lambda override: value_key(override.recurrence_id))
    return EventGroup(uid=uid, master=master, overrides=tuple(overrides))


def google_override_key(event: dict) -> str:
    """Normalized key for a Google exception's ``originalStartTime``."""
    original = parse_google_datetime(event.get("originalStartTime"))
    if original is None:
        return "-"
    return value_key(
        original.date_value if original.date_value is not None else original.datetime_value
    )


# ---------------------------------------------------------------------------
# normalized model -> Google
# ---------------------------------------------------------------------------

def _google_time(value: EventTime) -> dict:
    if value.date_value is not None:
        return {"date": value.date_value.isoformat()}
    dt = value.datetime_value
    if dt is None:
        raise ValueError("EventTime without a date or datetime")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    tzid = value.tzid or getattr(dt.tzinfo, "key", None) or "UTC"
    if value.tzid:
        try:
            dt = dt.astimezone(ZoneInfo(value.tzid))
        except Exception:
            pass
    return {"dateTime": dt.isoformat(), "timeZone": tzid}


def _default_end(start: EventTime) -> EventTime:
    if start.date_value is not None:
        return EventTime(date_value=start.date_value + timedelta(days=1))
    dt = start.datetime_value
    if dt is None:
        return EventTime(date_value=date.today() + timedelta(days=1))
    return EventTime(datetime_value=dt + timedelta(hours=1), tzid=start.tzid)


def component_to_google_body(
    component: EventComponent,
    uid: str,
    *,
    include_original_start: bool = False,
) -> dict:
    """Render a component as a Google Calendar API Event resource body."""
    body: dict = {
        "summary": component.summary,
        "start": _google_time(component.start),
        "end": _google_time(
            component.end if component.end is not None else _default_end(component.start)
        ),
        "status": ICAL_TO_GOOGLE_STATUS.get(component.status.upper(), "confirmed"),
        "transparency": (
            "transparent" if component.transparency.upper() == "TRANSPARENT" else "opaque"
        ),
    }
    # Always include these, even when empty: Google patches are partial, so an
    # omitted field would keep its old value instead of being cleared.
    body["description"] = component.description
    body["location"] = component.location

    recurrence = []
    if component.rrule is not None:
        recurrence.append(component.rrule.to_ical_line())
    recurrence.extend(line.to_ical_line() for line in component.exdates)
    recurrence.extend(line.to_ical_line() for line in component.rdates)
    if recurrence:
        body["recurrence"] = recurrence

    if include_original_start and component.recurrence_id is not None:
        if isinstance(component.recurrence_id, datetime):
            original = EventTime(
                datetime_value=component.recurrence_id, tzid=component.recurrence_id_tzid
            )
        else:
            original = EventTime(date_value=component.recurrence_id)
        body["originalStartTime"] = _google_time(original)
    return body


def group_to_google_payloads(group: EventGroup) -> tuple[dict, list[dict]]:
    """Render a group as a Google master body plus exception bodies."""
    master = component_to_google_body(group.master, group.uid)
    # Google's import endpoint drops events that have neither summary nor
    # description; give such events a marker so they are not silently lost.
    if not master.get("summary") and not master.get("description"):
        master["summary"] = "(untitled)"
    overrides = [
        component_to_google_body(override, group.uid, include_original_start=True)
        for override in group.sorted_overrides()
    ]
    return master, overrides


# ---------------------------------------------------------------------------
# normalized model -> iCalendar
# ---------------------------------------------------------------------------

def _escape_text(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _fold_line(line: str) -> str:
    """Fold a content line at 75 characters (RFC 5545 section 3.1)."""
    if len(line) <= 75:
        return line
    folded = [line[:75]]
    rest = line[75:]
    while rest:
        folded.append(" " + rest[:74])
        rest = rest[74:]
    return "\r\n".join(folded)


def _ics_datetime_line(name: str, value: EventTime) -> str:
    if value.date_value is not None:
        return f"{name};VALUE=DATE:{value.date_value.strftime('%Y%m%d')}"
    dt = value.datetime_value
    if dt is None:
        raise ValueError("EventTime without a date or datetime")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if value.tzid:
        try:
            local = dt.astimezone(ZoneInfo(value.tzid))
        except Exception:
            local = dt
        return f"{name};TZID={value.tzid}:{local.strftime('%Y%m%dT%H%M%S')}"
    utc = dt.astimezone(timezone.utc)
    return f"{name}:{utc.strftime('%Y%m%dT%H%M%SZ')}"


def _component_lines(component: EventComponent, uid: str, stamp: str) -> list[str]:
    lines = ["BEGIN:VEVENT", f"UID:{_escape_text(uid)}", f"DTSTAMP:{stamp}"]
    lines.append(_ics_datetime_line("DTSTART", component.start))
    if component.end is not None:
        lines.append(_ics_datetime_line("DTEND", component.end))
    if component.summary:
        lines.append(f"SUMMARY:{_escape_text(component.summary)}")
    if component.description:
        lines.append(f"DESCRIPTION:{_escape_text(component.description)}")
    if component.location:
        lines.append(f"LOCATION:{_escape_text(component.location)}")
    lines.append(f"STATUS:{component.status.upper()}")
    if component.transparency.upper() == "TRANSPARENT":
        lines.append("TRANSP:TRANSPARENT")
    if component.rrule is not None:
        lines.append(component.rrule.to_ical_line())
    for line in component.exdates:
        lines.append(line.to_ical_line())
    for line in component.rdates:
        lines.append(line.to_ical_line())
    if component.recurrence_id is not None:
        if isinstance(component.recurrence_id, datetime):
            original = EventTime(
                datetime_value=component.recurrence_id, tzid=component.recurrence_id_tzid
            )
        else:
            original = EventTime(date_value=component.recurrence_id)
        lines.append(_ics_datetime_line("RECURRENCE-ID", original))
    lines.append("END:VEVENT")
    return lines


def group_to_ics(group: EventGroup) -> str:
    """Serialize a group into one iCalendar VCALENDAR resource."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//calendar-sync//EN", "CALSCALE:GREGORIAN"]
    lines.extend(_component_lines(group.master, group.uid, stamp))
    for override in group.sorted_overrides():
        lines.extend(_component_lines(override, group.uid, stamp))
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold_line(line) for line in lines) + "\r\n"


# ---------------------------------------------------------------------------
# iCalendar -> normalized model
# ---------------------------------------------------------------------------

def _prop_tzid(prop) -> str | None:
    params = getattr(prop, "params", None) or {}
    tzid = params.get("TZID")
    return str(tzid) if tzid else None


def _event_time(dt, tzid: str | None) -> EventTime:
    if isinstance(dt, datetime):
        return EventTime(datetime_value=dt, tzid=tzid or getattr(dt.tzinfo, "key", None))
    return EventTime(date_value=dt)


def _prop_text(prop) -> str:
    return str(prop) if prop is not None else ""


def _all_props(vevent, name: str) -> list:
    """All properties with the given name (handles duplicates)."""
    found = []
    for key, value in vevent.property_items():
        if key == name:
            found.extend(value if isinstance(value, list) else [value])
    return found


def _vrecur_value(prop) -> str:
    raw = prop.to_ical()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    return raw.strip()


def _dddl_line(name: str, prop) -> RecurrenceLine:
    params = getattr(prop, "params", None) or {}
    tzid = params.get("TZID")
    values: list[str] = []
    for item in getattr(prop, "dts", []):
        dt = item.dt
        if isinstance(dt, datetime):
            if tzid:
                if dt.tzinfo is None:
                    local = dt
                else:
                    try:
                        local = dt.astimezone(ZoneInfo(str(tzid)))
                    except Exception:
                        local = dt
                values.append(local.strftime("%Y%m%dT%H%M%S"))
            else:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                values.append(dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        else:
            values.append(dt.strftime("%Y%m%d"))
    out_params: list[tuple[str, str]] = []
    if tzid:
        out_params.append(("TZID", str(tzid)))
    if str(params.get("VALUE", "")).upper() == "DATE" or any(
        not isinstance(item.dt, datetime) for item in getattr(prop, "dts", [])
    ):
        out_params.append(("VALUE", "DATE"))
    return RecurrenceLine(name=name, value=",".join(values), params=tuple(sorted(out_params)))


def _vevent_to_component(vevent) -> tuple[str | None, EventComponent]:
    uid_prop = vevent.get("UID")
    uid = str(uid_prop) if uid_prop is not None else None

    start_prop = vevent.get("DTSTART")
    if isinstance(start_prop, list):
        start_prop = start_prop[0]
    if start_prop is None or not hasattr(start_prop, "dt"):
        raise ValueError("VEVENT without DTSTART")
    start = _event_time(start_prop.dt, _prop_tzid(start_prop))

    end = None
    end_prop = vevent.get("DTEND")
    if isinstance(end_prop, list):
        end_prop = end_prop[0]
    if end_prop is not None and hasattr(end_prop, "dt"):
        end = _event_time(end_prop.dt, _prop_tzid(end_prop))
    else:
        duration_prop = vevent.get("DURATION")
        duration = getattr(duration_prop, "dt", None) if duration_prop is not None else None
        if isinstance(duration, timedelta):
            if start.date_value is not None:
                end = EventTime(date_value=start.date_value + duration)
            elif start.datetime_value is not None:
                end = EventTime(
                    datetime_value=start.datetime_value + duration, tzid=start.tzid
                )

    rrule = None
    for prop in _all_props(vevent, "RRULE"):
        rrule = RecurrenceLine("RRULE", _vrecur_value(prop))
        break
    exdates = tuple(_dddl_line("EXDATE", prop) for prop in _all_props(vevent, "EXDATE"))
    rdates = tuple(_dddl_line("RDATE", prop) for prop in _all_props(vevent, "RDATE"))

    recurrence_id = None
    recurrence_id_tzid = None
    rec_prop = vevent.get("RECURRENCE-ID")
    if isinstance(rec_prop, list):
        rec_prop = rec_prop[0]
    if rec_prop is not None and hasattr(rec_prop, "dt"):
        recurrence_id = rec_prop.dt
        recurrence_id_tzid = _prop_tzid(rec_prop)

    last_modified = None
    for prop_name in ("LAST-MODIFIED", "DTSTAMP"):
        stamp = vevent.get(prop_name)
        if isinstance(stamp, list):
            stamp = stamp[0]
        value = getattr(stamp, "dt", None) if stamp is not None else None
        if isinstance(value, datetime):
            last_modified = (
                value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
            )
            break

    component = EventComponent(
        start=start,
        end=end,
        summary=_prop_text(vevent.get("SUMMARY")),
        description=_prop_text(vevent.get("DESCRIPTION")),
        location=_prop_text(vevent.get("LOCATION")),
        status=str(vevent.get("STATUS") or "CONFIRMED").upper(),
        transparency=str(vevent.get("TRANSP") or "OPAQUE").upper(),
        rrule=rrule,
        exdates=exdates,
        rdates=rdates,
        recurrence_id=recurrence_id,
        recurrence_id_tzid=recurrence_id_tzid,
        last_modified=last_modified,
    )
    return uid, component


def ics_to_groups(data: bytes | str) -> list[EventGroup]:
    """Parse an iCalendar resource into one or more event groups."""
    try:
        calendar = icalendar.Calendar.from_ical(data)
    except Exception as exc:
        log.warning("Skipping unparseable iCalendar object: %s", exc)
        return []

    by_uid: dict[str, list[EventComponent]] = {}
    for vevent in calendar.walk("VEVENT"):
        try:
            uid, component = _vevent_to_component(vevent)
        except Exception as exc:
            log.warning("Skipping VEVENT: %s", exc)
            continue
        if not uid:
            log.warning("Skipping VEVENT without a UID")
            continue
        by_uid.setdefault(uid, []).append(component)

    groups = []
    for uid, components in by_uid.items():
        masters = [c for c in components if c.recurrence_id is None]
        overrides = [c for c in components if c.recurrence_id is not None]
        if not masters:
            log.warning("iCalendar object for UID %s has no master VEVENT; ignored", uid)
            continue
        if len(masters) > 1:
            log.warning(
                "iCalendar object for UID %s has multiple master VEVENTs; using the first", uid
            )
        master = masters[0]
        if master.status.upper() == "CANCELLED":
            log.debug("iCalendar event %s is cancelled; treated as deleted", uid)
            continue
        # A CANCELLED override means "this instance is deleted" in iCalendar;
        # normalize it to an EXDATE like Google does for deleted instances.
        active: list[EventComponent] = []
        excluded: list[RecurrenceLine] = []
        for override in overrides:
            if override.status.upper() == "CANCELLED":
                start = override.recurrence_id
                if isinstance(start, datetime):
                    original = EventTime(
                        datetime_value=start, tzid=override.recurrence_id_tzid
                    )
                else:
                    original = EventTime(date_value=start)
                excluded.append(_exdate_for(original))
            else:
                active.append(override)
        if excluded:
            master = replace(master, exdates=_merge_exdates(master.exdates, excluded))
        active.sort(key=lambda override: value_key(override.recurrence_id))
        groups.append(EventGroup(uid=uid, master=master, overrides=tuple(active)))
    return groups
