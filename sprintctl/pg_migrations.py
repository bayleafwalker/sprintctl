"""Deployment-owned PostgreSQL schema migrations and compatibility probes.

Normal sprintctl runtime startup calls :func:`require_compatible_schema`,
which issues SELECT statements only.  DDL is reachable through
:func:`migrate_schema` for a deployment migration job, or through the explicit
operator compatibility mode retained for rollout rollback.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import re
from typing import Any, Mapping


WORK_API_VERSION = "sprintctl-work/v1"
CURRENT_SCHEMA_VERSION = 38
#: First schema whose maintenance receipts carry ``decided_at``.
MAINTENANCE_DECISION_INSTANT_SCHEMA_VERSION = 38
# Oldest schema a deployment may stage explicitly instead of the latest.
MINIMUM_MIGRATION_TARGET = 35
# The v0.3 release is a coordinated schema/runtime cutover, so the runtime
# admits exactly the schema it was built against.  A wider window would be a
# false promise: reservation storage only arrived in schema 8, the live
# ``claim`` relation only disappeared in 10, and the reservation role
# taxonomy/overlap correction is 12 -- a client that passed a 5..11 handshake
# would fail on its first reservation call, which is worse than refusing to
# start.  Widen this deliberately, after a release that actually needs it.
# 13 makes the ingest/authority records immutable and the sprint->event
# relation RESTRICT; a 12 runtime has no reason to rely on either being absent.
# 14 makes a work decision the only writer of terminal status: a 13 runtime
# would set done directly and be refused by the schema's terminal guard.
# 15 freezes a Release on every execution reservation: a 14 runtime would
# reserve without one and leave decisions unbound to what was picked up.
# 16 lets a legacy done item take one re-mark decision: a 15 schema refuses
# it, so a runtime that offers the re-mark needs 16.
# 17 adds run/evidence/session-note storage and the write-tool idempotency
# ledger (agentops#2466, E2): a 16 runtime has no work.run.*/work.evidence.*/
# work.session-note.*/work.idempotency.* tables to serve those operations.
# 18 adds the exclusive durable work lease and its outcome reports
# (agentops#2520, E2b): a 17 authority has no work.lease.* tables, and an 18
# runtime cannot serve claims from a 17 authority.
# 19 adds the effect-intent store (agentops#2541, M2-1): an 18 authority has no
# work_effect_intent table to serve work.effect.* from, so a 19 runtime refuses
# it, and an 18 runtime refuses a 19 authority.
# 20 adds run continuation storage (agentops#2525, M1-5): a 19 authority has
# no run_predecessor table to record a predecessor in or read one back from.
# 21 freezes effect proposal Release references and immutable protected artifact
# verification bindings. A 20 writer cannot honor a required verification bar.
# 22 adds authenticated cooperative attempt authorizations and append-only
# consumption/report facts. Older runtimes cannot honor their one-use contract.
# 23 adds immutable run/invocation owner correlations and exact attempt receipts.
# 24 adds the exact readonly proposal-associated verification lookup index.
# 25 adds the agent directory and durable inbox (vuoro agent-directory-and-
# inbox contract v1): instances, declarations, observations, messages with a
# per-repository inbox_seq counter, and append-only receipts.
# 26 adds immutable structured transition approvals (work_approval): a 25
# authority has nowhere to record or read one, so a 26 runtime refuses it and
# a 25 runtime refuses a 26 authority.
# 27 adds owner-stored, digest-only run-scoped delegation credentials. Older
# runtimes do not publish or enforce the delegation operations.
# 28 adds the separate durable operator-request lifecycle. It does not mutate
# work status, effect acceptance, or agent-inbox v1 records.
# 29 binds each new work lease to the full item revision and current Release
# it observed. Legacy lease rows remain basis-unknown and cannot settle.
# 30 adds immutable principal continuation receipts without changing request
# event revisions or establishing runtime delivery.
# 31 adds only the exact currentness-read operation to the existing delegation
# CHECK. Older runtimes cannot publish/enforce that read-only scope.
# 32 adds the immutable recipient-binding ledger.
# 33 adds the private recipient-delivery ledger.
# 34 adds adjunct v2 capability revisions bound to an exact v1 declaration
# revision; the v1 directory and declaration tables remain unchanged.
# 35 records portable work restores and their source-only receipt history.
# 36 adds isolated historical material and manifest receipts. The storage is
# installed only where the deployment provisioned it; elsewhere the ledger
# advances without it, so later migrations never depend on an importer role.
# 37 adds dependency edges between repositories. A 36 runtime would report and
# start work such an edge still blocks, so it refuses a 37 authority.
# 38 adds the nullable database decision instant to maintenance receipts. The
# runtime still serves 32 and later: without the column it records none.
MINIMUM_SCHEMA_VERSION = 32
MAXIMUM_SCHEMA_VERSION = CURRENT_SCHEMA_VERSION
STARTUP_MODE_ENV = "SPRINTCTL_REMOTE_SCHEMA_MODE"
MIGRATION_LOCK_TIMEOUT_ENV = "SPRINTCTL_MIGRATION_LOCK_TIMEOUT"
READ_ONLY_STARTUP_MODE = "read-only"
OPERATOR_MIGRATE_STARTUP_MODE = "operator-migrate"

# One global schema is shared by every repository tenant.  The two-key lock is
# stable across releases and must be acquired before inspecting migration state.
SCHEMA_MIGRATION_LOCK_KEYS = (0x53505249, 0x4E544354)  # "SPRI", "NTCT"


class RemoteSchemaCompatibilityError(RuntimeError):
    """The remote schema cannot safely serve this work API."""


class RemoteSchemaMigrationError(RuntimeError):
    """The migration ledger is malformed or newer than this migrator."""


@dataclass(frozen=True, slots=True)
class SchemaState:
    version: int | None
    row_count: int


MAINTENANCE_BRIDGE_RELATIONS = (
    "maintenance_capability",
    "maintenance_capability_receipt",
    "maintenance_capability_recovery",
    "sprintctl_schema_capability",
)
MAINTENANCE_CATALOG_FINGERPRINT = "50c69cd0fbfe90d3fe704cacb2c269e8"
# The same store before receipts carried ``decided_at``.
PRE_DECISION_INSTANT_MAINTENANCE_CATALOG_FINGERPRINT = "e2fbaeb38769a8d0c41ffd2a8e49dd98"
LEGACY_SCHEMA6_MAINTENANCE_CATALOG_FINGERPRINT = "8972c8191c6612e057f1f2fa972f7a61"
MAINTENANCE_TRIGGER_FUNCTION_FINGERPRINT = "5d7ab6ecc35d3b82f5a2975ae7a672a739af36728cb61e7d4afb5c68d217b6f9"


def _value(row: Any, key: str, index: int = 0) -> Any:
    if row is None:
        return None
    if isinstance(row, Mapping):
        return row.get(key)
    return row[index]


def _read_schema_state(cur: Any) -> SchemaState:
    cur.execute("SELECT to_regclass('schema_version') AS relation")
    relation = _value(cur.fetchone(), "relation")
    if relation is None:
        return SchemaState(version=None, row_count=0)
    cur.execute(
        "SELECT COUNT(*) AS row_count, MIN(version) AS minimum_version, "
        "MAX(version) AS maximum_version FROM schema_version"
    )
    row = cur.fetchone()
    row_count = int(_value(row, "row_count") or 0)
    minimum = _value(row, "minimum_version", 1)
    maximum = _value(row, "maximum_version", 2)
    if row_count != 1 or minimum is None or maximum is None or minimum != maximum:
        raise RemoteSchemaMigrationError(
            "remote schema_version must contain exactly one unambiguous version row"
        )
    try:
        version = int(minimum)
    except (TypeError, ValueError) as exc:
        raise RemoteSchemaMigrationError(
            "remote schema_version contains a non-integer version"
        ) from exc
    return SchemaState(version=version, row_count=row_count)


def _read_maintenance_bridge(cur: Any, schema_version: int | None) -> dict[str, Any]:
    """Fingerprint the exact schema-qualified additive maintenance contract.

    The expected catalog follows the ledger, so a database is never accepted
    with the receipt layout of another schema version.
    """
    expected_fingerprint = (
        MAINTENANCE_CATALOG_FINGERPRINT
        if schema_version is not None
        and schema_version >= MAINTENANCE_DECISION_INSTANT_SCHEMA_VERSION
        else PRE_DECISION_INSTANT_MAINTENANCE_CATALOG_FINGERPRINT
    )
    cur.execute(
        "WITH names(name) AS (VALUES "
        "('maintenance_capability'),('maintenance_capability_receipt'),"
        "('maintenance_capability_recovery'),('sprintctl_schema_capability')), "
        "rels AS (SELECT count(*) AS relation_count FROM pg_class c "
        "JOIN pg_namespace n ON n.oid=c.relnamespace JOIN names ON names.name=c.relname "
        "WHERE n.nspname=current_schema() AND c.relkind='r'), "
        # pg_attribute rather than information_schema.columns: the latter hides
        # relations the caller holds no privilege on, so a least-privilege
        # runtime role would silently fingerprint a subset of the contract and
        # fail closed against a correctly migrated ledger.
        "cols AS (SELECT jsonb_agg(jsonb_build_array(c.relname,a.attname,a.attnum,"
        "format_type(a.atttypid,a.atttypmod),t.typname,"
        "CASE WHEN a.attnotnull THEN 'NO' ELSE 'YES' END,"
        "COALESCE(pg_get_expr(d.adbin,d.adrelid),'')) "
        "ORDER BY c.relname,a.attnum) v FROM pg_attribute a "
        "JOIN pg_class c ON c.oid=a.attrelid "
        "JOIN pg_namespace n ON n.oid=c.relnamespace "
        "JOIN names ON names.name=c.relname JOIN pg_type t ON t.oid=a.atttypid "
        "LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum "
        "WHERE n.nspname=current_schema() AND c.relkind='r' "
        "AND a.attnum>0 AND NOT a.attisdropped), "
        "cons AS (SELECT jsonb_agg(jsonb_build_array(c.relname,con.conname,con.contype,"
        "pg_get_constraintdef(con.oid,true)) ORDER BY c.relname,con.conname) v "
        "FROM pg_constraint con JOIN pg_class c ON c.oid=con.conrelid "
        "JOIN pg_namespace n ON n.oid=c.relnamespace JOIN names ON names.name=c.relname "
        "WHERE n.nspname=current_schema()), "
        "trigs AS (SELECT jsonb_agg(jsonb_build_array(c.relname,t.tgname,p.proname,"
        "t.tgenabled,t.tgtype) ORDER BY c.relname,t.tgname) v FROM pg_trigger t "
        "JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_proc p ON p.oid=t.tgfoid JOIN names ON names.name=c.relname "
        "WHERE n.nspname=current_schema() AND NOT t.tgisinternal) "
        "SELECT rels.relation_count, md5(jsonb_build_object('columns',cols.v,"
        "'constraints',cons.v,'triggers',trigs.v)::text) AS catalog_fingerprint "
        "FROM rels,cols,cons,trigs"
    )
    row = cur.fetchone()
    relation_count = int(_value(row, "relation_count") or 0)
    catalog_fingerprint = _value(row, "catalog_fingerprint", 1)
    cur.execute(
        "SELECT current_schema() AS expected_schema, n.nspname AS function_schema, "
        "p.prosrc AS function_body FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid=p.pronamespace WHERE p.oid = ("
        "SELECT CASE WHEN count(DISTINCT t.tgfoid)=1 THEN min(t.tgfoid) END "
        "FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
        "JOIN pg_namespace tn ON tn.oid=c.relnamespace "
        "WHERE tn.nspname=current_schema() AND c.relname IN "
        "('maintenance_capability_receipt','maintenance_capability_recovery') "
        "AND t.tgname IN ('maintenance_capability_receipt_immutable',"
        "'maintenance_capability_recovery_immutable') AND NOT t.tgisinternal)"
    )
    function_row = cur.fetchone()
    expected_schema = _value(function_row, "expected_schema")
    function_schema = _value(function_row, "function_schema", 1)
    function_body = _value(function_row, "function_body", 2)
    normalized_body = "".join(str(function_body or "").split())
    function_fingerprint = hashlib.sha256(normalized_body.encode()).hexdigest()
    marker_version = None
    if relation_count == len(MAINTENANCE_BRIDGE_RELATIONS):
        cur.execute(
            "SELECT version FROM sprintctl_schema_capability "
            "WHERE capability = 'maintenance-storage'"
        )
        marker_version = _value(cur.fetchone(), "version")
    function_exact = (
        function_schema == expected_schema
        and function_fingerprint == MAINTENANCE_TRIGGER_FUNCTION_FINGERPRINT
    )
    fully_present = (
        catalog_fingerprint == expected_fingerprint
        and function_exact
        and marker_version == 1
    )
    return {
        "schema_version": "sprintctl-maintenance-storage/v1",
        "available": fully_present,
        "complete": relation_count == 0 or fully_present,
        "relation_count": relation_count,
        "catalog_fingerprint": catalog_fingerprint,
        "expected_catalog_fingerprint": expected_fingerprint,
        "trigger_function_schema": function_schema,
        "expected_schema": expected_schema,
        "trigger_function_fingerprint": function_fingerprint,
        "expected_trigger_function_fingerprint": MAINTENANCE_TRIGGER_FUNCTION_FINGERPRINT,
        "marker_version": marker_version,
    }


def _is_legacy_schema6_maintenance_layout(layout: Mapping[str, Any]) -> bool:
    """Recognize only the exact 0.2.15 schema-6 layout lacking our marker."""
    return (
        layout["relation_count"] == 3
        and layout["catalog_fingerprint"]
        == LEGACY_SCHEMA6_MAINTENANCE_CATALOG_FINGERPRINT
        and layout["trigger_function_fingerprint"]
        == MAINTENANCE_TRIGGER_FUNCTION_FINGERPRINT
        and layout["trigger_function_schema"] == layout["expected_schema"]
        and layout["marker_version"] is None
    )


def compatibility_handshake(store: Any) -> dict[str, Any]:
    """Return read-only work API/schema compatibility data for service startup.

    A transaction this probe opens on an idle connection is ended here.  The
    Vuoro composition calls it on the service's shared runtime connection at
    startup; left open, that transaction made every later request look like
    it ran inside a caller's transaction, so none of them ended theirs and the
    connection sat idle in transaction holding locks for the pod's lifetime.
    """
    info = getattr(store.conn, "info", None)
    was_idle = info is not None and info.transaction_status == 0  # TransactionStatus.IDLE
    try:
        with store.conn.cursor() as cur:
            state = _read_schema_state(cur)
            maintenance = _read_maintenance_bridge(cur, state.version)
            from .run_invocation_schema import inspect_catalog
            run_invocation = inspect_catalog(cur)
            from .effect_verification_export_index import inspect_catalog as inspect_verification_index
            verification_index = inspect_verification_index(cur)
            from .agent_inbox_schema import inspect_catalog as inspect_agent_inbox
            agent_inbox = inspect_agent_inbox(cur)
            from .approval_schema import inspect_catalog as inspect_approval
            historical_storage = None
            if state.version is not None and state.version >= 36:
                from .historical_import_schema import inspect_catalog as inspect_historical
                historical_storage = inspect_historical(cur)
            approval = inspect_approval(
                cur,
                historical_guard=bool(historical_storage and historical_storage["available"]),
            )
            from .delegation_schema import inspect_catalog as inspect_delegation
            if state.version is not None and state.version >= 31:
                from . import work_currentness_schema
                delegation_store = work_currentness_schema.inspect_catalog(cur)
            else:
                delegation_store = inspect_delegation(cur)
            from .operator_request_schema import inspect_catalog as inspect_operator_requests
            operator_requests = inspect_operator_requests(cur)
            from .lease_basis_schema import inspect_catalog as inspect_lease_basis
            lease_basis = inspect_lease_basis(cur)
            from .continuation_receipt_schema import inspect_catalog as inspect_continuation_receipts
            continuation_receipts = inspect_continuation_receipts(cur)
            from .recipient_binding_schema import inspect_catalog as inspect_recipient_bindings
            recipient_bindings = inspect_recipient_bindings(cur)
            from .recipient_delivery_schema import inspect_catalog as inspect_recipient_deliveries
            recipient_deliveries = inspect_recipient_deliveries(cur)
            from .agent_capability_schema import inspect_catalog as inspect_agent_capabilities
            agent_capabilities = inspect_agent_capabilities(cur)
            cur.execute("SELECT to_regclass('work_archive_restore') IS NOT NULL AS available")
            archive_restore_available = bool(_value(cur.fetchone(), "available"))
            if state.version is not None and MINIMUM_SCHEMA_VERSION <= state.version < 36:
                # An empty preprovisioned namespace is allowed at the previous
                # coordinate. Populated history under an old ledger is not a
                # valid schema36 deployment and may not be silently served.
                cur.execute("""SELECT current_schema()='work' AND EXISTS(
                    SELECT 1 FROM pg_namespace n WHERE n.nspname='work_evidence'
                    AND (obj_description(n.oid,'pg_namespace') IS NOT NULL
                    OR EXISTS(SELECT 1 FROM pg_class c WHERE c.relnamespace=n.oid)
                    OR EXISTS(SELECT 1 FROM pg_proc p WHERE p.pronamespace=n.oid))
                ) AS historical_namespace_populated""")
                if _value(cur.fetchone(), "historical_namespace_populated"):
                    historical_storage = {"available": True, "complete": False, "catalog_fingerprint": None}
            from . import project_dep_schema
            project_deps_available = project_dep_schema.inspect(cur)["available"]
    finally:
        if was_idle:
            store.conn.rollback()
    compatible = (
        state.version is not None
        and MINIMUM_SCHEMA_VERSION <= state.version <= MAXIMUM_SCHEMA_VERSION
        and maintenance["available"]
        and maintenance["complete"]
        and run_invocation["complete"]
        and (state.version is None or state.version < 23 or run_invocation["available"])
        and verification_index["complete"]
        and (state.version is None or state.version < 24 or verification_index["available"])
        and agent_inbox["complete"]
        and (state.version is None or state.version < 25 or agent_inbox["available"])
        and approval["complete"]
        and (state.version is None or state.version < 26 or approval["available"])
        and delegation_store["complete"]
        and (state.version is None or state.version < 27 or delegation_store["available"])
        and operator_requests["complete"]
        and (state.version is None or state.version < 28 or operator_requests["available"])
        and lease_basis["complete"]
        and (state.version is None or state.version < 29 or lease_basis["available"])
        and recipient_bindings["complete"]
        and (state.version is None or state.version < 32 or recipient_bindings["available"])
        and recipient_deliveries["complete"]
        and (state.version is None or state.version < 33 or recipient_deliveries["available"])
        and agent_capabilities["complete"]
        and (state.version is None or state.version < 34 or agent_capabilities["available"])
        and (state.version is None or state.version < 35 or archive_restore_available)
        and (historical_storage is None or historical_storage["complete"])
        and (state.version is None or state.version < project_dep_schema.SCHEMA_VERSION or project_deps_available)
        and continuation_receipts["complete"]
        and (state.version is None or state.version < 30 or continuation_receipts["available"])
    )
    if state.version is None:
        reason = "schema-version-table-missing"
    elif state.version < MINIMUM_SCHEMA_VERSION:
        reason = "schema-too-old"
    elif state.version > MAXIMUM_SCHEMA_VERSION:
        reason = "schema-too-new"
    elif not maintenance["complete"]:
        reason = "maintenance-storage-partial"
    elif not maintenance["available"]:
        reason = "maintenance-storage-missing"
    elif not run_invocation["complete"]:
        reason = "run-invocation-storage-partial"
    elif state.version is not None and state.version >= 23 and not run_invocation["available"]:
        reason = "run-invocation-storage-missing"
    elif not verification_index["complete"]:
        reason = "verification-export-index-invalid"
    elif state.version is not None and state.version >= 24 and not verification_index["available"]:
        reason = "verification-export-index-missing"
    elif not agent_inbox["complete"]:
        reason = "agent-inbox-storage-partial"
    elif state.version is not None and state.version >= 25 and not agent_inbox["available"]:
        reason = "agent-inbox-storage-missing"
    elif not approval["complete"]:
        reason = "approval-storage-partial"
    elif state.version is not None and state.version >= 26 and not approval["available"]:
        reason = "approval-storage-missing"
    elif not delegation_store["complete"]:
        reason = "delegation-storage-partial"
    elif state.version is not None and state.version >= 27 and not delegation_store["available"]:
        reason = "delegation-storage-missing"
    elif not operator_requests["complete"]:
        reason = "operator-request-storage-partial"
    elif state.version is not None and state.version >= 28 and not operator_requests["available"]:
        reason = "operator-request-storage-missing"
    elif not lease_basis["complete"]:
        reason = "work-lease-basis-storage-partial"
    elif state.version is not None and state.version >= 29 and not lease_basis["available"]:
        reason = "work-lease-basis-storage-missing"
    elif not continuation_receipts["complete"]:
        reason = "continuation-receipt-storage-partial"
    elif state.version is not None and state.version >= 30 and not continuation_receipts["available"]:
        reason = "continuation-receipt-storage-missing"
    elif not recipient_bindings["complete"]:
        reason = "recipient-binding-storage-partial"
    elif state.version is not None and state.version >= 32 and not recipient_bindings["available"]:
        reason = "recipient-binding-storage-missing"
    elif not recipient_deliveries["complete"]:
        reason = "recipient-delivery-storage-partial"
    elif state.version is not None and state.version >= 33 and not recipient_deliveries["available"]:
        reason = "recipient-delivery-storage-missing"
    elif not agent_capabilities["complete"]:
        reason = "agent-capability-storage-partial"
    elif state.version is not None and state.version >= 34 and not agent_capabilities["available"]:
        reason = "agent-capability-storage-missing"
    elif state.version >= 35 and not archive_restore_available:
        reason = "work-archive-restore-storage-missing"
    elif historical_storage is not None and not historical_storage["complete"]:
        reason = (
            "historical-import-storage-invalid"
            if historical_storage["available"]
            else "historical-import-storage-missing"
        )
    elif state.version >= project_dep_schema.SCHEMA_VERSION and not project_deps_available:
        reason = "project-dependency-storage-missing"
    else:
        reason = None
    return {
        "schema_version": "sprintctl-work-compatibility/v1",
        "work_api_version": WORK_API_VERSION,
        "remote_schema": {
            "actual": state.version,
            "minimum": MINIMUM_SCHEMA_VERSION,
            "maximum": MAXIMUM_SCHEMA_VERSION,
        },
        "compatible": compatible,
        "reason": reason,
        "capabilities": {
            "maintenance_storage": maintenance,
            "run_invocation_storage": {
                "schema_version": "sprintctl-run-invocation-storage/v1",
                **run_invocation,
            },
            "agent_inbox_storage": {
                "schema_version": "sprintctl-agent-inbox-storage/v1",
                **agent_inbox,
            },
            "approval_storage": {
                "schema_version": "sprintctl-approval-storage/v1",
                **approval,
            },
            "delegation_storage": {
                "schema_version": "sprintctl-run-delegation-storage/v1",
                **delegation_store,
            },
            "operator_request_storage": {
                "schema_version": "operator-request-storage/v1",
                **operator_requests,
            },
            "work_lease_basis_storage": lease_basis,
            "continuation_receipt_storage": continuation_receipts,
            "recipient_binding_storage": recipient_bindings,
            "recipient_delivery_storage": recipient_deliveries,
            "agent_capability_storage": {
                "schema_version": "sprintctl-agent-capability-storage/v1",
                **agent_capabilities,
            },
            **({"historical_import_storage": historical_storage} if historical_storage is not None else {}),
            "repository_ingest_cursor": {
                "schema_version": "sprintctl-repository-ingest-cursor/v1",
                "scope": "repository",
                "contiguous": True,
            }
        },
    }


def stage_schema5_maintenance_bridge(store: Any) -> dict[str, Any]:
    """Install the additive v5 maintenance store without advancing the ledger.

    This is deployment-owned DDL.  Runtime startup never calls this function.
    """
    from . import pg as _pg

    try:
        with store.conn.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(%s, %s)",
                SCHEMA_MIGRATION_LOCK_KEYS,
            )
            state = _read_schema_state(cur)
            if state.version != 5:
                raise RemoteSchemaMigrationError(
                    "maintenance bridge staging requires exact schema version 5"
                )
            before = _read_maintenance_bridge(cur, state.version)
            if not before["complete"]:
                raise RemoteSchemaMigrationError(
                    "refusing to repair a partial maintenance storage bridge"
                )
            if not before["available"]:
                _pg._apply_schema_version_6(cur)
        store.conn.commit()
    except Exception:
        store.conn.rollback()
        raise
    handshake = compatibility_handshake(store)
    store.conn.rollback()
    # Verify what this function actually installed.  Full runtime
    # compatibility is deliberately *not* the post-condition: since the v0.3
    # cutover a schema-5 database is below the supported floor even with a
    # perfect maintenance bridge, and it still has to be migrated forward.
    maintenance = handshake["capabilities"]["maintenance_storage"]
    if not (maintenance["available"] and maintenance["complete"]):
        raise RemoteSchemaMigrationError("staged maintenance bridge is incomplete")
    return {
        "schema_version": "sprintctl-schema5-maintenance-bridge-result/v1",
        "remote_schema": 5,
        "installed": not before["available"],
        "compatibility": handshake,
    }


def require_compatible_schema(store: Any) -> dict[str, Any]:
    """Fail closed unless the remote schema is supported; never run DDL."""
    handshake = compatibility_handshake(store)
    if handshake["compatible"]:
        return handshake
    schema = handshake["remote_schema"]
    actual = "missing" if schema["actual"] is None else str(schema["actual"])
    raise RemoteSchemaCompatibilityError(
        "remote work schema is incompatible "
        f"(actual={actual}, supported={schema['minimum']}..{schema['maximum']}, "
        f"reason={handshake['reason']}); an authorized migration job must run first"
    )


def migrate_schema(store: Any, *, target_version: int | None = None) -> dict[str, Any]:
    """Apply canonical migrations through an explicit supported target (latest by default)."""
    target = CURRENT_SCHEMA_VERSION if target_version is None else target_version
    if type(target) is not int or not MINIMUM_MIGRATION_TARGET <= target <= CURRENT_SCHEMA_VERSION:
        raise RemoteSchemaMigrationError("unsupported explicit migration target")
    # Checked here because the server would quote an invalid value in its error.
    lock_timeout = os.environ.get(MIGRATION_LOCK_TIMEOUT_ENV, "5s")
    if not re.fullmatch(r"\s*\d{1,9}(\.\d{1,6})?\s*(us|ms|s|min|h|d)?\s*", lock_timeout):
        raise RemoteSchemaMigrationError(f"invalid {MIGRATION_LOCK_TIMEOUT_ENV}; expected a duration such as 5s")
    # Import lazily so importing the runtime compatibility probe never imports
    # or executes the DDL-bearing PostgreSQL backend module.
    from . import pg as _pg

    applied: list[int] = []
    starting_version: int | None = None
    refolded: dict[str, int] | None = None
    try:
        with store.conn.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(%s, %s)",
                SCHEMA_MIGRATION_LOCK_KEYS,
            )
            # Only after the advisory lock, so concurrent migrators still
            # serialize.  A DDL lock that cannot be had quickly fails the
            # migration instead of queueing every served query behind it; the
            # deployment Job retries.
            cur.execute(
                "SELECT set_config('lock_timeout', %s, true)",
                (lock_timeout,),
            )
            state = _read_schema_state(cur)
            starting_version = state.version
            if state.version is None:
                cur.execute(_pg.PG_DDL)
                state = _read_schema_state(cur)
            if state.version is None or state.version < 1:
                raise RemoteSchemaMigrationError(
                    "remote schema migration could not establish version 1"
                )
            if state.version > target:
                raise RemoteSchemaMigrationError(
                    "remote schema is newer than this migration target "
                    f"(actual={state.version}, target={target})"
                )
            if state.version == 6:
                layout = _read_maintenance_bridge(cur, state.version)
                if _is_legacy_schema6_maintenance_layout(layout):
                    # 0.2.15 installed the complete maintenance store before
                    # the explicit capability marker existed. The deployment
                    # migrator may add only that mechanically recognized marker;
                    # runtime startup still never repairs schema state.
                    _pg._apply_schema_version_6(cur)
                elif not layout["complete"]:
                    raise RemoteSchemaMigrationError(
                        "schema 6 has an unrecognized partial maintenance layout"
                    )
            if state.version < 2:
                # The legacy version-1 bootstrap accumulated idempotent DDL
                # without advancing its ledger.  Reapplying the canonical DDL
                # plus the bounded upgrade statements normalizes every known
                # v1 deployment before advancing the version exactly once.
                cur.execute(_pg.PG_DDL)
                _pg._apply_schema_version_2(cur)
                cur.execute("UPDATE schema_version SET version = %s", (2,))
                applied.append(2)
                state = SchemaState(version=2, row_count=1)
            if state.version < 3:
                _pg._apply_schema_version_3(cur)
                cur.execute("UPDATE schema_version SET version = %s", (3,))
                applied.append(3)
            if state.version < 4:
                _pg._apply_schema_version_4(cur)
                cur.execute("UPDATE schema_version SET version = %s", (4,))
                applied.append(4)
                state = SchemaState(version=4, row_count=1)
            if state.version < 5:
                _pg._apply_schema_version_5(cur)
                cur.execute("UPDATE schema_version SET version = %s", (5,))
                applied.append(5)
                state = SchemaState(version=5, row_count=1)
            if state.version < 6:
                _pg._apply_schema_version_6(cur)
                cur.execute("UPDATE schema_version SET version = %s", (6,))
                applied.append(6)
                state = SchemaState(version=6, row_count=1)
            if state.version < 7:
                _pg._apply_schema_version_7(cur)
                cur.execute("UPDATE schema_version SET version = %s", (7,))
                applied.append(7)
                state = SchemaState(version=7, row_count=1)
            if state.version < 8:
                _pg._apply_schema_version_8(cur)
                cur.execute("UPDATE schema_version SET version = %s", (8,))
                applied.append(8)
                state = SchemaState(version=8, row_count=1)
            if state.version < 9:
                _pg._apply_schema_version_9(cur)
                cur.execute("UPDATE schema_version SET version = %s", (9,))
                applied.append(9)
                state = SchemaState(version=9, row_count=1)
            if state.version < 10:
                _pg._apply_schema_version_10(cur)
                cur.execute("UPDATE schema_version SET version = %s", (10,))
                applied.append(10)
                state = SchemaState(version=10, row_count=1)
            if state.version < 11:
                _pg._apply_schema_version_11(cur)
                cur.execute("UPDATE schema_version SET version = %s", (11,))
                applied.append(11)
                state = SchemaState(version=11, row_count=1)
            if state.version < 12:
                _pg._apply_schema_version_12(cur)
                cur.execute("UPDATE schema_version SET version = %s", (12,))
                applied.append(12)
                state = SchemaState(version=12, row_count=1)
            if state.version < 13:
                _pg._apply_schema_version_13(cur)
                cur.execute("UPDATE schema_version SET version = %s", (13,))
                applied.append(13)
                state = SchemaState(version=13, row_count=1)
            if state.version < 14:
                _pg._apply_schema_version_14(cur)
                cur.execute("UPDATE schema_version SET version = %s", (14,))
                applied.append(14)
                state = SchemaState(version=14, row_count=1)
            else:
                # Already at 14 or later: re-run only the idempotent receipt
                # fold, so a second migrate after a rolling deploy folds what
                # an old pod wrote in the window.  No DDL is re-applied.
                refolded = _pg._fold_capability_receipts(cur)
            if state.version < 15:
                _pg._apply_schema_version_15(cur)
                cur.execute("UPDATE schema_version SET version = %s", (15,))
                applied.append(15)
            if state.version < 16:
                _pg._apply_schema_version_16(cur)
                cur.execute("UPDATE schema_version SET version = %s", (16,))
                applied.append(16)
            if state.version < 17:
                _pg._apply_schema_version_17(cur)
                cur.execute("UPDATE schema_version SET version = %s", (17,))
                applied.append(17)
            if state.version < 18:
                _pg._apply_schema_version_18(cur)
                cur.execute("UPDATE schema_version SET version = %s", (18,))
                applied.append(18)
            if state.version < 19:
                _pg._apply_schema_version_19(cur)
                cur.execute("UPDATE schema_version SET version = %s", (19,))
                applied.append(19)
            if state.version < 20:
                _pg._apply_schema_version_20(cur)
                cur.execute("UPDATE schema_version SET version = %s", (20,))
                applied.append(20)
            if state.version < 21:
                _pg._apply_schema_version_21(cur)
                cur.execute("UPDATE schema_version SET version = %s", (21,))
                applied.append(21)
            if state.version < 22:
                _pg._apply_schema_version_22(cur)
                cur.execute("UPDATE schema_version SET version = %s", (22,))
                applied.append(22)
                state = SchemaState(version=22, row_count=1)
            if state.version < 23:
                _pg._apply_schema_version_23(cur)
                cur.execute("UPDATE schema_version SET version = %s", (23,))
                applied.append(23)
                state = SchemaState(version=23, row_count=1)
            if state.version < 24:
                _pg._apply_schema_version_24(cur)
                cur.execute("UPDATE schema_version SET version = %s", (24,))
                applied.append(24)
                state = SchemaState(version=24, row_count=1)
            if state.version < 25:
                _pg._apply_schema_version_25(cur)
                cur.execute("UPDATE schema_version SET version = %s", (25,))
                applied.append(25)
                state = SchemaState(version=25, row_count=1)
            if state.version < 26:
                _pg._apply_schema_version_26(cur)
                cur.execute("UPDATE schema_version SET version = %s", (26,))
                applied.append(26)
                state = SchemaState(version=26, row_count=1)
            if state.version < 27:
                from . import delegation_schema
                delegation_schema.install(cur)
                cur.execute("UPDATE schema_version SET version = %s", (27,))
                applied.append(27)
                state = SchemaState(version=27, row_count=1)
            if state.version < 28:
                _pg._apply_schema_version_28(cur)
                cur.execute("UPDATE schema_version SET version = %s", (28,))
                applied.append(28)
            if state.version < 29:
                _pg._apply_schema_version_29(cur)
                cur.execute("UPDATE schema_version SET version = %s", (29,))
                applied.append(29)
            if state.version < 30:
                from .continuation_receipt_schema import install
                install(cur)
                cur.execute("UPDATE schema_version SET version = %s", (30,))
                applied.append(30)
            if state.version < 31:
                from .work_currentness_schema import install
                install(cur)
                cur.execute("UPDATE schema_version SET version = %s", (31,))
                applied.append(31)
            if state.version < 32:
                from .recipient_binding_schema import install
                install(cur)
                cur.execute("UPDATE schema_version SET version = %s", (32,))
                applied.append(32)
                state = SchemaState(version=32, row_count=1)
            if state.version < 33:
                from .recipient_delivery_schema import install
                install(cur)
                cur.execute("UPDATE schema_version SET version = %s", (33,))
                applied.append(33)
                state = SchemaState(version=33, row_count=1)
            if state.version < 34:
                from .agent_capability_schema import install
                install(cur)
                cur.execute("UPDATE schema_version SET version = %s", (34,))
                applied.append(34)
            if state.version < 35:
                from .work_archive_schema import install
                install(cur)
                cur.execute("UPDATE schema_version SET version = %s", (35,))
                applied.append(35)
            if target >= 36:
                from . import historical_import_schema as historical

                # Also runs above 36: a deployment may provision historical
                # import long after its ledger passed this version.
                installed = historical.install_if_provisioned(cur)
                if state.version < 36:
                    cur.execute("UPDATE schema_version SET version = %s", (36,))
                    applied.append(36)
                if installed and not compatibility_handshake(store)["compatible"]:
                    # Qualify the whole owner catalog while the DDL can still
                    # roll back: the store adds triggers to existing tables.
                    raise RemoteSchemaMigrationError(
                        "historical import storage failed the complete owner compatibility check"
                    )
            if target >= 37 and state.version < 37:
                from .project_dep_schema import install
                install(cur)
                cur.execute("UPDATE schema_version SET version = %s", (37,))
                applied.append(37)
            if target >= 38 and state.version < 38:
                _pg._apply_maintenance_decision_instant(cur)
                cur.execute("UPDATE schema_version SET version = %s", (38,))
                applied.append(38)
        store.conn.commit()
    except Exception:
        store.conn.rollback()
        raise

    handshake = compatibility_handshake(store)
    # Release the read-only probe transaction before returning the connection
    # to a long-lived service or migration runner.
    store.conn.rollback()
    if not handshake["compatible"]:
        raise RemoteSchemaMigrationError(
            "migration committed but the resulting schema is not compatible"
        )
    store.remote_schema_version = target
    return {
        "schema_version": "sprintctl-remote-migration-result/v1",
        "from_version": starting_version,
        "to_version": target,
        "applied_versions": applied,
        "capability_receipts_refolded": refolded,
        "compatibility": handshake,
    }


def startup_schema_handshake(
    store: Any,
    environ: Mapping[str, str],
) -> dict[str, Any]:
    """Apply the explicit rollout mode, then require a compatible schema."""
    mode = environ.get(STARTUP_MODE_ENV, READ_ONLY_STARTUP_MODE)
    if mode == OPERATOR_MIGRATE_STARTUP_MODE:
        migrate_schema(store)
    elif mode != READ_ONLY_STARTUP_MODE:
        raise RemoteSchemaCompatibilityError(
            f"invalid {STARTUP_MODE_ENV}; expected "
            f"{READ_ONLY_STARTUP_MODE!r} or {OPERATOR_MIGRATE_STARTUP_MODE!r}"
        )
    handshake = require_compatible_schema(store)
    store.remote_schema_version = handshake["remote_schema"]["actual"]
    store.conn.rollback()
    return handshake
