"""Focused tests for the CalDAV client's delta/fallback semantics."""

from __future__ import annotations

from calendar_sync.synology_client import SynologyCalendarClient

ICS = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"


class FakeURL:
    def __init__(self, value: str):
        self._value = value

    def canonical(self) -> "FakeURL":
        return self

    def __str__(self) -> str:
        return self._value


class FakeObject:
    def __init__(self, href: str, data: str | None = None, loaded_data: str | None = None):
        self.url = FakeURL(href)
        self._data = data
        self.etag = '"etag"'
        self.loaded_data = loaded_data

    @property
    def data(self) -> str | None:
        return self._data

    def load(self) -> None:
        self._data = self.loaded_data


class FakeCollection:
    def __init__(self, objects=(), deleted_urls=(), sync_token=None):
        self.objects = list(objects)
        self.deleted_urls = list(deleted_urls)
        self.sync_token = sync_token


class FakeCalendar:
    def __init__(self, collection: FakeCollection, events=()):
        self.collection = collection
        self.events = list(events)
        self.seen_tokens: list[tuple] = []
        self.get_events_calls = 0

    def get_objects_by_sync_token(self, token, load_objects: bool = False):
        self.seen_tokens.append((token, load_objects))
        return self.collection

    def get_events(self):
        self.get_events_calls += 1
        return list(self.events)


def make_client(calendar: FakeCalendar) -> SynologyCalendarClient:
    return SynologyCalendarClient(calendar)


def test_fallback_unchanged_fingerprint_is_a_noop_delta():
    calendar = FakeCalendar(FakeCollection(objects=[], sync_token="fake-abc"))
    delta = make_client(calendar).fetch_changes("fake-abc")
    assert delta.full is False
    assert delta.events == []
    assert delta.deleted_hrefs == set()
    assert delta.sync_token == "fake-abc"


def test_fallback_changed_fingerprint_is_a_full_listing():
    calendar = FakeCalendar(
        FakeCollection(objects=[FakeObject("/cal/1.ics", data=ICS)], sync_token="fake-def")
    )
    delta = make_client(calendar).fetch_changes("fake-abc")
    assert delta.full is True
    assert [(event.href, event.data) for event in delta.events] == [("/cal/1.ics", ICS)]
    assert delta.sync_token == "fake-def"


def test_first_sync_fetches_missing_payloads_in_one_listing():
    objects = [FakeObject("/cal/1.ics", data=None)]
    full_listing = [FakeObject("/cal/1.ics", data=ICS)]
    calendar = FakeCalendar(
        FakeCollection(objects=objects, sync_token="fake-xyz"), events=full_listing
    )
    delta = make_client(calendar).fetch_changes(None)
    assert delta.full is True
    assert calendar.get_events_calls == 1
    assert [event.data for event in delta.events] == [ICS]


def test_real_token_delta_reports_deletions_and_loads_objects():
    obj = FakeObject("/cal/2.ics", data=None, loaded_data=ICS)
    calendar = FakeCalendar(
        FakeCollection(
            objects=[obj],
            deleted_urls=[FakeURL("/cal/gone.ics")],
            sync_token="http://token-2",
        )
    )
    delta = make_client(calendar).fetch_changes("http://token-1")
    assert delta.full is False
    assert delta.deleted_hrefs == {"/cal/gone.ics"}
    assert [(event.href, event.data) for event in delta.events] == [("/cal/2.ics", ICS)]


def test_real_token_with_no_changes_is_an_empty_delta():
    calendar = FakeCalendar(FakeCollection(objects=[], sync_token="http://token-2"))
    delta = make_client(calendar).fetch_changes("http://token-1")
    assert delta.full is False
    assert delta.events == []
    assert delta.deleted_hrefs == set()
    assert delta.sync_token == "http://token-2"
