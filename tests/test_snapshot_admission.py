"""Connection-admission lifetime remains outside the owner's read transaction."""
from contextlib import contextmanager

import pytest

from sprintctl import pg


class Connection:
    def __init__(self, events, *, fail_setup=False):
        self.events = events
        self.fail_setup = fail_setup

    @contextmanager
    def transaction(self):
        self.events.append("transaction")
        try:
            yield
        finally:
            self.events.append("transaction-end")

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, sql):
        assert sql == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        self.events.append("read-only")
        if self.fail_setup:
            raise RuntimeError("setup")

    def close(self):
        self.events.append("close")


def test_snapshot_admission_spans_open_transaction_close_and_nested_scope(monkeypatch):
    monkeypatch.setattr(pg, "_PSYCOPG_AVAILABLE", True)
    events = []
    active = 0

    @contextmanager
    def admit():
        nonlocal active
        active += 1
        events.append("admit")
        try:
            yield
        finally:
            active -= 1
            events.append("release")

    def connect():
        assert active > 0
        events.append("open")
        return Connection(events)

    owner = object()
    store = pg.PgStore(owner, "repo-a", "authority", connect, 35, admit)
    with pg.repeatable_read_snapshot(store) as snapshot:
        assert snapshot.repo_id == store.repo_id
        assert snapshot.authority_repo_uuid == store.authority_repo_uuid
        assert snapshot.remote_schema_version == 35
        assert snapshot.connection_factory is connect
        assert snapshot.snapshot_admission is admit
        with pg.repeatable_read_snapshot(snapshot) as nested:
            assert nested.repo_id == "repo-a" and nested.conn is not snapshot.conn
            assert active == 2
    assert store.conn is owner and active == 0
    assert events == ["admit", "open", "transaction", "read-only"] * 2 + [
        "transaction-end", "close", "release"
    ] * 2


@pytest.mark.parametrize("failure", ["open", "setup", "body"])
def test_snapshot_errors_release_admission_and_close_only_opened_sibling(monkeypatch, failure):
    monkeypatch.setattr(pg, "_PSYCOPG_AVAILABLE", True)
    events = []

    @contextmanager
    def admit():
        events.append("admit")
        try:
            yield
        finally:
            events.append("release")

    def connect():
        events.append("open")
        if failure == "open":
            raise RuntimeError("open")
        return Connection(events, fail_setup=failure == "setup")

    store = pg.PgStore(object(), "repo-a", connection_factory=connect, snapshot_admission=admit)
    with pytest.raises(RuntimeError, match=failure), pg.repeatable_read_snapshot(store):
        raise RuntimeError("body")
    assert events[-1] == "release"
    assert events.count("close") == (0 if failure == "open" else 1)
    assert events.count("admit") == events.count("release") == 1


def test_ordinary_snapshot_without_admission_preserves_connection_factory(monkeypatch):
    monkeypatch.setattr(pg, "_PSYCOPG_AVAILABLE", True)
    events = []
    conn = Connection(events)
    store = pg.PgStore(object(), "repo-b", connection_factory=lambda: conn)
    with pg.repeatable_read_snapshot(store) as snapshot:
        assert snapshot.conn is conn and snapshot.snapshot_admission is None
    assert events == ["transaction", "read-only", "transaction-end", "close"]
