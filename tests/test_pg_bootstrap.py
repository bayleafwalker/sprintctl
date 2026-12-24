"""Compatibility and migration coverage for the shared PostgreSQL schema."""

from __future__ import annotations

import pytest

from sprintctl import pg, pg_migrations, run_invocation_schema, effect_verification_export_index
from sprintctl import (
    agent_inbox_schema, approval_schema, historical_import_schema, delegation_schema, lease_basis_schema,
    operator_request_schema, continuation_receipt_schema, work_currentness_schema, recipient_binding_schema,
    recipient_delivery_schema, agent_capability_schema, project_dep_schema,
)


CURRENT = pg_migrations.CURRENT_SCHEMA_VERSION


def _migrations_from(first: int) -> list[int]:
    """The migration versions a store at ``first - 1`` still has to apply.

    Derived from the ledger rather than written out, so adding a migration
    updates these expectations instead of silently invalidating them.
    """

    return list(range(first, CURRENT + 1))


class _SchemaCursor:
    def __init__(self, conn):
        self._conn = conn
        self._query = ""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        self._query = query
        self._conn.calls.append((query, params))
        if self._conn.fail_on and self._conn.fail_on in query:
            raise RuntimeError("migration failed")
        if query == pg.PG_DDL and self._conn.version is None:
            self._conn.version = 1
            self._conn.version_rows = 1
        if query.startswith("UPDATE schema_version SET version"):
            self._conn.version = int(params[0])
        if "CREATE TABLE IF NOT EXISTS maintenance_capability (" in query:
            self._conn.maintenance_relations = max(self._conn.maintenance_relations, 3)
        if "CREATE TABLE IF NOT EXISTS sprintctl_schema_capability" in query:
            self._conn.maintenance_relations = 4
        if "INSERT INTO sprintctl_schema_capability" in query:
            self._conn.marker_version = 1
        if "CREATE TRIGGER maintenance_capability_recovery_immutable" in query:
            self._conn.maintenance_triggers = 2
        if query == effect_verification_export_index.DDL:
            self._conn.verification_export_index_installed = True
        if query == agent_inbox_schema.DDL:
            self._conn.agent_inbox_installed = True
        if query == approval_schema.DDL:
            self._conn.approval_installed = True
        if query == delegation_schema.DDL:
            self._conn.delegation_installed = True
        if query == operator_request_schema.DDL:
            self._conn.operator_request_installed = True
        if query == lease_basis_schema.DDL:
            self._conn.lease_basis_installed = True
        if query == work_currentness_schema.DDL:
            self._conn.currentness_scope_installed = True
        if query == recipient_binding_schema.DDL:
            self._conn.recipient_binding_installed = True
        if query == recipient_delivery_schema.DDL:
            self._conn.recipient_delivery_installed = True
        if query == agent_capability_schema.DDL:
            self._conn.agent_capability_installed = True
        if "CREATE TABLE IF NOT EXISTS work_archive_restore" in query:
            self._conn.archive_restore_installed = True
        if query == project_dep_schema.DDL:
            self._conn.project_deps_installed = True
        if query == continuation_receipt_schema.DDL:
            self._conn.continuation_receipt_installed = True
        return self

    rowcount = 0

    def fetchall(self):
        # Historical import is not provisioned in this fake.
        if "obj_description(to_regclass('evidence_item')" in self._query:
            return [(None,)]
        if "SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname='work_evidence')" in self._query:
            return [(False,)]
        if "FROM evidence_item WHERE kind='historical-source/v1'" in self._query:
            return [(False,)]
        if "has_table_privilege(to_regclass('evidence_item')" in self._query:
            return [(True,)]
        if "FROM pg_namespace WHERE nspname='work_evidence'" in self._query:
            return []
        # Schema 14 folds retired capability receipts; this fake holds none.
        if "FROM authority_decision ad" in self._query or "FROM event e" in self._query:
            return []
        # Schema 17 refuses relations already holding its names; none here.
        if "c.relname = ANY(%s)" in self._query:
            return []
        if "c.relname = 'work_lease'" in self._query:
            # The isolated schema-29 installer fake starts without the basis
            # columns. The runtime catalog is stubbed below.
            return []
        raise AssertionError(f"unexpected fetchall for query: {self._query}")

    def fetchone(self):
        if "AS historical_namespace_populated" in self._query:
            return {"historical_namespace_populated": False}
        if "WITH names(name) AS (VALUES ('work_run_invocation_binding')" in self._query:
            # This fake models schemas before migration 23, so none of the
            # append-only invocation binding/attempt objects exist yet.
            return {
                "table_count": 0,
                "object_count": 0,
                "function_count": 0,
                "relations": None,
                "columns": None,
                "constraints": None,
                "triggers": None,
                "functions": None,
            }
        if ("SELECT c.relname FROM pg_class" in self._query or "SELECT p.proname FROM pg_proc" in self._query
                or "SELECT t.tgname FROM pg_trigger" in self._query):
            return None  # No foreign attempt objects in this empty bootstrap fake.
        if self._query.startswith("SELECT name FROM ("):
            return None  # No pre-existing schema-29 guard objects in this fake.
        if "SELECT data_type FROM information_schema.columns" in self._query:
            return None  # This empty fake has no pre-existing binding columns.
        if "AS catalog_fingerprint" in self._query:
            if self._conn.maintenance_relations == 4 and self._conn.maintenance_triggers == 2:
                fingerprint = (
                    pg_migrations.MAINTENANCE_CATALOG_FINGERPRINT
                    if self._conn.version is not None
                    and self._conn.version >= pg_migrations.MAINTENANCE_DECISION_INSTANT_SCHEMA_VERSION
                    else pg_migrations.PRE_DECISION_INSTANT_MAINTENANCE_CATALOG_FINGERPRINT
                )
            elif self._conn.maintenance_relations == 3 and self._conn.maintenance_triggers == 2:
                fingerprint = pg_migrations.LEGACY_SCHEMA6_MAINTENANCE_CATALOG_FINGERPRINT
            else:
                fingerprint = "malformed"
            return {
                "relation_count": self._conn.maintenance_relations,
                "catalog_fingerprint": fingerprint,
            }
        if "AS function_body FROM pg_proc" in self._query:
            body = (
                "BEGIN RAISE EXCEPTION 'maintenance capability receipt/recovery "
                "records are immutable'; END;"
                if self._conn.function_valid else "BEGIN RETURN NEW; END;"
            )
            return {
                "expected_schema": "public",
                "function_schema": self._conn.function_schema,
                "function_body": body,
            }
        if "SELECT version FROM sprintctl_schema_capability" in self._query:
            return {"version": self._conn.marker_version}
        if "AS relation_count FROM unnest" in self._query:
            return {"relation_count": 3 if self._conn.project_deps_installed else 0}
        if "to_regclass('work_archive_restore')" in self._query:
            return {"available": self._conn.archive_restore_installed}
        if "to_regclass" in self._query:
            relation = "schema_version" if self._conn.version is not None else None
            return {"relation": relation}
        if "COUNT(*) AS row_count" in self._query:
            return {
                "row_count": self._conn.version_rows,
                "minimum_version": self._conn.version,
                "maximum_version": self._conn.version,
            }
        if "pg_get_serial_sequence" in self._query:
            return {"seq": None}
        if "column_name = 'ingest_id'" in self._query:
            return {"ingest_id_exists": False}
        raise AssertionError(f"unexpected fetch for query: {self._query}")


class _SchemaConnection:
    def __init__(self, version=4, *, version_rows=1, fail_on=None, maintenance_relations=None, maintenance_triggers=None, function_schema="public", function_valid=True):
        self.verification_export_index_installed = version is not None and version >= 24
        self.agent_inbox_installed = version is not None and version >= 25
        self.approval_installed = version is not None and version >= 26
        self.delegation_installed = version is not None and version >= 27
        self.operator_request_installed = version is not None and version >= 28
        self.lease_basis_installed = version is not None and version >= 29
        self.continuation_receipt_installed = version is not None and version >= 30
        self.recipient_binding_installed = version is not None and version >= 32
        self.recipient_delivery_installed = version is not None and version >= 33
        self.agent_capability_installed = version is not None and version >= 34
        self.archive_restore_installed = version is not None and version >= 35
        self.project_deps_installed = version is not None and version >= project_dep_schema.SCHEMA_VERSION
        self.currentness_scope_installed = version is not None and version >= 31
        self.calls = []
        self.version = version
        self.version_rows = version_rows if version is not None else 0
        self.fail_on = fail_on
        self.maintenance_relations = (4 if version is not None and version >= 6 else 0) if maintenance_relations is None else maintenance_relations
        self.maintenance_triggers = (2 if self.maintenance_relations == 4 else 0) if maintenance_triggers is None else maintenance_triggers
        self.marker_version = 1 if self.maintenance_relations == 4 else None
        self.function_schema = function_schema
        self.function_valid = function_valid
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return _SchemaCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _store(version=4, **kwargs):
    conn = _SchemaConnection(version, **kwargs)
    return pg.PgStore(conn=conn, repo_id="test-repo"), conn


@pytest.fixture(autouse=True)
def _stub_invocation_catalog_for_schema_state_fakes(monkeypatch):
    """Keep these ledger-state fakes independent of PostgreSQL catalog DDL."""
    from sprintctl import run_invocation_schema

    def inspect_catalog(cur):
        version = cur._conn.version
        available = version is not None and version >= 23
        return {
            "table_count": 2 if available else 0,
            "catalog_fingerprint": (
                run_invocation_schema.EXPECTED_CATALOG_FINGERPRINT if available else "0" * 64
            ),
            "expected_catalog_fingerprint": run_invocation_schema.EXPECTED_CATALOG_FINGERPRINT,
            "available": available,
            "complete": True,
        }

    monkeypatch.setattr(run_invocation_schema, "inspect_catalog", inspect_catalog)
    monkeypatch.setattr(
        effect_verification_export_index, "inspect_catalog",
        lambda cur: {"available": cur._conn.verification_export_index_installed, "complete": True},
    )

    def inspect_agent_inbox(cur):
        available = cur._conn.agent_inbox_installed
        return {
            "table_count": 6 if available else 0,
            "catalog_fingerprint": agent_inbox_schema.EXPECTED_CATALOG_FINGERPRINT if available else "0" * 64,
            "expected_catalog_fingerprint": agent_inbox_schema.EXPECTED_CATALOG_FINGERPRINT,
            "available": available,
            "complete": True,
        }

    monkeypatch.setattr(agent_inbox_schema, "inspect_catalog", inspect_agent_inbox)

    def inspect_approval(cur, *, historical_guard=False):
        available = cur._conn.approval_installed
        return {
            "table_count": 1 if available else 0,
            "catalog_fingerprint": approval_schema.EXPECTED_CATALOG_FINGERPRINT if available else "0" * 64,
            "expected_catalog_fingerprint": approval_schema.EXPECTED_CATALOG_FINGERPRINT,
            "available": available,
            "complete": True,
        }

    monkeypatch.setattr(approval_schema, "inspect_catalog", inspect_approval)

    def historical_rows(cur, query, params=None):
        # The real helper needs psycopg's row factory, absent without the remote extra.
        cur.execute(query, params)
        return [list(row) for row in cur.fetchall()]

    monkeypatch.setattr(historical_import_schema, "_rows", historical_rows)

    def inspect_delegation(cur):
        available = cur._conn.delegation_installed
        return {
            "table_count": 1 if available else 0,
            "catalog_fingerprint": delegation_schema.EXPECTED_CATALOG_FINGERPRINT if available else "0" * 64,
            "expected_catalog_fingerprint": delegation_schema.EXPECTED_CATALOG_FINGERPRINT,
            "available": available,
            "complete": True,
        }

    monkeypatch.setattr(delegation_schema, "inspect_catalog", inspect_delegation)
    monkeypatch.setattr(work_currentness_schema,"inspect_catalog",lambda cur: {
        "table_count":1 if cur._conn.currentness_scope_installed else 0,
        "catalog_fingerprint":work_currentness_schema.EXPECTED_CATALOG_FINGERPRINT,
        "expected_catalog_fingerprint":work_currentness_schema.EXPECTED_CATALOG_FINGERPRINT,
        "available":cur._conn.currentness_scope_installed,"complete":True})


    def inspect_operator_requests(cur):
        available = cur._conn.operator_request_installed
        return {
            "table_count": 3 if available else 0,
            "catalog_fingerprint": "operator-request-schema28" if available else "0" * 64,
            "expected_catalog_fingerprint": "operator-request-schema28",
            "trigger_count": 0,
            "available": available,
            "complete": True,
        }

    monkeypatch.setattr(operator_request_schema, "inspect_catalog", inspect_operator_requests)

    def inspect_continuation_receipt(cur):
        available = cur._conn.continuation_receipt_installed
        return {"available": available, "complete": True}

    monkeypatch.setattr(continuation_receipt_schema, "inspect_catalog", inspect_continuation_receipt)

    monkeypatch.setattr(recipient_binding_schema, "inspect_catalog", lambda cur: {
        "available": cur._conn.recipient_binding_installed, "complete": True})
    monkeypatch.setattr(recipient_delivery_schema, "inspect_catalog", lambda cur: {
        "available": cur._conn.recipient_delivery_installed, "complete": True})
    monkeypatch.setattr(agent_capability_schema, "inspect_catalog", lambda cur: {
        "table_count": 1 if cur._conn.agent_capability_installed else 0,
        "catalog_fingerprint": (agent_capability_schema.EXPECTED_CATALOG_FINGERPRINT
                                if cur._conn.agent_capability_installed else "0" * 64),
        "expected_catalog_fingerprint": agent_capability_schema.EXPECTED_CATALOG_FINGERPRINT,
        "available": cur._conn.agent_capability_installed, "complete": True})

    def inspect_lease_basis(cur):
        available = cur._conn.lease_basis_installed
        columns = ["basis_item_revision", "basis_release_digest"] if available else []
        return {
            "schema_version": "sprintctl-work-lease-basis/v1",
            "available": available,
            "complete": True,
            "basis_columns": columns,
            "expected_basis_columns": ["basis_item_revision", "basis_release_digest"],
            "guard_function_available": available,
            "acquire_guard_function_available": available,
            "guard_trigger_available": available,
        }

    monkeypatch.setattr(lease_basis_schema, "inspect_catalog", inspect_lease_basis)


def test_snapshot_uses_store_connection_factory_instead_of_redacted_dsn(monkeypatch):
    class Context:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def execute(self, statement):
            assert statement == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"

    class Connection:
        closed = False

        def transaction(self):
            return Context()

        def cursor(self):
            return Context()

        def close(self):
            self.closed = True

    sibling = Connection()
    store = pg.PgStore(
        conn=object(), repo_id="agentops", connection_factory=lambda: sibling
    )
    monkeypatch.setattr(pg, "_PSYCOPG_AVAILABLE", True)

    with pg.repeatable_read_snapshot(store) as snapshot:
        assert snapshot.conn is sibling
        assert snapshot.connection_factory is store.connection_factory

    assert sibling.closed is True


def test_runtime_compatibility_probe_is_read_only_and_publishes_work_api():
    store, conn = _store(CURRENT)

    handshake = pg.require_compatible_schema(store)

    assert handshake == {
        "schema_version": "sprintctl-work-compatibility/v1",
        "work_api_version": "sprintctl-work/v1",
        "remote_schema": {
            "actual": CURRENT,
            "minimum": pg_migrations.MINIMUM_SCHEMA_VERSION,
            "maximum": pg_migrations.CURRENT_SCHEMA_VERSION,
        },
        "compatible": True,
        "reason": None,
        "capabilities": {
            "maintenance_storage": {
                "schema_version": "sprintctl-maintenance-storage/v1",
                "available": True,
                "complete": True,
                "relation_count": 4,
                "catalog_fingerprint": pg_migrations.MAINTENANCE_CATALOG_FINGERPRINT,
                "expected_catalog_fingerprint": pg_migrations.MAINTENANCE_CATALOG_FINGERPRINT,
                "trigger_function_schema": "public",
                "expected_schema": "public",
                "trigger_function_fingerprint": pg_migrations.MAINTENANCE_TRIGGER_FUNCTION_FINGERPRINT,
                "expected_trigger_function_fingerprint": pg_migrations.MAINTENANCE_TRIGGER_FUNCTION_FINGERPRINT,
                "marker_version": 1,
            },
            "run_invocation_storage": {
                "schema_version": "sprintctl-run-invocation-storage/v1",
                "table_count": 2,
                "catalog_fingerprint": run_invocation_schema.EXPECTED_CATALOG_FINGERPRINT,
                "expected_catalog_fingerprint": run_invocation_schema.EXPECTED_CATALOG_FINGERPRINT,
                "available": True,
                "complete": True,
            },
            "agent_inbox_storage": {
                "schema_version": "sprintctl-agent-inbox-storage/v1",
                "table_count": 6,
                "catalog_fingerprint": agent_inbox_schema.EXPECTED_CATALOG_FINGERPRINT,
                "expected_catalog_fingerprint": agent_inbox_schema.EXPECTED_CATALOG_FINGERPRINT,
                "available": True,
                "complete": True,
            },
            "approval_storage": {
                "schema_version": "sprintctl-approval-storage/v1",
                "table_count": 1,
                "catalog_fingerprint": approval_schema.EXPECTED_CATALOG_FINGERPRINT,
                "expected_catalog_fingerprint": approval_schema.EXPECTED_CATALOG_FINGERPRINT,
                "available": True,
                "complete": True,
            },
            "delegation_storage": {
                "schema_version": "sprintctl-run-delegation-storage/v1",
                "table_count": 1,
                "catalog_fingerprint": work_currentness_schema.EXPECTED_CATALOG_FINGERPRINT,
                "expected_catalog_fingerprint": work_currentness_schema.EXPECTED_CATALOG_FINGERPRINT,
                "available": True,
                "complete": True,
            },
            "operator_request_storage": {
                "schema_version": "operator-request-storage/v1",
                "table_count": 3,
                "catalog_fingerprint": "operator-request-schema28",
                "expected_catalog_fingerprint": "operator-request-schema28",
                "trigger_count": 0,
                "available": True,
                "complete": True,
            },
            "continuation_receipt_storage": {"available": True, "complete": True},
            "recipient_binding_storage": {"available": True, "complete": True},
            "recipient_delivery_storage": {"available": True, "complete": True},
            "agent_capability_storage": {
                "schema_version": "sprintctl-agent-capability-storage/v1",
                "table_count": 1,
                "catalog_fingerprint": agent_capability_schema.EXPECTED_CATALOG_FINGERPRINT,
                "expected_catalog_fingerprint": agent_capability_schema.EXPECTED_CATALOG_FINGERPRINT,
                "available": True,
                "complete": True,
            },
            "historical_import_storage": {
                "available": False,
                "complete": True,
                "catalog_fingerprint": None,
            },
            "work_lease_basis_storage": {
                "schema_version": "sprintctl-work-lease-basis/v1",
                "available": True,
                "complete": True,
                "basis_columns": ["basis_item_revision", "basis_release_digest"],
                "expected_basis_columns": ["basis_item_revision", "basis_release_digest"],
                "guard_function_available": True,
                "acquire_guard_function_available": True,
                "guard_trigger_available": True,
            },
            "repository_ingest_cursor": {
                "schema_version": "sprintctl-repository-ingest-cursor/v1",
                "scope": "repository",
                "contiguous": True,
            }
        },
    }
    queries = [query for query, _ in conn.calls]
    assert all(query.lstrip().startswith(("SELECT", "WITH")) for query in queries)
    # Column shape must come from pg_attribute, never information_schema, which
    # hides relations the caller holds no privilege on and would make a
    # least-privilege runtime role fingerprint a subset of the contract.
    assert any("pg_attribute" in query for query in queries)
    assert not any("information_schema" in query for query in queries)


def test_schema33_can_run_without_the_optional_adjunct_capability_store():
    store, _conn = _store(33)
    handshake = pg.require_compatible_schema(store)
    assert handshake["compatible"] is True
    assert handshake["capabilities"]["agent_capability_storage"]["available"] is False
    assert handshake["capabilities"]["agent_capability_storage"]["complete"] is True


@pytest.mark.parametrize("version", range(5, pg_migrations.MINIMUM_SCHEMA_VERSION))
def test_every_pre_cutover_schema_is_refused_however_complete_it_looks(version):
    """v0.3 is a coordinated cutover: only the schema it was built against runs.

    A 5..11 database can look healthy -- complete maintenance storage, a
    well-formed ledger -- and still be unable to serve this runtime:
    reservations only exist from 8, the live ``claim`` relation only
    disappears at 10, and the overlap/role correction is 12.  Admitting one
    would move the failure from startup to the first reservation call, which
    is strictly worse than refusing to start.
    """
    store, _conn = _store(version, maintenance_relations=4)
    with pytest.raises(pg_migrations.RemoteSchemaCompatibilityError, match="schema-too-old"):
        pg.require_compatible_schema(store)


def test_missing_and_every_partial_maintenance_bridge_fail_closed():
    for relations, reason in ((0, "maintenance-storage-missing"), (1, "maintenance-storage-partial"), (2, "maintenance-storage-partial"), (3, "maintenance-storage-partial")):
        store, _conn = _store(CURRENT, maintenance_relations=relations)
        with pytest.raises(pg_migrations.RemoteSchemaCompatibilityError, match=reason):
            pg.require_compatible_schema(store)


def test_maintenance_bridge_with_missing_immutability_trigger_fails_closed():
    store, _conn = _store(CURRENT, maintenance_relations=4, maintenance_triggers=1)
    with pytest.raises(pg_migrations.RemoteSchemaCompatibilityError, match="maintenance-storage-partial"):
        pg.require_compatible_schema(store)


@pytest.mark.parametrize(
    "kwargs",
    ({"function_schema": "decoy"}, {"function_valid": False}),
)
def test_maintenance_bridge_rejects_wrong_or_mutated_trigger_function(kwargs):
    store, _conn = _store(CURRENT, maintenance_relations=4, **kwargs)
    with pytest.raises(pg_migrations.RemoteSchemaCompatibilityError, match="maintenance-storage-partial"):
        pg.require_compatible_schema(store)


@pytest.mark.parametrize(
    ("version", "reason"),
    [
        (None, "schema-version-table-missing"),
        (1, "schema-too-old"),
        (2, "schema-too-old"),
        (pg_migrations.CURRENT_SCHEMA_VERSION + 1, "schema-too-new"),
    ],
)
def test_runtime_startup_fails_closed_for_missing_old_and_new_schema(version, reason):
    store, _conn = _store(version)

    with pytest.raises(pg_migrations.RemoteSchemaCompatibilityError, match=reason):
        pg.require_compatible_schema(store)


def test_runtime_startup_rejects_ambiguous_schema_ledger():
    store, _conn = _store(3, version_rows=2)

    with pytest.raises(
        pg_migrations.RemoteSchemaMigrationError,
        match="exactly one unambiguous",
    ):
        pg.require_compatible_schema(store)


def test_migration_serializes_and_advances_legacy_schema_once():
    store, conn = _store(1)

    result = pg.migrate_schema(store)

    assert conn.calls[0] == (
        "SELECT pg_advisory_xact_lock(%s, %s)",
        pg_migrations.SCHEMA_MIGRATION_LOCK_KEYS,
    )
    assert sum(query == pg.PG_DDL for query, _ in conn.calls) == 1
    assert ("UPDATE schema_version SET version = %s", (2,)) in conn.calls
    assert ("UPDATE schema_version SET version = %s", (3,)) in conn.calls
    assert ("UPDATE schema_version SET version = %s", (4,)) in conn.calls
    assert ("UPDATE schema_version SET version = %s", (5,)) in conn.calls
    assert ("UPDATE schema_version SET version = %s", (6,)) in conn.calls
    assert ("UPDATE schema_version SET version = %s", (7,)) in conn.calls
    assert ("UPDATE schema_version SET version = %s", (8,)) in conn.calls
    assert ("UPDATE schema_version SET version = %s", (9,)) in conn.calls
    assert ("UPDATE schema_version SET version = %s", (10,)) in conn.calls
    assert conn.version == CURRENT
    assert conn.commits == 1
    assert conn.rollbacks == 1  # release the post-migration read transaction
    assert result["from_version"] == 1
    assert result["to_version"] == CURRENT
    assert result["applied_versions"] == _migrations_from(2)
    assert store.remote_schema_version == CURRENT


def test_migration_bootstraps_a_missing_schema_before_advancing():
    store, conn = _store(None)

    result = pg.migrate_schema(store)

    assert sum(query == pg.PG_DDL for query, _ in conn.calls) == 2
    assert result["from_version"] is None
    assert result["applied_versions"] == _migrations_from(2)
    assert conn.version == CURRENT


def test_migration_is_idempotent_at_current_schema():
    store, conn = _store(CURRENT)

    first = pg.migrate_schema(store)
    second = pg.migrate_schema(store)

    assert first["applied_versions"] == []
    assert second["applied_versions"] == []
    assert store.remote_schema_version == CURRENT
    assert not any(query == pg.PG_DDL for query, _ in conn.calls)
    assert conn.commits == 2


def test_migration_marks_only_exact_legacy_schema6_layout():
    store, conn = _store(6, maintenance_relations=3, maintenance_triggers=2)
    result = pg.migrate_schema(store)
    assert result["applied_versions"] == _migrations_from(7)
    assert conn.maintenance_relations == 4
    assert conn.marker_version == 1
    assert result["compatibility"]["compatible"] is True


def test_migration_rejects_unrecognized_partial_schema6_layout():
    store, conn = _store(6, maintenance_relations=2, maintenance_triggers=0)
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError, match="partial"):
        pg.migrate_schema(store)
    assert conn.commits == 0
    assert conn.rollbacks == 1


def test_stage_schema5_bridge_is_additive_and_does_not_advance_ledger():
    store, conn = _store(5, maintenance_relations=0)
    result = pg_migrations.stage_schema5_maintenance_bridge(store)
    assert conn.version == 5
    assert conn.commits == 1
    assert result["installed"] is True
    # Staging repairs the maintenance bridge; it does not make a pre-cutover
    # database runnable.  Since the v0.3 floor, a staged schema 5 still has to
    # be migrated forward, and the handshake says so rather than admitting it.
    assert result["compatibility"]["compatible"] is False
    assert result["compatibility"]["reason"] == "schema-too-old"


def test_stage_schema5_bridge_rejects_partial_without_repair():
    store, conn = _store(5, maintenance_relations=2)
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError, match="partial"):
        pg_migrations.stage_schema5_maintenance_bridge(store)
    assert conn.commits == 0
    assert conn.rollbacks == 1


def test_stage_schema5_bridge_rolls_back_if_marker_write_fails():
    store, conn = _store(
        5,
        maintenance_relations=0,
        fail_on="INSERT INTO sprintctl_schema_capability",
    )
    with pytest.raises(RuntimeError, match="migration failed"):
        pg_migrations.stage_schema5_maintenance_bridge(store)
    assert conn.version == 5
    assert conn.commits == 0
    assert conn.rollbacks == 1


def test_migration_rolls_back_if_upgrade_fails_after_lock_acquisition():
    store, conn = _store(1, fail_on="ALTER TABLE ingest_record")

    with pytest.raises(RuntimeError, match="migration failed"):
        pg.migrate_schema(store)

    assert conn.calls[0] == (
        "SELECT pg_advisory_xact_lock(%s, %s)",
        pg_migrations.SCHEMA_MIGRATION_LOCK_KEYS,
    )
    assert conn.rollbacks == 1
    assert conn.commits == 0
    assert conn.version == 1


def test_version_2_migration_rolls_back_without_advancing_cursor_schema():
    store, conn = _store(2, fail_on="RENAME COLUMN ingest_offset")

    with pytest.raises(RuntimeError, match="migration failed"):
        pg.migrate_schema(store)

    assert conn.rollbacks == 1
    assert conn.commits == 0
    assert conn.version == 2


def test_normal_startup_mode_never_enters_migration(monkeypatch):
    store, conn = _store(CURRENT)
    monkeypatch.setattr(
        pg_migrations,
        "migrate_schema",
        lambda _store: pytest.fail("normal startup attempted migration"),
    )

    handshake = pg_migrations.startup_schema_handshake(store, {})

    assert handshake["compatible"] is True
    assert conn.rollbacks == 1


def test_operator_compatibility_mode_is_explicit(monkeypatch):
    store, conn = _store(CURRENT)
    calls = []
    monkeypatch.setattr(pg_migrations, "migrate_schema", lambda value: calls.append(value))

    pg_migrations.startup_schema_handshake(
        store,
        {pg_migrations.STARTUP_MODE_ENV: pg_migrations.OPERATOR_MIGRATE_STARTUP_MODE},
    )

    assert calls == [store]
    assert conn.rollbacks == 1


def test_unknown_startup_mode_fails_before_any_database_query():
    store, conn = _store(4)

    with pytest.raises(pg_migrations.RemoteSchemaCompatibilityError, match="invalid"):
        pg_migrations.startup_schema_handshake(
            store,
            {pg_migrations.STARTUP_MODE_ENV: "auto"},
        )

    assert conn.calls == []
