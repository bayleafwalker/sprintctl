"""PostgreSQL: maintenance receipts record the instant that decided them (sprintctl#2098)."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import threading
import time

import pytest

from sprintctl.maintenance_capability import StaleCapabilityRevision
from tests.pg._shared import (
    AT, PG_MARKS, PostgresMaintenanceCapabilityStore, _PG_URL, assert_disposable_connection,
    dict_row, envelope, pg, pg_migrations, psycopg, uuid,
)

pytestmark = PG_MARKS

ADDED = pg_migrations.MAINTENANCE_DECISION_INSTANT_SCHEMA_VERSION


def _connect(schema=None):
    conn = psycopg.connect(_PG_URL, row_factory=dict_row)
    assert_disposable_connection(conn)
    if schema:
        conn.execute(f'SET search_path TO "{schema}"')
    conn.commit()
    return conn


@contextmanager
def _previous_schema():
    """An isolated store on the schema just before receipts carry ``decided_at``."""
    schema = "decision_instant_" + uuid.uuid4().hex
    conn = _connect()
    try:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        conn.commit()
        # Leave the column out rather than drop it: a dropped column keeps its
        # attribute number, which no real earlier database has.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(pg, "_apply_maintenance_decision_instant", lambda _cur: None)
            with pytest.raises(pg_migrations.RemoteSchemaMigrationError, match="not compatible"):
                pg_migrations.migrate_schema(pg.PgStore(conn=conn, repo_id="repo"))
        conn.execute("UPDATE schema_version SET version=%s", (ADDED - 1,))
        conn.commit()
        yield schema, conn
    finally:
        conn.rollback()
        conn.execute("SET search_path TO public")
        conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        conn.commit()
        conn.close()


def _lifecycle(conn, repo_id="repo"):
    return PostgresMaintenanceCapabilityStore(pg.PgStore(conn=conn, repo_id=repo_id))


def _prepare_arguments():
    return dict(capability_id=f"mcap:{uuid.uuid4()}", request_id=str(uuid.uuid4()),
                envelope=envelope(), actor="operator", at=AT)


def _attest_arguments(prepared):
    return dict(capability_id=prepared["capability_id"], request_id=str(uuid.uuid4()),
                action="attest", expected_revision=prepared["revision"], actor="operator",
                at=AT, effect_ref="sha256:" + "0" * 64)


def _receipts(conn, capability_id):
    rows = conn.execute("SELECT * FROM maintenance_capability_receipt WHERE capability_id=%s",
                        (capability_id,)).fetchall()
    conn.rollback()
    return {row["action"]: row for row in rows}


def _parsed(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_receipt_records_the_exact_instant_and_replay_returns_it(store, pg_test_scope, monkeypatch):
    lifecycle = _lifecycle(store.conn, pg_test_scope("decision-instant"))
    observed = []
    read_clock = lifecycle._decision_time

    def recording(cur):
        observed.append(read_clock(cur))
        return observed[-1]

    monkeypatch.setattr(lifecycle, "_decision_time", recording)
    arguments = _prepare_arguments()
    prepared = lifecycle.prepare(**arguments)
    attest = _attest_arguments(prepared)
    # A session time zone must not change what is stored or replayed.
    store.conn.execute("SET TIME ZONE 'Asia/Kolkata'")
    store.conn.commit()
    try:
        attested = lifecycle.transition(**attest)
        receipts = _receipts(store.conn, prepared["capability_id"])
        assert [receipts[a]["decided_at"] for a in ("prepare", "attest")] == observed
        assert [_parsed(r["decided_at"]) for r in (prepared, attested)] == observed
        assert {r["created_at"] for r in receipts.values()} == {_parsed(AT)}
        assert lifecycle.prepare(**arguments) == {**prepared, "duplicate": True}
        assert lifecycle.transition(**attest) == {**attested, "duplicate": True}
        assert len(observed) == 2
    finally:
        store.conn.execute("RESET TIME ZONE")
        store.conn.commit()


def test_previous_schema_is_served_without_the_column_then_upgraded(monkeypatch):
    with _previous_schema() as (schema, conn):
        isolated = pg.PgStore(conn=conn, repo_id="repo")
        handshake = pg_migrations.require_compatible_schema(isolated)
        maintenance = handshake["capabilities"]["maintenance_storage"]
        assert maintenance["catalog_fingerprint"] == (
            pg_migrations.PRE_DECISION_INSTANT_MAINTENANCE_CATALOG_FINGERPRINT)

        lifecycle = _lifecycle(conn)
        arguments = _prepare_arguments()
        prepared = lifecycle.prepare(**arguments)
        before = _receipts(conn, prepared["capability_id"])["prepare"]
        assert "decided_at" not in before
        # Nothing was recorded, so the first response must not claim an instant.
        assert prepared["decided_at"] is None
        unknown = {**prepared, "duplicate": True}
        # Past psycopg's prepare threshold: the migration must not break a
        # statement a running service has already prepared.
        for _ in range(8):
            assert lifecycle.prepare(**arguments) == unknown

        migrator = _connect(schema)
        try:
            result = pg_migrations.migrate_schema(pg.PgStore(conn=migrator, repo_id="repo"))
            assert result["applied_versions"][0] == ADDED
            assert pg_migrations.migrate_schema(
                pg.PgStore(conn=migrator, repo_id="repo"))["applied_versions"] == []
        finally:
            migrator.close()

        assert lifecycle.prepare(**arguments) == unknown
        attested = lifecycle.transition(**_attest_arguments(prepared))
        after = _receipts(conn, prepared["capability_id"])
        assert after["prepare"] == {**before, "decided_at": None}
        assert after["attest"]["decided_at"] == _parsed(attested["decided_at"])
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            conn.execute("UPDATE maintenance_capability_receipt SET decided_at=created_at")
        conn.rollback()


@pytest.mark.parametrize("column_present", [False, True])
def test_receipt_layout_of_another_schema_version_is_refused(column_present):
    with _previous_schema() as (_schema, conn):
        if column_present:
            conn.execute("ALTER TABLE maintenance_capability_receipt ADD COLUMN decided_at timestamptz")
        else:
            conn.execute("UPDATE schema_version SET version=%s", (ADDED,))
        conn.commit()
        with pytest.raises(pg_migrations.RemoteSchemaCompatibilityError, match="maintenance-storage-partial"):
            pg_migrations.require_compatible_schema(pg.PgStore(conn=conn, repo_id="repo"))


def test_migration_cannot_add_the_column_under_an_open_write():
    with _previous_schema() as (schema, conn):
        other = _connect(schema)
        try:
            with conn.cursor() as cur:
                _lifecycle(conn)._duplicate(cur, "mcap:none", str(uuid.uuid4()), "0" * 64)
                other.execute("SET LOCAL lock_timeout='200ms'")
                with pytest.raises(psycopg.errors.LockNotAvailable):
                    pg._apply_maintenance_decision_instant(other)
        finally:
            other.close()


def test_concurrent_same_request_records_one_instant(store, pg_test_scope, monkeypatch):
    repo_id = pg_test_scope("decision-instant-race")
    prepared = _lifecycle(store.conn, repo_id).prepare(**_prepare_arguments())
    attest = _attest_arguments(prepared)
    winner_conn, loser_conn = _connect(), _connect()
    loser_pid, outcome = loser_conn.info.backend_pid, []

    def lose():
        try:
            outcome.append(_lifecycle(loser_conn, repo_id).transition(**attest))
        except Exception as error:  # noqa: BLE001 - asserted below
            outcome.append(error)

    loser = threading.Thread(target=lose)
    winner = _lifecycle(winner_conn, repo_id)
    write = winner._receipt

    def write_once_the_loser_waits(*args):
        # The winner has changed the row and not yet written its receipt.
        loser.start()
        limit = time.monotonic() + 30
        waiting = False
        while not waiting and time.monotonic() < limit:
            waiting = store.conn.execute(
                "SELECT cardinality(pg_blocking_pids(%s)) > 0 AS waiting", (loser_pid,)
            ).fetchone()["waiting"]
            store.conn.rollback()
        assert waiting
        return write(*args)

    monkeypatch.setattr(winner, "_receipt", write_once_the_loser_waits)
    try:
        won = winner.transition(**attest)
        loser.join(30)
        assert len(outcome) == 1 and isinstance(outcome[0], StaleCapabilityRevision)
        # The loser's retry replays the winner's instant.
        assert _lifecycle(loser_conn, repo_id).transition(**attest) == {**won, "duplicate": True}
    finally:
        winner_conn.close()
        loser_conn.close()
    receipts = _receipts(store.conn, prepared["capability_id"])
    assert receipts["attest"]["decided_at"] == _parsed(won["decided_at"])


def test_connection_killed_between_state_and_receipt_leaves_neither(store, pg_test_scope, monkeypatch):
    repo_id = pg_test_scope("decision-instant-kill")
    observer = _lifecycle(store.conn, repo_id)
    prepared = observer.prepare(**_prepare_arguments())
    attest = _attest_arguments(prepared)
    victim = _connect()
    try:
        lifecycle = _lifecycle(victim, repo_id)
        write = lifecycle._receipt

        def killed(*args):
            store.conn.execute("SELECT pg_terminate_backend(%s)", (victim.info.backend_pid,))
            store.conn.commit()
            write(*args)

        monkeypatch.setattr(lifecycle, "_receipt", killed)
        with pytest.raises(psycopg.OperationalError):
            lifecycle.transition(**attest)
    finally:
        victim.close()
    assert observer.get(prepared["capability_id"])["state"] == "prepared"
    assert set(_receipts(store.conn, prepared["capability_id"])) == {"prepare"}
    # The retry decides afresh and records its own instant.
    started = datetime.now(timezone.utc) - timedelta(minutes=1)
    assert _parsed(observer.transition(**attest)["decided_at"]) > started
