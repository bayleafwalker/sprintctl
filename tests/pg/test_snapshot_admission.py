"""Verify the admission boundary leaves real PostgreSQL snapshot semantics intact."""
from contextlib import contextmanager

import pytest

from sprintctl import pg
from tests.pg._shared import PG_MARKS, _PG_URL, assert_disposable_connection

pytestmark = PG_MARKS


def test_admitted_snapshot_uses_distinct_readonly_repeatable_connection_and_preserves_owner():
    owner = pg.get_connection(_PG_URL)
    assert_disposable_connection(owner.conn)
    owner.repo_id = "snapshot-admission-fixture"
    events = []

    @contextmanager
    def admit():
        events.append("admit")
        try:
            yield
        finally:
            events.append("release")

    owner.snapshot_admission = admit
    original_factory = owner.connection_factory
    opened = []

    def connect():
        assert events[-1] == "admit"
        conn = original_factory()
        assert_disposable_connection(conn)
        conn.rollback()  # disposable guard itself issued a read
        opened.append(conn)
        return conn

    owner.connection_factory = connect
    try:
        # An already-open owner transaction must not be committed or rolled
        # back by the sibling, including when a nested snapshot fails.
        owner_pid = owner.conn.execute("SELECT pg_backend_pid() AS id").fetchone()["id"]
        before = owner.conn.info.transaction_status
        with pg.repeatable_read_snapshot(owner) as snapshot:
            assert snapshot.repo_id == owner.repo_id
            row = snapshot.conn.execute(
                "SELECT pg_backend_pid() AS id, "
                "current_setting('transaction_isolation') AS isolation, "
                "current_setting('transaction_read_only') AS readonly"
            ).fetchone()
            assert row["id"] != owner_pid
            assert row["isolation"] == "repeatable read" and row["readonly"] == "on"
            with pytest.raises(RuntimeError, match="nested body"):
                with pg.repeatable_read_snapshot(snapshot) as nested:
                    assert nested.repo_id == owner.repo_id
                    raise RuntimeError("nested body")
            assert opened[1].closed
            assert not opened[0].closed
        assert all(conn.closed for conn in opened)
        assert owner.conn.info.transaction_status == before
        assert owner.conn.execute("SELECT pg_backend_pid() AS id").fetchone()["id"] == owner_pid
        assert events == ["admit", "admit", "release", "release"]
    finally:
        owner.conn.close()
