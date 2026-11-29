from __future__ import annotations

from calendar_sync.converter import google_events_to_group, group_to_ics, ics_to_groups

TIMED_MASTER = {
    "id": "m1",
    "iCalUID": "m1@google.com",
    "status": "confirmed",
    "summary": "Standup",
    "description": "Notes, with; punctuation",
    "location": "HQ",
    "start": {"dateTime": "2026-11-02T09:00:00+01:00", "timeZone": "Europe/Berlin"},
    "end": {"dateTime": "2026-11-02T09:30:00+01:00", "timeZone": "Europe/Berlin"},
    "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO,WE"],
    "updated": "2026-11-01T10:00:00Z",
}

TIMED_EXCEPTION = {
    "id": "m1_20261116T080000Z",
    "iCalUID": "m1@google.com",
    "recurringEventId": "m1",
    "status": "confirmed",
    "summary": "Standup moved",
    "start": {"dateTime": "2026-11-16T10:00:00+01:00", "timeZone": "Europe/Berlin"},
    "end": {"dateTime": "2026-11-16T10:30:00+01:00", "timeZone": "Europe/Berlin"},
    "originalStartTime": {
        "dateTime": "2026-11-16T09:00:00+01:00",
        "timeZone": "Europe/Berlin",
    },
    "updated": "2026-11-02T10:00:00Z",
}

CANCELLED_EXCEPTION = {
    "id": "m1_20261109T080000Z",
    "iCalUID": "m1@google.com",
    "recurringEventId": "m1",
    "status": "cancelled",
    "originalStartTime": {
        "dateTime": "2026-11-09T09:00:00+01:00",
        "timeZone": "Europe/Berlin",
    },
    "updated": "2026-11-02T10:00:00Z",
}


def test_recurring_group_round_trips_through_ics_with_equal_hash():
    group = google_events_to_group(
        "m1@google.com", [TIMED_MASTER, TIMED_EXCEPTION, CANCELLED_EXCEPTION]
    )
    assert group is not None
    assert len(group.overrides) == 1
    parsed = ics_to_groups(group_to_ics(group))
    assert len(parsed) == 1
    assert parsed[0].content_hash() == group.content_hash()


def test_cancelled_google_instance_becomes_exdate():
    group = google_events_to_group(
        "m1@google.com", [TIMED_MASTER, CANCELLED_EXCEPTION]
    )
    assert group is not None
    assert group.overrides == ()
    excluded = {key for line in group.master.exdates for key in line.instant_keys()}
    assert "T:20261109T080000Z" in excluded


def test_cancelled_ical_override_becomes_exdate_not_override():
    ics = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:c1@example.com\r\n"
        "DTSTAMP:20261101T000000Z\r\n"
        "DTSTART;TZID=Europe/Berlin:20261102T090000\r\n"
        "DTEND;TZID=Europe/Berlin:20261102T093000\r\n"
        "SUMMARY:Series\r\n"
        "STATUS:CONFIRMED\r\n"
        "RRULE:FREQ=WEEKLY\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:c1@example.com\r\n"
        "DTSTAMP:20261101T000000Z\r\n"
        "DTSTART;TZID=Europe/Berlin:20261109T090000\r\n"
        "DTEND;TZID=Europe/Berlin:20261109T093000\r\n"
        "SUMMARY:Series\r\n"
        "STATUS:CANCELLED\r\n"
        "RECURRENCE-ID;TZID=Europe/Berlin:20261109T090000\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    group = ics_to_groups(ics)[0]
    assert group.overrides == ()
    excluded = {key for line in group.master.exdates for key in line.instant_keys()}
    assert "T:20261109T080000Z" in excluded


def test_cancelled_all_day_instance_becomes_date_exdate():
    master = {
        "id": "ad",
        "iCalUID": "ad@google.com",
        "status": "confirmed",
        "summary": "Daily reminder",
        "start": {"date": "2026-12-20"},
        "end": {"date": "2026-12-21"},
        "recurrence": ["RRULE:FREQ=DAILY;COUNT=10"],
        "updated": "2026-11-01T10:00:00Z",
    }
    cancelled = {
        "id": "ad_20261225",
        "iCalUID": "ad@google.com",
        "recurringEventId": "ad",
        "status": "cancelled",
        "originalStartTime": {"date": "2026-12-25"},
        "updated": "2026-11-02T10:00:00Z",
    }
    group = google_events_to_group("ad@google.com", [master, cancelled])
    assert group is not None
    excluded = {key for line in group.master.exdates for key in line.instant_keys()}
    assert "D:20261225" in excluded
    parsed = ics_to_groups(group_to_ics(group))[0]
    assert parsed.content_hash() == group.content_hash()


def test_cancelled_master_is_treated_as_deleted():
    cancelled_master = dict(TIMED_MASTER, status="cancelled")
    assert google_events_to_group("m1@google.com", [cancelled_master]) is None


def test_cancelled_master_in_ics_is_ignored():
    ics = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:dead@example.com\r\n"
        "DTSTAMP:20261101T000000Z\r\n"
        "DTSTART;TZID=Europe/Berlin:20261102T090000\r\n"
        "SUMMARY:Cancelled event\r\n"
        "STATUS:CANCELLED\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    assert ics_to_groups(ics) == []
