"""Focused tests for the CalDAV client's delta/fallback semantics."""

from __future__ import annotations

import types
from pathlib import Path

import caldav
import pytest

from calendar_sync.config import Config
from calendar_sync.synology_client import SynologyCalendarClient, SynologyError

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


class StaleCalendar:
    """Stands in for a calendar at an href that no longer resolves."""

    def __init__(self, url: str = "/cal/stale/"):
        self.url = url

    def get_objects_by_sync_token(self, token, load_objects: bool = False):
        raise RuntimeError("CalDAV request failed (404)")


def make_client(calendar: FakeCalendar) -> SynologyCalendarClient:
    return SynologyCalendarClient(calendar)


def make_config(synology_calendar: str = "My Calendar") -> Config:
    return Config(
        google_client_secrets_file=Path("client_secret.json"),
        google_token_file=Path("token.json"),
        google_calendar_id="primary",
        synology_url="https://nas.example/caldav/",
        synology_username="user",
        synology_password="secret",
        synology_calendar=synology_calendar,
        synology_verify_ssl=True,
        db_path=Path("state.sqlite3"),
    )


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


def test_stale_cached_href_recovers_once_by_reenumerating():
    good = FakeCalendar(FakeCollection(objects=[], sync_token="http://token-2"))
    good.url = "/cal/good/"
    client = SynologyCalendarClient(
        StaleCalendar(), calendar_href="/cal/stale/", fallback=lambda: good
    )
    delta = client.fetch_changes("http://token-1")
    assert client.calendar is good
    assert client.calendar_href == "/cal/good/"
    assert client._fallback is None
    assert delta.sync_token == "http://token-2"


def test_stale_cached_href_with_failing_reenumeration_raises():
    def fallback():
        raise SynologyError("Calendar 'x' was not found on the NAS.")

    client = SynologyCalendarClient(
        StaleCalendar(), calendar_href="/cal/stale/", fallback=fallback
    )
    with pytest.raises(SynologyError, match="was not found"):
        client.fetch_changes("http://token-1")


def test_cached_href_happy_path_never_calls_fallback():
    calendar = FakeCalendar(FakeCollection(objects=[], sync_token="http://token-2"))
    fallback_calls = []
    client = SynologyCalendarClient(
        calendar,
        calendar_href="/cal/good/",
        fallback=lambda: fallback_calls.append(1) or calendar,
    )
    delta = client.fetch_changes("http://token-1")
    assert delta.sync_token == "http://token-2"
    assert fallback_calls == []


def test_from_config_with_cached_href_skips_principal(monkeypatch):
    calendar = FakeCalendar(FakeCollection(objects=[], sync_token="http://token"))

    class FakeDAVClient:
        def __init__(self, **kwargs):
            pass

        def principal(self):
            raise AssertionError("principal() must not be called with a cached href")

        def calendar(self, url=None):
            calendar.url = url
            return calendar

    monkeypatch.setattr(caldav, "DAVClient", FakeDAVClient)
    client = SynologyCalendarClient.from_config(make_config(), cached_href="/cal/cached/")
    assert client.calendar is calendar
    assert client.calendar_href == "/cal/cached/"
    assert client.calendar_name == "my calendar"
    assert client._fallback is not None


def test_from_config_without_cache_enumerates(monkeypatch):
    calendar = FakeCalendar(FakeCollection(objects=[], sync_token="http://token"))
    calendar.url = "/caldav.php/user/my-calendar/"
    calendar.get_display_name = lambda: "My Calendar"

    class FakeDAVClient:
        def __init__(self, **kwargs):
            pass

        def principal(self):
            return types.SimpleNamespace(calendars=lambda: [calendar])

        def calendar(self, url=None):
            raise AssertionError("calendar(url=...) must not be called without a cache")

    monkeypatch.setattr(caldav, "DAVClient", FakeDAVClient)
    client = SynologyCalendarClient.from_config(make_config())
    assert client.calendar is calendar
    assert client.calendar_href == "/caldav.php/user/my-calendar/"
    assert client.calendar_name == "my calendar"
    assert client._fallback is None
