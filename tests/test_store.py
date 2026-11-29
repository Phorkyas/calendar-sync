from calendar_sync.store import EventRow, Store


def test_commit_and_reload_roundtrip(tmp_path):
    path = tmp_path / "state.sqlite3"
    with Store(path) as store:
        rows = {
            "a@x": EventRow("a@x", "gid-a", "hash-g", "/cal/a.ics", "hash-s"),
            "b@x": EventRow("b@x", "gid-b", "hash-g2", None, None),
        }
        store.commit(rows, "google-token", "synology-token")

        loaded = store.load_rows()
        assert loaded == rows
        assert loaded["a@x"].google_present is True
        assert loaded["b@x"].synology_present is False
        assert store.get_tokens() == {"google": "google-token", "synology": "synology-token"}

        store.commit({}, None, None)
        assert store.load_rows() == {}
        assert store.get_tokens() == {"google": None, "synology": None}


def test_status_counts(tmp_path):
    with Store(tmp_path / "state.sqlite3") as store:
        store.commit(
            {
                "a@x": EventRow("a@x", "gid", "hash-g", "/cal/a.ics", "hash-s"),
                "b@x": EventRow("b@x", "gid2", "hash-g2", None, None),
            },
            "gt",
            None,
        )
        info = store.status()
        assert info["events"] == 2
        assert info["google_present"] == 2
        assert info["synology_present"] == 1
        assert info["google_token"] == "gt"
        assert info["synology_token"] is None
