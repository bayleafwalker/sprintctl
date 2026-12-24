"""Safety helpers for destructive PostgreSQL integration tests.

The integration suite is intentionally stricter than the production client:
it only accepts a dedicated, non-privileged role that owns a database whose
name and server-side comment explicitly identify it as disposable.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

TEST_REPO_PREFIX = "itest-"
TEST_ROLE_PREFIX = "sprintctl_test_"
TEST_DATABASE_PREFIX = "sprintctl_test_"
DISPOSABLE_DATABASE_COMMENT = "sprintctl:disposable-integration-test"
REPO_TABLES = (
    "operator_request_recipient_binding",
    # Schema 34: adjunct capabilities restrict the v1 declaration revision.
    "work_archive_restore",
    "agent_capability_revision",
    "operator_continuation_receipt",
    # Schema 28: request event and dependant history before the request row.
    "operator_request_event",
    "operator_request_dependant",
    "operator_request",
    # Schema 27: owner delegation rows restrict both their run and creator.
    "work_run_delegation",
    # Schema 26 (approvals): append-only, RESTRICT on run; before run.
    "work_approval",
    # Schema 25 (agent directory and inbox): append-only children first.
    "agent_message_receipt",
    "agent_message",
    "agent_inbox_counter",
    "agent_observation",
    "agent_declaration_revision",
    "agent_instance",
    # M2-1 (agentops#2541): effect intents cascade from their item and run;
    # listed first for the same reason.
    "work_effect_intent",
    # E2b (agentops#2520): outcome reports cascade from their lease and
    # leases from their item and run; listed first for the same reason.
    "work_outcome_report",
    "work_lease",
    "work_run_invocation_attempt",
    "work_run_invocation_binding",
    # E2 (agentops#2466): the ledger carries no FK to run, session_note and
    # evidence_item cascade from run (ON DELETE CASCADE), but are listed
    # explicitly first so scope cleanup does not depend on the cascade.
    "work_idempotency_ledger",
    # agentops#2525: continuation links cascade from both runs; listed
    # before run for the same reason.
    "run_predecessor",
    "session_note",
    "evidence_item",
    "run",
    "maintenance_resource_event",
    "maintenance_resource",
    "maintenance_capability_recovery",
    "maintenance_capability_receipt",
    "maintenance_capability",
    "terminal_recovery_audit",
    "terminal_recovery_ledger",
    "authority_decision",
    "ingest_record",
    "ingest_stream",
    "ingest_repo_cursor",
    "recovery_record",
    "project_dep",
    "dep",
    "ref",
    # reservation cascades from work_item, but claim_history does not:
    # CREATE TABLE ... LIKE copies checks and indexes, never foreign keys.
    # Both are listed explicitly so scope cleanup does not depend on which
    # of them happens to carry a cascade.
    "reservation",
    "claim_history",
    "release_commit",
    "work_release",
    "work_legacy_evidence",
    "work_decision",
    "event",
    "work_item",
    "track",
    "sprint",
)


class UnsafePostgresTestTarget(RuntimeError):
    """The configured PostgreSQL target is not unquestionably disposable."""


@dataclass(frozen=True)
class PostgresTestIdentity:
    database_name: str
    role_name: str
    database_owner: str
    database_comment: str | None
    role_superuser: bool
    role_create_db: bool
    role_create_role: bool
    role_replication: bool
    role_bypass_rls: bool


def validate_disposable_identity(identity: PostgresTestIdentity) -> None:
    """Reject identities that do not meet the dedicated test-role contract."""
    violations: list[str] = []
    if not _has_test_name(identity.database_name, TEST_DATABASE_PREFIX):
        violations.append(
            "database name must be 'sprintctl_test' or start with "
            f"{TEST_DATABASE_PREFIX!r}"
        )
    if not _has_test_name(identity.role_name, TEST_ROLE_PREFIX):
        violations.append(
            "role name must be 'sprintctl_test' or start with "
            f"{TEST_ROLE_PREFIX!r}"
        )
    if identity.database_owner != identity.role_name:
        violations.append("the test role must own the test database")
    if identity.database_comment != DISPOSABLE_DATABASE_COMMENT:
        violations.append(
            "database comment must be " + repr(DISPOSABLE_DATABASE_COMMENT)
        )
    elevated = [
        name
        for name, enabled in (
            ("SUPERUSER", identity.role_superuser),
            ("CREATEDB", identity.role_create_db),
            ("CREATEROLE", identity.role_create_role),
            ("REPLICATION", identity.role_replication),
            ("BYPASSRLS", identity.role_bypass_rls),
        )
        if enabled
    ]
    if elevated:
        violations.append("test role has elevated attributes: " + ", ".join(elevated))
    if violations:
        raise UnsafePostgresTestTarget(
            "refusing destructive PostgreSQL integration tests: " + "; ".join(violations)
        )


def _has_test_name(value: str, prefix: str) -> bool:
    return value == prefix.removesuffix("_") or value.startswith(prefix)


def inspect_disposable_identity(conn: Any) -> PostgresTestIdentity:
    """Read role and database safety facts from the connected PostgreSQL server."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                current_database()::text AS database_name,
                current_user::text AS role_name,
                pg_get_userbyid(database_row.datdba)::text AS database_owner,
                shobj_description(database_row.oid, 'pg_database') AS database_comment,
                role_row.rolsuper AS role_superuser,
                role_row.rolcreatedb AS role_create_db,
                role_row.rolcreaterole AS role_create_role,
                role_row.rolreplication AS role_replication,
                role_row.rolbypassrls AS role_bypass_rls
            FROM pg_database AS database_row
            JOIN pg_roles AS role_row ON role_row.rolname = current_user
            WHERE database_row.datname = current_database()
            """
        )
        row = cur.fetchone()
    if row is None:
        raise UnsafePostgresTestTarget(
            "refusing destructive PostgreSQL integration tests: server identity is unavailable"
        )
    return PostgresTestIdentity(**dict(row))


def assert_disposable_connection(conn: Any) -> PostgresTestIdentity:
    """Validate server-side identity before any schema or test-data mutation."""
    identity = inspect_disposable_identity(conn)
    validate_disposable_identity(identity)
    return identity


def new_test_repo_id(label: str = "scope") -> str:
    """Mint a recognizable repository scope that the server guard protects."""
    normalized = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "scope"
    return f"{TEST_REPO_PREFIX}{normalized}-{uuid4().hex[:12]}"


def new_test_repo_uuid() -> str:
    """Return a canonical tenant id for contracts that intentionally require UUIDs."""
    return str(uuid4())


def cleanup_test_repositories(conn: Any, repo_ids: Iterable[str]) -> dict[str, Any]:
    """Delete registered test scopes and prove that no rows remain.

    The connection is revalidated immediately before deletion so this helper
    cannot be reused as an arbitrary production cleanup primitive.
    """
    identity = assert_disposable_connection(conn)
    scopes = sorted(set(repo_ids))
    def safe_scope(repo_id: str) -> bool:
        if repo_id.startswith(TEST_REPO_PREFIX):
            return True
        try:
            UUID(repo_id)
        except ValueError:
            return False
        return True
    invalid = [repo_id for repo_id in scopes if not safe_scope(repo_id)]
    if invalid:
        raise UnsafePostgresTestTarget(
            "refusing cleanup of non-test repository scopes: " + ", ".join(invalid)
        )

    deleted_rows = {table: 0 for table in REPO_TABLES}
    remaining_rows = {table: 0 for table in REPO_TABLES}
    try:
        with conn.cursor() as cur:
            # Production evidence is deliberately undeletable.  This helper is
            # the sole exception: it has just revalidated the dedicated,
            # commented disposable database and constrained every repo scope.
            # ALTER TABLE is transactional, so any failure restores the
            # triggers when the transaction rolls back.
            immutable_tables = (
                "maintenance_capability_receipt",
                "maintenance_capability_recovery",
                "authority_decision",
                "ingest_record",
                "work_decision",
                "work_legacy_evidence",
                "work_release",
                "release_commit",
                "agent_message_receipt",
                "agent_message",
                "agent_observation",
                "agent_capability_revision",
                "agent_declaration_revision",
                "agent_instance",
                "operator_request_event",
                "operator_continuation_receipt",
                "work_approval",
                "work_run_delegation",
                "run_predecessor",
            )
            for table in immutable_tables:
                cur.execute("SELECT to_regclass(%s) AS relation", (table,))
                if cur.fetchone()["relation"] is None:
                    continue
                cur.execute(f"ALTER TABLE {table} DISABLE TRIGGER USER")
            for table in REPO_TABLES:
                cur.execute("SELECT to_regclass(%s) AS relation", (table,))
                if cur.fetchone()["relation"] is None:
                    continue
                cur.execute(
                    f"DELETE FROM {table} WHERE repo_id = ANY(%s)",
                    (scopes,),
                )
                deleted_rows[table] = cur.rowcount
            # Decision foreign keys are deferred; settle them before the
            # triggers can be re-enabled.
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            for table in immutable_tables:
                cur.execute("SELECT to_regclass(%s) AS relation", (table,))
                if cur.fetchone()["relation"] is None:
                    continue
                cur.execute(f"ALTER TABLE {table} ENABLE TRIGGER USER")
            for table in REPO_TABLES:
                cur.execute("SELECT to_regclass(%s) AS relation", (table,))
                if cur.fetchone()["relation"] is None:
                    continue
                cur.execute(
                    f"SELECT count(*) AS count FROM {table} WHERE repo_id = ANY(%s)",
                    (scopes,),
                )
                remaining_rows[table] = int(cur.fetchone()["count"])
        if any(remaining_rows.values()):
            raise RuntimeError("PostgreSQL integration-test cleanup left repository rows behind")
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "schema_version": "sprintctl-pg-cleanup/v1",
        "cleanup_completed": True,
        "database": identity.database_name,
        "role": identity.role_name,
        "repo_ids": scopes,
        "deleted_rows": deleted_rows,
        "remaining_rows": remaining_rows,
    }


CLEANUP_REPORT_SCHEMA = "sprintctl-pg-cleanup/v2"
CLEANUP_REPORT_ENV = "SPRINTCTL_TEST_PG_CLEANUP_REPORT"


def append_cleanup_record(path: str | Path, record: dict[str, Any]) -> None:
    """Append one JSON Lines evidence record to the cleanup report.

    The report is cumulative: every fixture appends a ``started`` record at
    setup and a ``finished`` record at teardown. Each record is one write to an
    ``O_APPEND`` file and is fsynced so a hard kill keeps what was reported.
    """
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True) + "\n"
    with destination.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _current_test_nodeid() -> str:
    """Nodeid of the running test, for cleanups that happen inside a test body."""
    current = os.environ.get("PYTEST_CURRENT_TEST", "")
    return current.rsplit(" (", 1)[0] or "unknown"


class FixtureCleanup:
    """One fixture's cleanup evidence: a ``started`` record now, a ``finished`` one later.

    Every fixture cleanup goes through :meth:`cleanup`, which wraps
    :func:`cleanup_test_repositories` and records its outcome, or
    ``cleanup_completed: false`` plus ``error_type`` when it raises. Records are
    keyed by (``nodeid``, ``fixture``). Nothing is written when the report
    environment variable is unset.
    """

    def __init__(self, fixture: str, nodeid: str | None = None, report_path: str | Path | None = None):
        self.fixture = fixture
        self.nodeid = nodeid or _current_test_nodeid()
        if report_path is None:
            report_path = os.environ.get(CLEANUP_REPORT_ENV) or None
        self.report_path = report_path
        self._write("started", {})

    def _write(self, event: str, fields: dict[str, Any]) -> None:
        if self.report_path is None:
            return
        append_cleanup_record(
            self.report_path,
            {
                **fields,
                "schema_version": CLEANUP_REPORT_SCHEMA,
                "event": event,
                "nodeid": self.nodeid,
                "fixture": self.fixture,
            },
        )

    def cleanup(self, conn: Any, repo_ids: Iterable[str]) -> dict[str, Any]:
        """Delete ``repo_ids``, record the outcome, and re-raise any failure."""
        scopes = sorted(set(repo_ids))
        try:
            report = cleanup_test_repositories(conn, scopes)
        except Exception as exc:
            self._write(
                "finished",
                {"cleanup_completed": False, "error_type": type(exc).__name__, "repo_ids": scopes},
            )
            raise
        self._write("finished", report)
        return report


def identity_as_dict(identity: PostgresTestIdentity) -> dict[str, Any]:
    """Return a JSON-friendly identity for diagnostics without connection data."""
    return asdict(identity)


# ---------------------------------------------------------------------------
# Agent inbox test clock (schema 25).  Test support only.  The owner honours
# sprintctl.agent_inbox_pg.TEST_CLOCK_SETTING only after one of these hooks has
# switched agent_inbox_pg._TEST_CLOCK_ENABLED on in this process, and only on a
# database commented DISPOSABLE_DATABASE_COMMENT; a session setting alone
# (connection options, PGOPTIONS, ALTER ROLE/DATABASE SET) is ignored.  The
# setting is per connection (session) and follows the transaction: commit
# after calling, as for any other write.
# ---------------------------------------------------------------------------

def _scalar(row: Any) -> Any:
    return next(iter(row.values())) if isinstance(row, dict) else row[0]


def freeze_inbox_clock(store: Any, at: Any = None) -> str:
    """Freeze the inbox owner's clock for ``store``'s session at ``at``
    (a datetime or RFC 3339 string; default: now, truncated to the second).
    Returns the frozen instant as PostgreSQL renders it."""
    from . import agent_inbox_pg
    from .agent_inbox_pg import TEST_CLOCK_SETTING

    agent_inbox_pg._TEST_CLOCK_ENABLED = True

    with store.conn.cursor() as cur:
        cur.execute(
            "SELECT set_config(%s, COALESCE(%s::timestamptz, date_trunc('second', clock_timestamp()))::text,"
            " false)",
            (TEST_CLOCK_SETTING, None if at is None else str(at)),
        )
        return _scalar(cur.fetchone())


def shift_inbox_clock(store: Any, seconds: float) -> str:
    """Advance the inbox owner's clock for ``store``'s session by ``seconds``.

    The first call freezes the clock (at now, truncated to the second) before
    advancing it, so later evaluations differ by exactly the shifts applied.
    """
    from . import agent_inbox_pg
    from .agent_inbox_pg import TEST_CLOCK_SETTING

    agent_inbox_pg._TEST_CLOCK_ENABLED = True

    with store.conn.cursor() as cur:
        cur.execute(
            "SELECT set_config(%s, (COALESCE(NULLIF(current_setting(%s, true), '')::timestamptz,"
            " date_trunc('second', clock_timestamp())) + make_interval(secs => %s))::text, false)",
            (TEST_CLOCK_SETTING, TEST_CLOCK_SETTING, float(seconds)),
        )
        return _scalar(cur.fetchone())


def release_inbox_clock(store: Any) -> None:
    """Return ``store``'s session to the owner's real clock."""
    from .agent_inbox_pg import TEST_CLOCK_SETTING

    with store.conn.cursor() as cur:
        cur.execute("SELECT set_config(%s, '', false)", (TEST_CLOCK_SETTING,))
