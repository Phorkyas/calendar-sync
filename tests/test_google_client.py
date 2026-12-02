"""Unit tests for the batched per-UID group lookups."""

from __future__ import annotations

import types

import pytest
from googleapiclient.errors import HttpError

from calendar_sync.google_client import GoogleCalendarClient


def make_http_error(status: int) -> HttpError:
    resp = types.SimpleNamespace(status=status, reason=f"status {status}")
    return HttpError(resp, b"", uri=None)


def master_event(uid: str) -> dict:
    return {"id": f"{uid}-master", "iCalUID": uid}


def exception_event(uid: str) -> dict:
    return {
        "id": f"{uid}-exception",
        "iCalUID": uid,
        "recurringEventId": f"{uid}-master",
    }


class StubRequest:
    def __init__(self, uid: str):
        self.uid = uid


class StubBatch:
    def __init__(self, responses: dict):
        self.responses = responses
        self.pending: list[tuple] = []

    def add(self, request, callback=None, request_id=None):
        self.pending.append((request, callback, request_id))

    def execute(self):
        for request, callback, request_id in self.pending:
            response, exception = self.responses.get(request.uid, ({"items": []}, None))
            callback(request_id, response, exception)


class StubService:
    def __init__(self, responses: dict | None = None):
        self.responses = responses or {}
        self.batch_count = 0

    def events(self):
        return types.SimpleNamespace(list=self._list)

    def _list(self, **params):
        return StubRequest(params["iCalUID"])

    def new_batch_http_request(self):
        self.batch_count += 1
        return StubBatch(self.responses)


def make_client(service: StubService) -> GoogleCalendarClient:
    return GoogleCalendarClient(service, "primary")


def test_two_uids_are_fetched_in_one_batch():
    service = StubService(
        {
            "a@x": ({"items": [master_event("a@x")]}, None),
            "b@x": ({"items": [master_event("b@x"), exception_event("b@x")]}, None),
        }
    )
    groups = make_client(service).get_groups_by_uids(["a@x", "b@x"])
    assert service.batch_count == 1
    assert groups == {
        "a@x": [master_event("a@x")],
        "b@x": [master_event("b@x"), exception_event("b@x")],
    }


def test_empty_uid_list_makes_no_request():
    service = StubService()
    assert make_client(service).get_groups_by_uids([]) == {}
    assert service.batch_count == 0


def test_400_falls_back_to_full_scan(monkeypatch):
    service = StubService({"a@x": (None, make_http_error(400))})
    client = make_client(service)
    full = [master_event("a@x"), exception_event("a@x")]
    monkeypatch.setattr(client, "_list_events", lambda **params: (full, None))
    assert client.get_groups_by_uids(["a@x"]) == {"a@x": full}


def test_server_error_raises_for_first_failing_uid_in_input_order():
    first_failure = make_http_error(503)
    service = StubService(
        {
            "a@x": ({"items": [master_event("a@x")]}, None),
            "b@x": (None, make_http_error(500)),
            "c@x": (None, first_failure),
        }
    )
    # "c@x" precedes "b@x" in the caller's order, so its error must win even
    # though "b@x" is its lexical predecessor.
    with pytest.raises(HttpError) as excinfo:
        make_client(service).get_groups_by_uids(["c@x", "a@x", "b@x"])
    assert excinfo.value is first_failure


def test_paginated_item_falls_back_to_serial_lookup(monkeypatch):
    service = StubService(
        {"a@x": ({"items": [master_event("a@x")], "nextPageToken": "p"}, None)}
    )
    client = make_client(service)
    serial = [master_event("a@x"), exception_event("a@x")]
    monkeypatch.setattr(client, "get_group_by_uid", lambda uid: serial)
    assert client.get_groups_by_uids(["a@x"]) == {"a@x": serial}


def test_missing_master_falls_back_to_full_scan(monkeypatch):
    service = StubService({"a@x": ({"items": [exception_event("a@x")]}, None)})
    client = make_client(service)
    full = [master_event("a@x"), exception_event("a@x")]
    monkeypatch.setattr(client, "_list_events", lambda **params: (full, None))
    assert client.get_groups_by_uids(["a@x"]) == {"a@x": full}


def test_uids_are_chunked_to_the_batch_limit():
    uids = [f"u{i}@x" for i in range(1001)]
    service = StubService({uid: ({"items": [master_event(uid)]}, None) for uid in uids})
    groups = make_client(service).get_groups_by_uids(uids)
    assert service.batch_count == 2
    assert len(groups) == 1001
