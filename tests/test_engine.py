from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from calendar_sync.converter import group_to_ics, ics_to_groups
from calendar_sync.engine import SyncEngine, SyncError
from calendar_sync.models import EventComponent, EventGroup, EventTime
from calendar_sync.store import Store

from fakes import FakeGoogleCalendar, FakeSynologyCalendar

BERLIN = ZoneInfo("Europe/Berlin")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def timed_google_event(
    uid: str,
    summary: str,
    *,
    start: str = "2026-12-01T09:00:00+01:00",
    end: str = "2026-12-01T10:00:00+01:00",
    tzid: str = "Europe/Berlin",
    **extra,
) -> dict:
    event = {
        "iCalUID": uid,
        "summary": summary,
        "start": {"dateTime": start, "timeZone": tzid},
        "end": {"dateTime": end, "timeZone": tzid},
    }
    event.update(extra)
    return event


def all_day_google_event(uid: str, summary: str, day: str = "2026-12-24") -> dict:
    start = date.fromisoformat(day)
    return {
        "iCalUID": uid,
        "summary": summary,
        "start": {"date": start.isoformat()},
        "end": {"date": (start + timedelta(days=1)).isoformat()},
    }


def synology_ics(uid: str, summary: str, *, start: datetime | None = None) -> str:
    start = start or datetime(2026, 12, 2, 14, 0, tzinfo=BERLIN)
    group = EventGroup(
        uid=uid,
        master=EventComponent(
            start=EventTime(datetime_value=start, tzid="Europe/Berlin"),
            end=EventTime(
                datetime_value=start + timedelta(hours=1), tzid="Europe/Berlin"
            ),
            summary=summary,
        ),
    )
    return group_to_ics(group)


def rewrite_synology(fake: FakeSynologyCalendar, uid: str, *, summary: str) -> None:
    href, group = fake.group_for_uid(uid)
    assert href is not None and group is not None
    master = replace(group.master, summary=summary)
    fake.update_event(href, group_to_ics(replace(group, master=master)))


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    google = FakeGoogleCalendar()
    synology = FakeSynologyCalendar()
    try:
        yield google, synology, store
    finally:
        store.close()


def run(env, *, dry_run: bool = False, full: bool = False):
    google, synology, store = env
    engine = SyncEngine(google, synology, store, dry_run=dry_run)
    return engine.run(full=full)


def google_id_for(google: FakeGoogleCalendar, uid: str) -> str:
    live = google.live_by_uid(uid)
    assert len(live) == 1, f"expected one live Google event for {uid}, got {live}"
    return live[0]["id"]


# ---------------------------------------------------------------------------
# copying
# ---------------------------------------------------------------------------

def test_initial_copy_both_directions_and_idempotence(env):
    google, synology, _ = env
    google.add(timed_google_event("g1@google.com", "Google meeting"))
    synology.seed(synology_ics("s1@synology.org", "Synology meeting"))

    stats = run(env)
    assert stats.created_synology == 1
    assert stats.created_google == 1

    _, group = synology.group_for_uid("g1@google.com")
    assert group is not None and group.master.summary == "Google meeting"
    live = google.live_by_uid("s1@synology.org")
    assert len(live) == 1 and live[0]["summary"] == "Synology meeting"
    assert live[0]["start"]["timeZone"] == "Europe/Berlin"

    second = run(env)
    assert second.changes == 0


def test_edits_propagate_both_ways(env):
    google, synology, _ = env
    google.add(timed_google_event("g1@google.com", "Google meeting"))
    run(env)

    google.update(google_id_for(google, "g1@google.com"), summary="Google edited")
    stats = run(env)
    assert stats.updated_synology == 1
    _, group = synology.group_for_uid("g1@google.com")
    assert group.master.summary == "Google edited"

    rewrite_synology(synology, "g1@google.com", summary="Synology edited")
    stats = run(env)
    assert stats.updated_google == 1
    assert google.live_by_uid("g1@google.com")[0]["summary"] == "Synology edited"

    assert run(env).changes == 0


def test_clearing_fields_on_synology_clears_them_on_google(env):
    google, synology, _ = env
    google.add(
        timed_google_event(
            "g1@google.com",
            "With details",
            description="Bring the slides",
            location="Room 1",
        )
    )
    run(env)

    href, group = synology.group_for_uid("g1@google.com")
    master = replace(group.master, description="", location="")
    synology.update_event(href, group_to_ics(replace(group, master=master)))

    stats = run(env)
    assert stats.updated_google == 1
    event = google.live_by_uid("g1@google.com")[0]
    assert event.get("description", "") == ""
    assert event.get("location", "") == ""
    assert run(env).changes == 0


def test_synology_created_event_round_trips_to_google_without_duplicates(env):
    google, synology, _ = env
    synology.seed(synology_ics("s1@synology.org", "Created on the NAS"))
    stats = run(env)
    assert stats.created_google == 1
    assert len(google.by_uid("s1@synology.org")) == 1
    assert run(env).changes == 0
    assert len(google.by_uid("s1@synology.org")) == 1


# ---------------------------------------------------------------------------
# deletions
# ---------------------------------------------------------------------------

def test_google_deletion_propagates_even_without_icaluid_in_tombstone(env):
    google, synology, _ = env
    google.add(timed_google_event("g1@google.com", "Doomed"))
    run(env)

    google.omit_icaluid_in_tombstones = True
    google.delete_event(google_id_for(google, "g1@google.com"))
    stats = run(env)
    assert stats.deleted_synology == 1
    href, _ = synology.group_for_uid("g1@google.com")
    assert href is None
    assert run(env).changes == 0


def test_synology_deletion_propagates(env):
    google, synology, _ = env
    google.add(timed_google_event("g1@google.com", "Doomed"))
    run(env)

    href, _ = synology.group_for_uid("g1@google.com")
    synology.delete_event(href)
    stats = run(env)
    assert stats.deleted_google == 1
    assert google.live_by_uid("g1@google.com") == []
    assert run(env).changes == 0


def test_synology_href_move_is_not_mistaken_for_a_deletion(env):
    google, synology, store = env
    google.add(timed_google_event("g1@google.com", "Movable"))
    run(env)

    # Simulate a CalDAV resource being recreated at a new URL: the old href
    # disappears from the delta and the same UID appears at a new one.
    old_href, _ = synology.group_for_uid("g1@google.com")
    ics_data = synology.resources[old_href]
    synology.delete_event(old_href)
    new_href = synology.seed(ics_data)

    stats = run(env)
    assert stats.deleted_google == 0
    assert stats.created_google == 0
    assert len(google.live_by_uid("g1@google.com")) == 1
    assert store.load_rows()["g1@google.com"].synology_href == new_href

    # Tracking followed the move, so a later real deletion is propagated.
    synology.delete_event(new_href)
    stats = run(env)
    assert stats.deleted_google == 1
    assert google.live_by_uid("g1@google.com") == []


def test_deletion_wins_over_concurrent_edit(env):
    google, synology, _ = env
    google.add(timed_google_event("g1@google.com", "Original"))
    run(env)

    rewrite_synology(synology, "g1@google.com", summary="Edited on the NAS")
    google.delete_event(google_id_for(google, "g1@google.com"))
    stats = run(env)
    assert stats.deleted_synology == 1
    href, _ = synology.group_for_uid("g1@google.com")
    assert href is None


def test_deletion_wins_when_synology_deletes_and_google_edits(env):
    google, synology, _ = env
    google.add(timed_google_event("g1@google.com", "Original"))
    run(env)

    google.update(google_id_for(google, "g1@google.com"), summary="Edited on Google")
    href, _ = synology.group_for_uid("g1@google.com")
    synology.delete_event(href)
    stats = run(env)
    assert stats.deleted_google == 1
    assert google.live_by_uid("g1@google.com") == []


# ---------------------------------------------------------------------------
# conflicts
# ---------------------------------------------------------------------------

def test_conflict_google_newer_wins(env):
    google, synology, _ = env
    google.add(timed_google_event("g1@google.com", "Original"))
    run(env)

    google.update(
        google_id_for(google, "g1@google.com"),
        summary="Google version",
        updated="2099-01-01T00:00:00Z",
    )
    rewrite_synology(synology, "g1@google.com", summary="Synology version")
    stats = run(env)
    assert stats.conflicts == 1
    _, group = synology.group_for_uid("g1@google.com")
    assert group.master.summary == "Google version"


def test_conflict_synology_newer_wins(env):
    google, synology, _ = env
    google.add(timed_google_event("g1@google.com", "Original"))
    run(env)

    google.update(
        google_id_for(google, "g1@google.com"),
        summary="Google version",
        updated="2000-01-01T00:00:00Z",
    )
    rewrite_synology(synology, "g1@google.com", summary="Synology version")
    stats = run(env)
    assert stats.conflicts == 1
    assert google.live_by_uid("g1@google.com")[0]["summary"] == "Synology version"


# ---------------------------------------------------------------------------
# recurrence
# ---------------------------------------------------------------------------

def test_recurring_series_with_exception_syncs_both_ways(env):
    google, synology, _ = env
    master = google.add(
        timed_google_event(
            "r1@google.com",
            "Weekly sync",
            recurrence=["RRULE:FREQ=WEEKLY;BYDAY=TU"],
        )
    )
    override = google.add(
        timed_google_event(
            "r1@google.com",
            "Weekly sync (moved)",
            start="2026-12-08T11:00:00+01:00",
            end="2026-12-08T11:30:00+01:00",
            recurringEventId=master["id"],
            originalStartTime={
                "dateTime": "2026-12-08T09:00:00+01:00",
                "timeZone": "Europe/Berlin",
            },
        )
    )

    stats = run(env)
    assert stats.created_synology == 1
    _, group = synology.group_for_uid("r1@google.com")
    assert group.master.rrule is not None
    assert len(group.overrides) == 1
    assert group.overrides[0].summary == "Weekly sync (moved)"
    assert run(env).changes == 0

    google.update(override["id"], summary="Weekly sync (moved again)")
    stats = run(env)
    assert stats.updated_synology == 1
    _, group = synology.group_for_uid("r1@google.com")
    assert group.overrides[0].summary == "Weekly sync (moved again)"

    google.delete_instance(
        master["id"],
        {"dateTime": "2026-12-15T09:00:00+01:00", "timeZone": "Europe/Berlin"},
    )
    stats = run(env)
    assert stats.updated_synology == 1
    _, group = synology.group_for_uid("r1@google.com")
    excluded = {key for line in group.master.exdates for key in line.instant_keys()}
    assert "T:20261215T080000Z" in excluded
    assert len(group.overrides) == 1
    assert run(env).changes == 0


def test_synology_exception_edits_reach_google(env):
    google, synology, _ = env
    google.add(
        timed_google_event(
            "r1@google.com", "Daily", recurrence=["RRULE:FREQ=DAILY;COUNT=5"]
        )
    )
    run(env)

    href, group = synology.group_for_uid("r1@google.com")
    edited_override = EventComponent(
        start=EventTime(
            datetime_value=datetime(2026, 12, 2, 16, 0, tzinfo=BERLIN),
            tzid="Europe/Berlin",
        ),
        end=EventTime(
            datetime_value=datetime(2026, 12, 2, 17, 0, tzinfo=BERLIN),
            tzid="Europe/Berlin",
        ),
        summary="Moved on the NAS",
        recurrence_id=datetime(2026, 12, 2, 9, 0, tzinfo=BERLIN),
        recurrence_id_tzid="Europe/Berlin",
    )
    new_group = EventGroup(uid=group.uid, master=group.master, overrides=(edited_override,))
    synology.update_event(href, group_to_ics(new_group))

    stats = run(env)
    assert stats.updated_google == 1
    exceptions = [
        event
        for event in google.live_by_uid("r1@google.com")
        if event.get("recurringEventId")
    ]
    assert len(exceptions) == 1
    assert exceptions[0]["summary"] == "Moved on the NAS"


# ---------------------------------------------------------------------------
# value fidelity
# ---------------------------------------------------------------------------

def test_all_day_and_timezone_fidelity(env):
    google, synology, _ = env
    google.add(all_day_google_event("ad1@google.com", "Holiday"))
    google.add(
        timed_google_event(
            "tz1@google.com",
            "Berlin call",
            start="2026-12-03T15:00:00+01:00",
            end="2026-12-03T15:30:00+01:00",
        )
    )
    stats = run(env)
    assert stats.created_synology == 2

    href, group = synology.group_for_uid("ad1@google.com")
    assert "DTSTART;VALUE=DATE:20261224" in synology.resources[href]
    assert group.master.start.date_value == date(2026, 12, 24)

    href, group = synology.group_for_uid("tz1@google.com")
    assert "TZID=Europe/Berlin" in synology.resources[href]
    assert group.master.start.tzid == "Europe/Berlin"

    assert run(env).changes == 0


# ---------------------------------------------------------------------------
# failure handling and dry run
# ---------------------------------------------------------------------------

def test_failed_run_commits_nothing(env):
    google, synology, store = env
    google.add(timed_google_event("g1@google.com", "Important"))
    synology.fail_creates = 1

    with pytest.raises(SyncError):
        run(env)
    assert store.load_rows() == {}
    assert store.get_tokens() == {"google": None, "synology": None}

    stats = run(env)
    assert stats.created_synology == 1
    assert len(synology.resources) == 1
    assert run(env).changes == 0


def test_crash_after_create_is_recovered_without_duplicates(env):
    google, synology, store = env
    google.add(timed_google_event("g1@google.com", "Important"))
    synology.raise_after_create = True

    with pytest.raises(SyncError):
        run(env)
    assert len(synology.resources) == 1
    assert store.load_rows() == {}

    stats = run(env)
    assert stats.created_synology == 0
    assert stats.adopted >= 1
    assert len(synology.resources) == 1
    assert len(google.by_uid("g1@google.com")) == 1
    assert run(env).changes == 0


def test_dry_run_writes_nothing(env):
    google, synology, store = env
    google.add(timed_google_event("g1@google.com", "Google event"))
    synology.seed(synology_ics("s1@synology.org", "Synology event"))
    google_count = len(google.events)
    synology_count = len(synology.resources)

    stats = run(env, dry_run=True)
    assert stats.created_synology == 1
    assert stats.created_google == 1
    assert len(google.events) == google_count
    assert len(synology.resources) == synology_count
    assert store.load_rows() == {}
    assert store.get_tokens() == {"google": None, "synology": None}

    real = run(env)
    assert real.created_synology == 1
    assert real.created_google == 1
