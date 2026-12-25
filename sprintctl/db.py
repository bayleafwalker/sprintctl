import json
import os
import posixpath
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse
from uuid import uuid4

from . import contracts as _contracts
from . import backlogcore as _backlogcore
from . import maintaincore as _maintaincore
from . import decisions as _decisions
from . import depcore as _depcore
from . import dispatchcore as _dispatchcore
from . import eventcore as _eventcore
from . import refcore as _refcore
from . import releases as _releases
from . import releasecore as _releasecore
from . import rows as _rows
from . import sprintcore as _sprintcore
from . import trackcore as _trackcore
from . import unbound as _unbound
from . import obligationscore as _obligationscore
from . import workitemcore as _workitemcore
from . import write_scope as _write_scope
from . import reservationcore as _reservationcore
from . import reservation as _reservation
from . import reservation_policy as _policy
from .eventcore import (
    KNOWLEDGE_EVENT_TYPES,
    TAKEUP_EVENT_TYPES,
    _decode_event_payload,
    _takeup_actor_key,
    _takeup_key,
    process_takeup_events,
)
from .workitemcore import (
    PRIORITY_MAX,
    PRIORITY_MIN,
    EditConflict,
    StatusConflict,
    _description_revision,
    effective_priority,
    item_status_revision,
    validate_item_edit_revision,
    validate_item_status_revision,
    validate_priority,
    validate_work_item_description,
)


_WAL_BUSY_RETRY_DELAYS_SECONDS = (0.01, 0.02, 0.04, 0.08)


class InvalidTransition(ValueError):
    pass


VALID_TRANSITIONS: dict[str, set[str]] = {
    "pending": {"active"},
    "active": {"done", "blocked", "pending"},
    "done": set(),
    "blocked": {"active", "pending"},
}

#: Reasons accepted on an active/blocked -> pending release transition.  A
#: release without one of these is unattributable rework and is refused --
#: the ready queue and lane metrics both depend on knowing why an item came
#: back rather than merely that it did.
RELEASE_REASONS: tuple[str, ...] = ("rework", "partial", "abandoned")

SPRINT_TRANSITIONS: dict[str, set[str]] = {
    "planned": {"active"},
    "active": {"closed"},
    "closed": set(),
}

SPRINT_KINDS = ("active_sprint", "backlog", "archive")

# Single source of truth for the local schema version; init_db() must end by
# migrating to exactly this version, and doctor compares databases against it.
CURRENT_SCHEMA_VERSION = 26
RESERVATION_ROLES = _reservation.ROLES
DEFAULT_RESERVATION_ROLE = _reservation.DEFAULT_ROLE
ReservationConflict = _reservation.ReservationConflict

_MIGRATIONS: list[str] = [
    # Migration 1: initial schema
    """
    CREATE TABLE IF NOT EXISTS sprint (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        name        TEXT    NOT NULL,
        goal        TEXT    NOT NULL DEFAULT '',
        start_date  TEXT    NOT NULL,
        end_date    TEXT    NOT NULL,
        status      TEXT    NOT NULL DEFAULT 'planned'
                            CHECK (status IN ('active', 'closed', 'planned')),
        created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );

    CREATE TABLE IF NOT EXISTS track (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        sprint_id   INTEGER NOT NULL REFERENCES sprint(id) ON DELETE CASCADE,
        name        TEXT    NOT NULL,
        description TEXT    NOT NULL DEFAULT '',
        created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
        UNIQUE (sprint_id, name)
    );

    CREATE TABLE IF NOT EXISTS work_item (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        track_id    INTEGER NOT NULL REFERENCES track(id) ON DELETE CASCADE,
        sprint_id   INTEGER NOT NULL REFERENCES sprint(id) ON DELETE CASCADE,
        title       TEXT    NOT NULL,
        description TEXT    NOT NULL DEFAULT '',
        status      TEXT    NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'active', 'done', 'blocked')),
        assignee    TEXT,
        created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
        updated_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );

    CREATE TABLE IF NOT EXISTS event (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        sprint_id    INTEGER NOT NULL REFERENCES sprint(id) ON DELETE CASCADE,
        work_item_id INTEGER REFERENCES work_item(id) ON DELETE SET NULL,
        source_type  TEXT    NOT NULL
                             CHECK (source_type IN ('actor', 'daemon', 'system')),
        actor        TEXT    NOT NULL,
        event_type   TEXT    NOT NULL,
        payload      TEXT    NOT NULL DEFAULT '{}',
        created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );
    """,
    # Migration 2: claim table
    """
    CREATE TABLE IF NOT EXISTS claim (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
        agent        TEXT    NOT NULL,
        claim_type   TEXT    NOT NULL DEFAULT 'execute'
                             CHECK (claim_type IN ('inspect', 'execute', 'review', 'coordinate')),
        exclusive    INTEGER NOT NULL DEFAULT 1,
        created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
        expires_at   TEXT    NOT NULL,
        heartbeat    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    )
    """,
    # Migration 3: sprint.kind classification column
    """
    ALTER TABLE sprint ADD COLUMN kind TEXT NOT NULL DEFAULT 'active_sprint'
        CHECK (kind IN ('active_sprint', 'backlog', 'archive'))
    """,
    # Migration 4: workspace metadata columns on claim
    """
    ALTER TABLE claim ADD COLUMN branch TEXT;
    ALTER TABLE claim ADD COLUMN worktree_path TEXT;
    ALTER TABLE claim ADD COLUMN commit_sha TEXT;
    ALTER TABLE claim ADD COLUMN pr_ref TEXT
    """,
    # Migration 5: make start_date and end_date nullable on sprint.
    # Sprint is a generic execution container; dates are optional metadata.
    # SQLite does not support ALTER COLUMN DROP NOT NULL, so we recreate the table.
    """
    PRAGMA foreign_keys = OFF;

    CREATE TABLE sprint_new (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        name        TEXT    NOT NULL,
        goal        TEXT    NOT NULL DEFAULT '',
        start_date  TEXT,
        end_date    TEXT,
        status      TEXT    NOT NULL DEFAULT 'planned'
                            CHECK (status IN ('active', 'closed', 'planned')),
        created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
        kind        TEXT    NOT NULL DEFAULT 'active_sprint'
                            CHECK (kind IN ('active_sprint', 'backlog', 'archive'))
    );

    INSERT INTO sprint_new SELECT * FROM sprint;

    DROP TABLE sprint;

    ALTER TABLE sprint_new RENAME TO sprint;

    PRAGMA foreign_keys = ON
    """,
    # Migration 6: token-backed claim identity and runtime metadata.
    """
    ALTER TABLE claim ADD COLUMN claim_token TEXT;
    ALTER TABLE claim ADD COLUMN runtime_session_id TEXT;
    ALTER TABLE claim ADD COLUMN instance_id TEXT;
    ALTER TABLE claim ADD COLUMN hostname TEXT;
    ALTER TABLE claim ADD COLUMN pid INTEGER;
    CREATE UNIQUE INDEX IF NOT EXISTS idx_claim_token
        ON claim(claim_token)
        WHERE claim_token IS NOT NULL
    """,
    # Migration 7: external refs attached to work items.
    """
    CREATE TABLE IF NOT EXISTS ref (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
        ref_type     TEXT    NOT NULL DEFAULT 'other'
                             CHECK (ref_type IN ('pr', 'issue', 'doc', 'other')),
        url          TEXT    NOT NULL,
        label        TEXT    NOT NULL DEFAULT '',
        created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    )
    """,
    # Migration 8: work item dependencies.
    # item_id must complete (done) before blocked_item_id can be started.
    """
    CREATE TABLE IF NOT EXISTS dep (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id         INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
        blocked_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
        created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
        UNIQUE (item_id, blocked_item_id)
    )
    """,
    # Migration 9: sprint takeup event lookup index.
    """
    CREATE INDEX IF NOT EXISTS idx_event_sprint_type_ts
        ON event(sprint_id, event_type, created_at)
    """,
]

SCOPE_REF_TYPES = ("file", "glob", "manifest")
REF_TYPES = ("pr", "issue", "doc", "other", *SCOPE_REF_TYPES, "command")
_GLOB_MAGIC = frozenset("*?[")


def _is_repo_relative_doc_path(url: str) -> bool:
    if not url or url != url.strip() or url.startswith(("/", "~")):
        return False
    if urlparse(url).scheme:
        return False
    if "/" not in url and not url.endswith(".md"):
        return False
    parts = url.split("/")
    return ".." not in parts and "" not in parts


def _normalize_scope_path(value: str, *, require_glob: bool = False) -> str:
    if not value or value != value.strip() or value.startswith(("/", "~")):
        raise ValueError("Scope refs require a non-empty repo-relative path.")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Scope refs must not contain control characters.")
    if "\\" in value or urlparse(value).scheme:
        raise ValueError("Scope refs require portable POSIX repo-relative paths.")
    parts = value.split("/")
    if ".." in parts or any(not part for part in parts):
        raise ValueError("Scope refs must not contain empty or parent path segments.")
    normalized = posixpath.normpath(value)
    if normalized in {"", "."} or normalized.startswith("../"):
        raise ValueError("Scope refs require a path below the repository root.")
    has_glob = any(char in normalized for char in _GLOB_MAGIC)
    if require_glob and not has_glob:
        raise ValueError("Glob refs must contain at least one glob expression (*, ?, or []).")
    if not require_glob and has_glob:
        raise ValueError("File and manifest refs must be exact paths without glob expressions.")
    return normalized


def _normalize_command_target(command: str) -> str:
    if not isinstance(command, str) or not command.strip():
        raise ValueError("Command refs require a non-empty shell command.")
    if "\x00" in command:
        raise ValueError("Command refs must not contain NUL bytes.")
    return command.strip()


def _normalize_ref_target(url: str, ref_type: str = "other") -> str:
    if ref_type == "command":
        return _normalize_command_target(url)
    parsed = urlparse(url)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        if ref_type in SCOPE_REF_TYPES:
            raise ValueError("Scope refs require repo-relative paths, not remote URLs.")
        return url
    if ref_type in {"file", "manifest"}:
        return _normalize_scope_path(url)
    if ref_type == "glob":
        return _normalize_scope_path(url, require_glob=True)
    if ref_type == "doc":
        if _is_repo_relative_doc_path(url):
            return posixpath.normpath(url)
        raise ValueError(
            "Invalid ref URL. Doc refs accept an absolute http(s) URL "
            "or a repo-relative path (e.g. docs/plans/my-plan.md)."
        )
    raise ValueError("Invalid ref URL. Use an absolute http(s) URL.")


def _validate_ref_url(url: str, ref_type: str = "other") -> None:
    _normalize_ref_target(url, ref_type)


def _serialize_ref(row: sqlite3.Row | dict) -> dict:
    ref = dict(row)
    ref_type = ref["ref_type"]
    url = ref["url"]
    if ref_type in SCOPE_REF_TYPES or (ref_type == "doc" and _is_repo_relative_doc_path(url)):
        ref["scope"] = {"kind": ref_type, "value": _normalize_ref_target(url, ref_type)}
    return ref


def scope_ref_matches_path(ref: dict, candidate_path: str) -> bool:
    """Return whether a normalized scope ref overlaps one repository path."""
    try:
        candidate = _normalize_scope_path(candidate_path)
    except ValueError:
        return False
    scope = ref.get("scope")
    if not isinstance(scope, dict):
        try:
            scope = _serialize_ref(ref).get("scope")
        except (KeyError, ValueError):
            return False
    if not isinstance(scope, dict):
        return False
    if scope.get("kind") == "glob":
        return PurePosixPath(candidate).match(scope["value"])
    return candidate == scope.get("value")


def get_db_path() -> Path:
    env = os.environ.get("SPRINTCTL_DB")
    if env:
        return Path(env)
    return Path.home() / ".sprintctl" / "sprintctl.db"


def _is_busy_or_locked(exc: Exception) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    error_code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(error_code, int) and error_code & 0xFF in {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    }


def get_connection(
    db_path: Path | None = None, *, factory: type[sqlite3.Connection] = sqlite3.Connection
) -> sqlite3.Connection:
    if db_path is None:
        db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(len(_WAL_BUSY_RETRY_DELAYS_SECONDS) + 1):
        conn = sqlite3.connect(str(db_path), factory=factory)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
        except Exception:
            conn.close()
            raise

        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except Exception as exc:
            conn.close()
            if not _is_busy_or_locked(exc) or attempt == len(
                _WAL_BUSY_RETRY_DELAYS_SECONDS
            ):
                raise
            time.sleep(_WAL_BUSY_RETRY_DELAYS_SECONDS[attempt])
            continue
        return conn
    raise AssertionError("unreachable WAL initialization retry state")


def _execute_statements(conn: sqlite3.Connection, sql: str) -> None:
    for statement in sql.split(";"):
        stmt = statement.strip()
        if stmt:
            conn.execute(stmt)


def _column_info(conn: sqlite3.Connection, table_name: str, column_name: str) -> tuple | None:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    for row in rows:
        if row[1] == column_name:
            return row
    return None


def _column_exists(conn: sqlite3.Connection, table_name: str, column_name: str) -> bool:
    return _column_info(conn, table_name, column_name) is not None


def _column_is_nullable(conn: sqlite3.Connection, table_name: str, column_name: str) -> bool:
    row = _column_info(conn, table_name, column_name)
    return row is not None and row[3] == 0


def _ensure_schema_version_row(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        INSERT INTO schema_version(version)
        SELECT 0
        WHERE NOT EXISTS (SELECT 1 FROM schema_version)
        """
    )


def _get_schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT version FROM schema_version ORDER BY rowid LIMIT 1"
    ).fetchone()
    return row[0] if row is not None else 0


def _migration_1(conn: sqlite3.Connection) -> None:
    _execute_statements(conn, _MIGRATIONS[0])


def _migration_2(conn: sqlite3.Connection) -> None:
    _execute_statements(conn, _MIGRATIONS[1])


def _migration_3(conn: sqlite3.Connection) -> None:
    if not _column_exists(conn, "sprint", "kind"):
        conn.execute(
            """
            ALTER TABLE sprint ADD COLUMN kind TEXT NOT NULL DEFAULT 'active_sprint'
                CHECK (kind IN ('active_sprint', 'backlog', 'archive'))
            """
        )


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone() is not None


def _add_column_if_missing(conn: sqlite3.Connection, table_name: str, column_name: str, definition: str) -> None:
    # A dropped table has no columns to add. Migration 20 removes ``claim``,
    # so replaying an earlier additive migration over a database that already
    # passed the cutover must be a no-op rather than an error -- the same
    # tolerance the surrounding IF NOT EXISTS statements already have.
    if not _table_exists(conn, table_name):
        return
    if not _column_exists(conn, table_name, column_name):
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {definition}")


def _migration_4(conn: sqlite3.Connection) -> None:
    _add_column_if_missing(conn, "claim", "branch", "branch TEXT")
    _add_column_if_missing(conn, "claim", "worktree_path", "worktree_path TEXT")
    _add_column_if_missing(conn, "claim", "commit_sha", "commit_sha TEXT")
    _add_column_if_missing(conn, "claim", "pr_ref", "pr_ref TEXT")


def _migration_5(conn: sqlite3.Connection) -> None:
    if (
        _column_is_nullable(conn, "sprint", "start_date")
        and _column_is_nullable(conn, "sprint", "end_date")
    ):
        return
    _execute_statements(conn, _MIGRATIONS[4])


def _migration_6(conn: sqlite3.Connection) -> None:
    _add_column_if_missing(conn, "claim", "claim_token", "claim_token TEXT")
    _add_column_if_missing(conn, "claim", "runtime_session_id", "runtime_session_id TEXT")
    _add_column_if_missing(conn, "claim", "instance_id", "instance_id TEXT")
    _add_column_if_missing(conn, "claim", "hostname", "hostname TEXT")
    _add_column_if_missing(conn, "claim", "pid", "pid INTEGER")
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_claim_token
            ON claim(claim_token)
            WHERE claim_token IS NOT NULL
        """
    )


def _migration_7(conn: sqlite3.Connection) -> None:
    _execute_statements(conn, _MIGRATIONS[6])


def _migration_8(conn: sqlite3.Connection) -> None:
    _execute_statements(conn, _MIGRATIONS[7])


def _migration_9(conn: sqlite3.Connection) -> None:
    _execute_statements(conn, _MIGRATIONS[8])


def _migration_10(conn: sqlite3.Connection) -> None:
    """Add portable aggregate UUIDs without changing integer key semantics."""
    for table in ("sprint", "work_item"):
        _add_column_if_missing(conn, table, "aggregate_uuid", "aggregate_uuid TEXT")
        rows = conn.execute(
            f"SELECT id FROM {table} WHERE aggregate_uuid IS NULL OR aggregate_uuid = ''"
        ).fetchall()
        for row in rows:
            conn.execute(
                f"UPDATE {table} SET aggregate_uuid = ? WHERE id = ?",
                (str(uuid4()), row[0]),
            )
        conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_aggregate_uuid "
            f"ON {table}(aggregate_uuid)"
        )
        conn.execute(
            f"""
            CREATE TRIGGER IF NOT EXISTS {table}_aggregate_uuid_required
            BEFORE INSERT ON {table}
            WHEN NEW.aggregate_uuid IS NULL OR NEW.aggregate_uuid = ''
            BEGIN
                SELECT RAISE(ABORT, '{table} aggregate_uuid is required');
            END
            """
        )


def _migration_11(conn: sqlite3.Connection) -> None:
    """Native work item priority (1 = highest). NULL = unprioritized, which
    sorts after any explicit priority in next-work ordering."""
    _add_column_if_missing(
        conn,
        "work_item",
        "priority",
        "priority INTEGER CHECK (priority IS NULL OR (priority >= 1 AND priority <= 9))",
    )


def _migration_12(conn: sqlite3.Connection) -> None:
    """Add explicit claim status for retained remote expiry history."""
    _add_column_if_missing(
        conn, "claim", "status",
        "status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'expired'))",
    )


def _migration_13(conn: sqlite3.Connection) -> None:
    """Add the future fencing epoch without changing local claim behavior."""
    _add_column_if_missing(
        conn, "claim", "lease_epoch",
        "lease_epoch INTEGER NOT NULL DEFAULT 1 CHECK (lease_epoch >= 1)",
    )


def _migration_14(conn: sqlite3.Connection) -> None:
    """Add explicit scope-ref kinds while retaining every legacy ref row."""
    _execute_statements(
        conn,
        """
        CREATE TABLE ref_new (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
            ref_type     TEXT    NOT NULL DEFAULT 'other'
                                 CHECK (ref_type IN (
                                     'pr', 'issue', 'doc', 'other',
                                     'file', 'glob', 'manifest'
                                 )),
            url          TEXT    NOT NULL,
            label        TEXT    NOT NULL DEFAULT '',
            created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        );
        INSERT INTO ref_new (id, work_item_id, ref_type, url, label, created_at)
        SELECT id, work_item_id, ref_type, url, label, created_at FROM ref;
        DROP TABLE ref;
        ALTER TABLE ref_new RENAME TO ref;
        """,
    )


def _migration_15(conn: sqlite3.Connection) -> None:
    """Add the 'command' ref kind (validation-command refs) to the ref table."""
    _execute_statements(
        conn,
        """
        CREATE TABLE ref_new (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
            ref_type     TEXT    NOT NULL DEFAULT 'other'
                                 CHECK (ref_type IN (
                                     'pr', 'issue', 'doc', 'other',
                                     'file', 'glob', 'manifest', 'command'
                                 )),
            url          TEXT    NOT NULL,
            label        TEXT    NOT NULL DEFAULT '',
            created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        );
        INSERT INTO ref_new (id, work_item_id, ref_type, url, label, created_at)
        SELECT id, work_item_id, ref_type, url, label, created_at FROM ref;
        DROP TABLE ref;
        ALTER TABLE ref_new RENAME TO ref;
        """,
    )


def _migration_16(conn: sqlite3.Connection) -> None:
    """Install the exact-plan-bound maintenance capability ledger."""
    _execute_statements(
        conn,
        """
        CREATE TABLE IF NOT EXISTS maintenance_capability (
            capability_id text PRIMARY KEY,
            envelope_id text NOT NULL UNIQUE,
            envelope_digest text NOT NULL CHECK (length(envelope_digest) = 64),
            envelope_json text NOT NULL,
            plan_ref text NOT NULL,
            operator_identity text NOT NULL,
            not_before text NOT NULL,
            expires_at text NOT NULL,
            state text NOT NULL CHECK (state IN ('prepared','attested','active','observing','reconciled','aborted','revoked','expired')),
            revision integer NOT NULL CHECK (revision >= 1),
            next_sequence integer NOT NULL DEFAULT 1 CHECK (next_sequence >= 1),
            created_at text NOT NULL,
            updated_at text NOT NULL
        );
        CREATE TABLE IF NOT EXISTS maintenance_capability_receipt (
            capability_id text NOT NULL REFERENCES maintenance_capability(capability_id) ON DELETE RESTRICT,
            request_id text NOT NULL,
            action text NOT NULL CHECK (action IN ('prepare','attest','activate','observe','reconcile','abort','revoke')),
            outcome text NOT NULL CHECK (outcome IN ('accepted','expired')),
            from_state text,
            to_state text NOT NULL,
            result_revision text NOT NULL,
            step_id text,
            command_ref text,
            effect_ref text,
            audit_bundle_json text,
            request_digest text NOT NULL CHECK (length(request_digest) = 64),
            actor text NOT NULL,
            created_at text NOT NULL,
            PRIMARY KEY (capability_id, request_id)
        );
        CREATE TABLE IF NOT EXISTS maintenance_capability_recovery (
            capability_id text NOT NULL REFERENCES maintenance_capability(capability_id) ON DELETE RESTRICT,
            record_id text NOT NULL,
            kind text NOT NULL CHECK (kind IN ('observation','requested-command')),
            payload_ref text NOT NULL,
            actor text NOT NULL,
            created_at text NOT NULL,
            PRIMARY KEY (capability_id, record_id)
        );
        """,
    )
    for table, label in (
        ("maintenance_capability_receipt", "maintenance capability receipts"),
        ("maintenance_capability_recovery", "maintenance capability recovery records"),
    ):
        for operation in ("UPDATE", "DELETE"):
            conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS {table}_immutable_{operation.lower()} "
                f"BEFORE {operation} ON {table} BEGIN "
                f"SELECT RAISE(ABORT, '{label} are immutable'); END"
            )


def _migration_17(conn: sqlite3.Connection) -> None:
    """Install the maintenance observable-resource owner ledger."""
    _execute_statements(
        conn,
        """
        CREATE TABLE IF NOT EXISTS maintenance_resource (
            resource_ref TEXT PRIMARY KEY,
            capability_id TEXT NOT NULL UNIQUE REFERENCES maintenance_capability(capability_id) ON DELETE RESTRICT,
            recovery_floor INTEGER NOT NULL DEFAULT 0 CHECK (recovery_floor >= 0),
            current_position INTEGER NOT NULL DEFAULT 0 CHECK (current_position >= recovery_floor)
        );
        CREATE TABLE IF NOT EXISTS maintenance_resource_event (
            resource_ref TEXT NOT NULL REFERENCES maintenance_resource(resource_ref) ON DELETE RESTRICT,
            position INTEGER NOT NULL CHECK (position >= 1),
            state TEXT NOT NULL CHECK (state IN ('prepared','attested','active','observing','reconciled','aborted','revoked','expired')),
            updated_at TEXT NOT NULL,
            PRIMARY KEY(resource_ref, position)
        );
        """,
    )


def _migration_18(conn: sqlite3.Connection) -> None:
    """Add the v0.3 advisory reservation ledger beside legacy claims."""
    _execute_statements(
        conn,
        """
        CREATE TABLE IF NOT EXISTS reservation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
            session_id TEXT NOT NULL,
            actor TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('inspect','execute','review','coordinate')),
            state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active','released','interrupted')),
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
            last_activity_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
            released_at TEXT,
            interruption_reason TEXT,
            correlation_ref TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_reservation_active_execute
            ON reservation(work_item_id) WHERE state = 'active' AND role = 'execute';
        CREATE INDEX IF NOT EXISTS idx_reservation_item_state
            ON reservation(work_item_id, state, last_activity_at DESC);
        """,
    )


def _migration_19(conn: sqlite3.Connection) -> None:
    """Archive legacy credential-bearing claims before their clean-break removal.

    The live reservation ledger is authoritative from v0.3 onward.  This
    archive is intentionally read-only historical evidence: no runtime path
    may use it for ownership, proof, recovery, or scheduling.

    Migration 20 drops ``claim``, so replaying this step over a database that
    already passed the cutover has nothing to copy and must not error.
    """
    if not _table_exists(conn, "claim"):
        return
    _execute_statements(conn, """
        CREATE TABLE IF NOT EXISTS claim_history AS SELECT * FROM claim WHERE 0;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_claim_history_claim_id
            ON claim_history(id);
        INSERT INTO claim_history SELECT * FROM claim
        WHERE NOT EXISTS (
            SELECT 1 FROM claim_history h WHERE h.id = claim.id
        );
    """)


def _migration_20(conn: sqlite3.Connection) -> None:
    """Drop the live claim relation; ``claim_history`` is the only survivor.

    Migration 19 archived every claim row, but a deployment could have
    written more between the two upgrades, so the archive step is repeated
    before the drop rather than assumed complete. The insert is keyed on id
    so re-running it cannot duplicate an already-archived row.

    Dropping the table removes its indexes with it. Nothing references
    ``claim`` by foreign key, and no runtime path has read it since the
    claim-core cutover.

    ``claim_token`` is nulled out across the archive. The tokens are already
    inert -- no code path can present one -- but the archive exists to record
    who held what and when, not to retain proof material, and a database file
    must not carry secret-shaped data after the system that used it is gone.
    Every other column is preserved verbatim.
    """
    if _table_exists(conn, "claim"):
        _execute_statements(conn, """
            INSERT INTO claim_history SELECT * FROM claim
            WHERE NOT EXISTS (
                SELECT 1 FROM claim_history h WHERE h.id = claim.id
            );
            DROP TABLE claim;
        """)
    _execute_statements(
        conn,
        "UPDATE claim_history SET claim_token = NULL WHERE claim_token IS NOT NULL;",
    )


def _migration_21(conn: sqlite3.Connection) -> None:
    """Add the repo-level recovery record.

    One row per ``db recover-from-remote``, written in the same transaction
    as the recovered data, replacing the one synthetic ``recovery.completed``
    event that used to be appended per sprint. A recovery is a property of
    the database, not of each sprint inside it, and the per-sprint form both
    scaled with sprint count and put an operational fact into the append-only
    business event log.

    Existing ``recovery.completed`` events are left alone: the event history
    is append-only, so past recoveries stay legible where they were recorded.
    """
    _execute_statements(conn, """
        CREATE TABLE IF NOT EXISTS recovery_record (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recovered_at TEXT NOT NULL,
            source_repo_id TEXT NOT NULL,
            schema_version INTEGER NOT NULL,
            source_row_counts TEXT NOT NULL DEFAULT '{}',
            reservations_interrupted INTEGER NOT NULL DEFAULT 0,
            claims_closed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        );
        CREATE INDEX IF NOT EXISTS idx_recovery_record_recovered_at
            ON recovery_record(recovered_at DESC);
    """)


def _migration_22(conn: sqlite3.Connection) -> None:
    """Make reservations overlappable and adopt the work-relationship roles.

    Two corrections land together because they are the same correction. The
    partial unique index made "at most one active execute reservation" a
    database law, which contradicts the advisory model the ledger is for: a
    second actor who cannot register is not prevented from working, only from
    being seen. Overlap is now recorded and reported at reserve time instead.

    Roles collapse to the work relationship -- ``execution``, ``verification``,
    ``observation`` -- because that is what makes an overlap classifiable.
    ``coordinate`` was never a relationship to the item (orchestration is
    session and project context), so coordinator rows become observations, as
    do ``inspect`` rows.

    SQLite cannot alter a CHECK constraint in place, so the table is rebuilt.
    ``reservation`` is referenced by no foreign key, and the rebuild preserves
    ids so audit payloads that recorded a reservation id stay resolvable.
    """
    _execute_statements(conn, """
        DROP INDEX IF EXISTS idx_reservation_active_execute;
        CREATE TABLE reservation_v22 (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
            session_id TEXT NOT NULL,
            actor TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('execution','verification','observation')),
            state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active','released','interrupted')),
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
            last_activity_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
            released_at TEXT,
            interruption_reason TEXT,
            correlation_ref TEXT
        );
        INSERT INTO reservation_v22 (id, work_item_id, session_id, actor, role, state,
                                     created_at, last_activity_at, released_at,
                                     interruption_reason, correlation_ref)
        SELECT id, work_item_id, session_id, actor,
               CASE role
                   WHEN 'execute' THEN 'execution'
                   WHEN 'review' THEN 'verification'
                   WHEN 'inspect' THEN 'observation'
                   WHEN 'coordinate' THEN 'observation'
                   ELSE role
               END,
               state, created_at, last_activity_at, released_at,
               interruption_reason, correlation_ref
        FROM reservation;
        DROP TABLE reservation;
        ALTER TABLE reservation_v22 RENAME TO reservation;
        CREATE INDEX IF NOT EXISTS idx_reservation_item_state
            ON reservation(work_item_id, state, last_activity_at DESC);
        CREATE INDEX IF NOT EXISTS idx_reservation_session_active
            ON reservation(session_id, state);
    """)


# Retired capability-receipt draft events folded into legacy evidence by
# migration 23.  Nothing writes them any more.
_LEGACY_RECEIPT_DRAFTED_EVENT_TYPES = (
    "capability-receipt-drafted",
    "capability-receipt-drafted-imported",
)


def _migration_23(conn: sqlite3.Connection) -> None:
    """Decision core (TS-5), mirroring PostgreSQL schema 14.

    A work decision is the only writer of terminal status.  Every existing
    item is marked legacy and gets no invented decision.  SQLite has no
    deferred triggers, so the decision row is always written before the item
    row that names it; recovery and archive import follow the same order.
    Drafted capability-receipt events are recorded as legacy evidence.
    """
    _execute_statements(
        conn,
        """
        CREATE TABLE IF NOT EXISTS work_decision (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            kind                  TEXT    NOT NULL CHECK (
                                      kind IN ('accept', 'reject', 'withdraw', 'supersede', 'revise')
                                  ),
            work_item_id          INTEGER REFERENCES work_item(id),
            sprint_id             INTEGER REFERENCES sprint(id),
            release_digest        TEXT    CHECK (
                                      release_digest IS NULL OR (
                                          length(release_digest) = 64
                                          AND release_digest NOT GLOB '*[^0-9a-f]*'
                                      )
                                  ),
            evidence_digests      TEXT    NOT NULL DEFAULT '[]' CHECK (
                                      json_valid(evidence_digests)
                                      AND json_type(evidence_digests) = 'array'
                                  ),
            rationale             TEXT    NOT NULL DEFAULT '',
            actor                 TEXT    NOT NULL CHECK (trim(actor) <> ''),
            superseded_by_item_id INTEGER REFERENCES work_item(id),
            legacy_source         TEXT,
            created_at            TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
            CHECK ((work_item_id IS NULL) <> (sprint_id IS NULL)),
            CHECK (sprint_id IS NULL OR legacy_source IS NOT NULL),
            CHECK ((superseded_by_item_id IS NOT NULL) = (kind = 'supersede')),
            CHECK (superseded_by_item_id IS NULL OR superseded_by_item_id <> work_item_id)
        );
        CREATE INDEX IF NOT EXISTS idx_work_decision_item ON work_decision(work_item_id);

        CREATE TABLE IF NOT EXISTS work_legacy_evidence (
            event_id       INTEGER PRIMARY KEY REFERENCES event(id) ON DELETE RESTRICT,
            sprint_id      INTEGER NOT NULL REFERENCES sprint(id) ON DELETE RESTRICT,
            payload_sha256 TEXT    NOT NULL CHECK (length(payload_sha256) = 64),
            kind           TEXT    NOT NULL,
            recorded_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        );

        -- A row here, written and removed inside one import transaction, lets
        -- a state transfer carry rows that were legacy at their source.
        CREATE TABLE IF NOT EXISTS legacy_import_gate (opened INTEGER NOT NULL);
        """,
    )
    _add_column_if_missing(
        conn,
        "work_item",
        "resolution",
        "resolution TEXT CHECK (resolution IS NULL "
        "OR resolution IN ('accepted', 'rejected', 'withdrawn', 'superseded'))",
    )
    _add_column_if_missing(
        conn,
        "work_item",
        "terminal_decision_id",
        "terminal_decision_id INTEGER REFERENCES work_decision(id)",
    )
    if not _column_exists(conn, "work_item", "legacy"):
        # Every row that predates decisions is legacy.  Marking happens only
        # when the column is added, before the immutability trigger exists,
        # so replaying this migration never touches the flag again.
        conn.execute(
            "ALTER TABLE work_item ADD COLUMN legacy INTEGER NOT NULL DEFAULT 0 "
            "CHECK (legacy IN (0, 1))"
        )
        conn.execute("UPDATE work_item SET legacy = 1")
    guards = {
        "work_item_legacy_insert": (
            "BEFORE INSERT ON work_item "
            "WHEN NEW.legacy <> 0 AND NOT EXISTS (SELECT 1 FROM legacy_import_gate)",
            "work_item.legacy is set only by the schema 23 migration",
        ),
        "work_item_legacy_immutable": (
            "BEFORE UPDATE OF legacy ON work_item WHEN NEW.legacy IS NOT OLD.legacy",
            "work_item.legacy is immutable",
        ),
        "work_item_done_is_terminal": (
            "BEFORE UPDATE OF status ON work_item "
            "WHEN OLD.status = 'done' AND NEW.status <> 'done'",
            "work item is terminal; done cannot transition back",
        ),
        "work_item_done_requires_decision_insert": (
            "BEFORE INSERT ON work_item WHEN NEW.status = 'done' "
            "AND NEW.legacy = 0 AND NEW.terminal_decision_id IS NULL",
            "work item is done without a terminal decision",
        ),
        # Becoming done is a decision, legacy rows included: the legacy
        # exemption covers only rows already done when they became legacy.
        "work_item_done_requires_decision": (
            "BEFORE UPDATE ON work_item WHEN OLD.status IS NOT 'done' "
            "AND NEW.status = 'done' AND NEW.terminal_decision_id IS NULL",
            "work item cannot become done without a terminal decision",
        ),
        "work_item_terminal_immutable": (
            "BEFORE UPDATE ON work_item WHEN OLD.terminal_decision_id IS NOT NULL AND ("
            "NEW.terminal_decision_id IS NOT OLD.terminal_decision_id "
            "OR NEW.resolution IS NOT OLD.resolution)",
            "work item terminal decision is immutable",
        ),
        "work_item_legacy_done_takes_no_decision": (
            "BEFORE UPDATE ON work_item WHEN OLD.status = 'done' "
            "AND OLD.terminal_decision_id IS NULL AND NEW.terminal_decision_id IS NOT NULL",
            "legacy done work item takes no decision",
        ),
    }
    shape_check = (
        "(NEW.resolution IS NULL) <> (NEW.terminal_decision_id IS NULL) "
        "OR (NEW.terminal_decision_id IS NOT NULL AND ("
        "NEW.status <> 'done' OR NEW.resolution IS NOT ("
        "SELECT CASE kind WHEN 'accept' THEN 'accepted' WHEN 'reject' THEN 'rejected' "
        "WHEN 'withdraw' THEN 'withdrawn' WHEN 'supersede' THEN 'superseded' END "
        "FROM work_decision WHERE id = NEW.terminal_decision_id "
        "AND work_item_id = NEW.id)))"
    )
    guards["work_item_terminal_shape_insert"] = (
        f"BEFORE INSERT ON work_item WHEN {shape_check}",
        "work item resolution must match its terminal decision",
    )
    guards["work_item_terminal_shape"] = (
        f"BEFORE UPDATE ON work_item WHEN {shape_check}",
        "work item resolution must match its terminal decision",
    )
    for table in ("work_decision", "work_legacy_evidence"):
        for operation in ("UPDATE", "DELETE"):
            guards[f"{table}_immutable_{operation.lower()}"] = (
                f"BEFORE {operation} ON {table}",
                "work decisions and legacy evidence are append-only",
            )
    for name, (when, message) in guards.items():
        # Replace rather than keep, so a re-run installs the current rule.
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(
            f"CREATE TRIGGER {name} {when} "
            f"BEGIN SELECT RAISE(ABORT, '{message}'); END"
        )
    placeholders = ",".join("?" for _ in _LEGACY_RECEIPT_DRAFTED_EVENT_TYPES)
    drafted = conn.execute(
        f"SELECT id, sprint_id, event_type, payload FROM event "
        f"WHERE event_type IN ({placeholders}) ORDER BY id",
        _LEGACY_RECEIPT_DRAFTED_EVENT_TYPES,
    ).fetchall()
    for event_id, sprint_id, event_type, payload in drafted:
        conn.execute(
            "INSERT OR IGNORE INTO work_legacy_evidence "
            "(event_id, sprint_id, payload_sha256, kind) VALUES (?, ?, ?, ?)",
            (
                event_id,
                sprint_id,
                _decisions.legacy_evidence_digest(payload),
                event_type,
            ),
        )


def _migration_24(conn: sqlite3.Connection) -> None:
    """Release (S3 PR2), mirroring PostgreSQL schema 15.

    An execution reservation freezes a content-addressed, append-only
    ``work_release``; ``release_commit`` is installed empty for commit
    observations.  Reservations gain the digest of the release they froze.
    """
    _execute_statements(
        conn,
        """
        CREATE TABLE IF NOT EXISTS work_release (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            work_item_id        INTEGER NOT NULL REFERENCES work_item(id),
            item_revision       TEXT    NOT NULL CHECK (
                                    item_revision LIKE 'item:%@description:v%@sha256:%@revise:%'
                                ),
            revise_count        INTEGER NOT NULL DEFAULT 0 CHECK (revise_count >= 0),
            release_digest      TEXT    NOT NULL UNIQUE CHECK (
                                    length(release_digest) = 64
                                    AND release_digest NOT GLOB '*[^0-9a-f]*'
                                ),
            acceptance_contract TEXT    NOT NULL DEFAULT '{"review_required":true}' CHECK (
                                    json_valid(acceptance_contract)
                                    AND json_type(acceptance_contract) = 'object'
                                ),
            context_refs        TEXT    NOT NULL DEFAULT '[]' CHECK (
                                    json_valid(context_refs) AND json_type(context_refs) = 'array'
                                ),
            created_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
            actor               TEXT    NOT NULL CHECK (trim(actor) <> ''),
            CHECK (item_revision LIKE '%@revise:' || revise_count)
        );
        CREATE INDEX IF NOT EXISTS idx_work_release_item
            ON work_release(work_item_id, revise_count);

        CREATE TABLE IF NOT EXISTS release_commit (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            release_digest TEXT    NOT NULL REFERENCES work_release(release_digest),
            commit_sha     TEXT    NOT NULL CHECK (
                               length(commit_sha) = 40 AND commit_sha NOT GLOB '*[^0-9a-f]*'
                           ),
            remote_hint    TEXT,
            ref            TEXT,
            observed_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
            UNIQUE (release_digest, commit_sha)
        );
        """,
    )
    _add_column_if_missing(
        conn,
        "reservation",
        "release_digest",
        "release_digest TEXT REFERENCES work_release(release_digest)",
    )
    guards = {
        "reservation_release_execution_only_insert": (
            "BEFORE INSERT ON reservation "
            "WHEN NEW.release_digest IS NOT NULL AND NEW.role <> 'execution'",
            "only an execution reservation freezes a release",
        ),
        "reservation_release_execution_only": (
            "BEFORE UPDATE ON reservation "
            "WHEN NEW.release_digest IS NOT NULL AND NEW.role <> 'execution'",
            "only an execution reservation freezes a release",
        ),
        # A runtime older than 24 reserves without freezing a release and
        # decides without binding one; these make it fail loudly instead.
        # Existing rows are never re-checked, and recovery (which opens the
        # legacy import gate) carries history as it was.
        "reservation_release_required": (
            "BEFORE INSERT ON reservation "
            "WHEN NEW.role = 'execution' AND NEW.release_digest IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM legacy_import_gate)",
            "an execution reservation must freeze a release (schema 24)",
        ),
        "reservation_release_same_item": (
            "BEFORE INSERT ON reservation WHEN NEW.release_digest IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM work_release WHERE "
            "release_digest = NEW.release_digest AND work_item_id = NEW.work_item_id)",
            "a reservation may only name a release of its own item",
        ),
        "reservation_release_immutable": (
            "BEFORE UPDATE ON reservation "
            "WHEN NEW.release_digest IS NOT OLD.release_digest",
            "reservation release_digest is immutable",
        ),
        "work_decision_release_of_item": (
            "BEFORE INSERT ON work_decision WHEN NEW.work_item_id IS NOT NULL "
            "AND NEW.legacy_source IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM legacy_import_gate) "
            "AND NEW.release_digest IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM work_release WHERE "
            "release_digest = NEW.release_digest AND work_item_id = NEW.work_item_id)",
            "release is not a release of this work item",
        ),
        "work_decision_binds_current_release": (
            "BEFORE INSERT ON work_decision WHEN NEW.work_item_id IS NOT NULL "
            "AND NEW.legacy_source IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM legacy_import_gate) "
            "AND NEW.release_digest IS NULL "
            "AND EXISTS (SELECT 1 FROM work_release wr WHERE "
            "wr.work_item_id = NEW.work_item_id AND wr.revise_count = ("
            "SELECT COUNT(*) FROM work_decision d WHERE d.work_item_id = NEW.work_item_id "
            "AND d.kind = 'revise'))",
            "work item has a current release; a decision must bind it",
        ),
    }
    for table in ("work_release", "release_commit"):
        for operation in ("UPDATE", "DELETE"):
            guards[f"{table}_immutable_{operation.lower()}"] = (
                f"BEFORE {operation} ON {table}",
                "releases and release commits are append-only",
            )
    for name, (when, message) in guards.items():
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS {name} {when} "
            f"BEGIN SELECT RAISE(ABORT, '{message}'); END"
        )


def _migration_25(conn: sqlite3.Connection) -> None:
    """Legacy re-mark (S3 PR5), mirroring PostgreSQL schema 16.

    A legacy item that was already done has no decision; schema 23 refused
    to bind one.  It may now take exactly one: a terminal decision about it,
    written first, with a rationale and at least one evidence digest, that is
    not a folded legacy decision.  The item stays done, and the bound decision
    is immutable (``work_item_terminal_immutable``), so the re-mark is
    one-shot.  The legacy import gate's release-guard exemption is narrowed
    to decisions about legacy rows.
    """
    conn.execute("DROP TRIGGER IF EXISTS work_item_legacy_done_takes_no_decision")
    conn.execute("DROP TRIGGER IF EXISTS work_item_legacy_done_remark")
    conn.execute(
        "CREATE TRIGGER work_item_legacy_done_remark BEFORE UPDATE ON work_item "
        "WHEN OLD.status = 'done' AND OLD.terminal_decision_id IS NULL "
        "AND NEW.terminal_decision_id IS NOT NULL AND NOT ("
        "OLD.legacy = 1 AND EXISTS (SELECT 1 FROM work_decision d "
        "WHERE d.id = NEW.terminal_decision_id AND d.work_item_id = OLD.id "
        "AND d.kind IN ('accept', 'reject', 'withdraw', 'supersede') "
        "AND d.legacy_source IS NULL "
        # Blank means only whitespace, tabs, newlines and no-break spaces.
        "AND trim(d.rationale, ' ' || char(9, 10, 11, 12, 13, 160)) <> '' "
        # Every evidence element is a SHA-256 digest.
        "AND json_array_length(d.evidence_digests) > 0 "
        "AND NOT EXISTS (SELECT 1 FROM json_each(d.evidence_digests) e "
        "WHERE e.type <> 'text' OR length(e.value) <> 64 "
        "OR e.value GLOB '*[^0-9a-f]*'))) "
        "BEGIN SELECT RAISE(ABORT, 'done work item takes a decision only as a legacy "
        "re-mark with a rationale and evidence'); END"
    )
    # The legacy import gate used to exempt every decision from the release
    # binding.  It now exempts only decisions about rows that are legacy, as
    # PostgreSQL 16 does for import_ndjson; recovery writes releases before
    # decisions, so a consistent history still passes.
    gate_exempt = (
        "(EXISTS (SELECT 1 FROM legacy_import_gate) AND EXISTS ("
        "SELECT 1 FROM work_item WHERE id = NEW.work_item_id AND legacy = 1))"
    )
    release_guards = {
        "work_decision_release_of_item": (
            "BEFORE INSERT ON work_decision WHEN NEW.work_item_id IS NOT NULL "
            "AND NEW.legacy_source IS NULL "
            f"AND NOT {gate_exempt} "
            "AND NEW.release_digest IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM work_release WHERE "
            "release_digest = NEW.release_digest AND work_item_id = NEW.work_item_id)",
            "release is not a release of this work item",
        ),
        "work_decision_binds_current_release": (
            "BEFORE INSERT ON work_decision WHEN NEW.work_item_id IS NOT NULL "
            "AND NEW.legacy_source IS NULL "
            f"AND NOT {gate_exempt} "
            "AND NEW.release_digest IS NULL "
            "AND EXISTS (SELECT 1 FROM work_release wr WHERE "
            "wr.work_item_id = NEW.work_item_id AND wr.revise_count = ("
            "SELECT COUNT(*) FROM work_decision d WHERE d.work_item_id = NEW.work_item_id "
            "AND d.kind = 'revise'))",
            "work item has a current release; a decision must bind it",
        ),
    }
    for name, (when, message) in release_guards.items():
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(
            f"CREATE TRIGGER {name} {when} "
            f"BEGIN SELECT RAISE(ABORT, '{message}'); END"
        )


def _migration_26(conn: sqlite3.Connection) -> None:
    """Record the database decision instant on maintenance receipts.

    Existing receipts keep NULL, which reads as unknown.
    """
    columns = conn.execute("PRAGMA table_info(maintenance_capability_receipt)").fetchall()
    if "decided_at" not in {column[1] for column in columns}:
        conn.execute("ALTER TABLE maintenance_capability_receipt ADD COLUMN decided_at text")


def _run_migration(
    conn: sqlite3.Connection,
    target_version: int,
    migrate: Callable[[sqlite3.Connection], None],
    *,
    foreign_keys_off: bool = False,
) -> None:
    try:
        if foreign_keys_off:
            conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
        )
        _ensure_schema_version_row(conn)
        if _get_schema_version(conn) >= target_version:
            conn.commit()
            return
        migrate(conn)
        conn.execute("UPDATE schema_version SET version = ?", (target_version,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if foreign_keys_off:
            conn.execute("PRAGMA foreign_keys = ON")


def init_db(conn: sqlite3.Connection) -> None:
    _run_migration(conn, 1, _migration_1)
    _run_migration(conn, 2, _migration_2)
    _run_migration(conn, 3, _migration_3)
    _run_migration(conn, 4, _migration_4)
    _run_migration(conn, 5, _migration_5, foreign_keys_off=True)
    _run_migration(conn, 6, _migration_6)
    _run_migration(conn, 7, _migration_7)
    _run_migration(conn, 8, _migration_8)
    _run_migration(conn, 9, _migration_9)
    _run_migration(conn, 10, _migration_10)
    _run_migration(conn, 11, _migration_11)
    _run_migration(conn, 12, _migration_12)
    _run_migration(conn, 13, _migration_13)
    _run_migration(conn, 14, _migration_14, foreign_keys_off=True)
    _run_migration(conn, 15, _migration_15, foreign_keys_off=True)
    _run_migration(conn, 16, _migration_16)
    _run_migration(conn, 17, _migration_17)
    _run_migration(conn, 18, _migration_18)
    _run_migration(conn, 19, _migration_19)
    _run_migration(conn, 20, _migration_20)
    _run_migration(conn, 21, _migration_21)
    _run_migration(conn, 22, _migration_22, foreign_keys_off=True)
    _run_migration(conn, 23, _migration_23)
    _run_migration(conn, 24, _migration_24)
    _run_migration(conn, 25, _migration_25)
    _run_migration(conn, CURRENT_SCHEMA_VERSION, _migration_26)


# --- Sprint ---
#
# Sprint-table query shapes live in ``sprintctl.sprintcore`` and are shared
# with the PostgreSQL backend; this module supplies only the SQLite execution
# adapter.  Public signatures are unchanged.


class _SprintSqlite:
    """SQLite execution adapter for ``sprintcore`` sprint operations."""

    ph = "?"

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def tenant_params(self) -> tuple:
        return ()

    def query_one(self, sql: str, params: tuple) -> dict | None:
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def query_all(self, sql: str, params: tuple) -> list[dict]:
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def mutate(self, sql: str, params: tuple) -> None:
        self._conn.execute(sql, params)
        self._conn.commit()

    def insert_id(self, sql: str, params: tuple) -> int:
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur.lastrowid


class _HeldTransaction:
    """A connection whose ``commit`` waits for the owner of the transaction."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __getattr__(self, name: str):
        return getattr(self._conn, name)

    def commit(self) -> None:
        pass


@contextmanager
def one_transaction(conn: sqlite3.Connection):
    """Run writers that commit for themselves as one all-or-nothing write."""
    _require_idle_connection(conn, operation="a combined write")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield _HeldTransaction(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def create_sprint(
    conn: sqlite3.Connection,
    name: str,
    goal: str = "",
    start_date: str | None = None,
    end_date: str | None = None,
    status: str = "planned",
    kind: str = "active_sprint",
) -> int:
    return _sprintcore.create_sprint(
        _SprintSqlite(conn), name, goal, start_date, end_date, status, kind
    )


def get_sprint(conn: sqlite3.Connection, sprint_id: int) -> dict | None:
    return _sprintcore.get_sprint(_SprintSqlite(conn), sprint_id)


def get_active_sprint(conn: sqlite3.Connection) -> dict | None:
    """Return the newest active sprint.

    Multiple active sprints are allowed. Callers that need to reason about
    ambiguity should use list_active_sprints instead.
    """
    return _sprintcore.get_active_sprint(_SprintSqlite(conn))


def list_active_sprints(conn: sqlite3.Connection) -> list[dict]:
    return _sprintcore.list_active_sprints(_SprintSqlite(conn))


def _require_idle_connection(conn: sqlite3.Connection, *, operation: str) -> None:
    """Refuse caller transactions before entering an owned rollback handler."""
    if conn.in_transaction:
        raise ValueError(f"{operation} requires an idle SQLite connection")


def _require_idle_sprint_connection(conn: sqlite3.Connection) -> None:
    """Protect caller work before the three owned sprint rollback handlers."""
    _require_idle_connection(conn, operation="sprint mutation")


class _SprintKindSqlite:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    @contextmanager
    def locked_sprint(self, sprint_id: int):
        sprint = get_sprint(self.conn, sprint_id)

        def write_value(value: str):
            self.conn.execute(
                "UPDATE sprint SET kind = ? WHERE id = ?", (value, sprint_id),
            )

        yield sprint, write_value


def set_sprint_kind(
    conn: sqlite3.Connection, sprint_id: int, kind: str, *,
    expected_revision: str | None = None,
) -> dict:
    _sprintcore.validate_sprint_kind_id(sprint_id)
    if kind not in SPRINT_KINDS:
        raise ValueError(f"Invalid kind '{kind}'")
    if expected_revision is not None:
        _sprintcore.validate_kind_revision(expected_revision)
    _require_idle_sprint_connection(conn)
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = _sprintcore._set_sprint_kind_locked(
            _SprintKindSqlite(conn), sprint_id, kind, expected_revision,
        )
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise


def list_sprints(conn: sqlite3.Connection) -> list[dict]:
    return _sprintcore.list_sprints(_SprintSqlite(conn))


# --- Track ---
#
# Track-table query shapes live in ``sprintctl.trackcore`` and are shared
# with the PostgreSQL backend; this module supplies only the SQLite execution
# adapter.  Public signatures are unchanged.


class _TrackSqlite:
    """SQLite execution adapter for ``trackcore`` track operations."""

    ph = "?"

    def __init__(self, conn: sqlite3.Connection, *, commit_insert: bool = True) -> None:
        self._conn = conn
        self._commit_insert = commit_insert

    def tenant_params(self) -> tuple:
        return ()

    def query_one(self, sql: str, params: tuple) -> dict | None:
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def query_all(self, sql: str, params: tuple) -> list[dict]:
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def insert_ignore(
        self, columns: tuple[str, ...], values: tuple, conflict_cols: tuple[str, ...]
    ) -> None:
        col_list = ", ".join(columns)
        placeholders = ", ".join(["?"] * len(values))
        self._conn.execute(
            f"INSERT OR IGNORE INTO track ({col_list}) VALUES ({placeholders})",
            values,
        )
        if self._commit_insert:
            self._conn.commit()


def get_or_create_track(
    conn: sqlite3.Connection,
    sprint_id: int,
    name: str,
    description: str = "",
) -> int:
    return _trackcore.get_or_create_track(_TrackSqlite(conn), sprint_id, name, description)


def list_tracks(conn: sqlite3.Connection, sprint_id: int) -> list[dict]:
    return _trackcore.list_tracks(_TrackSqlite(conn), sprint_id)


def get_track(conn: sqlite3.Connection, track_id: int) -> dict | None:
    return _trackcore.get_track(_TrackSqlite(conn), track_id)


# --- WorkItem ---
#
# Work-item CRUD query shapes live in ``sprintctl.workitemcore`` and are
# shared with the PostgreSQL backend; this module supplies only the SQLite
# execution adapter.  Public signatures are unchanged.  CAS/conflict
# operations (update_work_item_description, set_work_item_status) stay here:
# their transactional locking is backend-specific.


def _work_item_row(row: sqlite3.Row) -> dict:
    item = dict(row)
    # SQLite stores the boolean as 0/1; both backends return a bool.
    if "legacy" in item and item["legacy"] is not None:
        item["legacy"] = bool(item["legacy"])
    return item


class _WorkItemSqlite:
    """SQLite execution adapter for ``workitemcore`` work-item operations."""

    ph = "?"
    updated_at_sql = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"

    def __init__(self, conn: sqlite3.Connection, *, commit_insert: bool = True) -> None:
        self._conn = conn
        self._commit_insert = commit_insert

    def tenant_params(self) -> tuple:
        return ()

    def query_one(self, sql: str, params: tuple) -> dict | None:
        row = self._conn.execute(sql, params).fetchone()
        return _work_item_row(row) if row else None

    def query_all(self, sql: str, params: tuple) -> list[dict]:
        return [_work_item_row(r) for r in self._conn.execute(sql, params).fetchall()]

    def insert_id(self, sql: str, params: tuple) -> int:
        cur = self._conn.execute(sql, params)
        if self._commit_insert:
            self._conn.commit()
        return cur.lastrowid

    def update_one(self, sql: str, params: tuple) -> bool:
        cur = self._conn.execute(sql, params)
        if cur.rowcount == 0:
            self._conn.rollback()
            return False
        self._conn.commit()
        return True

    def join_tenant_clause(self, left_alias: str, right_alias: str) -> str:
        return ""

    def begin_txn(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def for_update_of(self, alias: str) -> str:
        return ""

    def lock_for_update(self, table: str, id_: int, extra_where: str = "") -> dict | None:
        sql = f"SELECT * FROM {table} WHERE id = ?{extra_where}"
        row = self._conn.execute(sql, (id_,)).fetchone()
        return dict(row) if row else None

    def execute(self, sql: str, params: tuple) -> None:
        self._conn.execute(sql, params)

    def insert_event(
        self,
        sprint_id: int,
        actor: str,
        event_type: str,
        *,
        source_type: str,
        work_item_id: int,
        payload: dict,
    ) -> int:
        return _insert_event(
            self._conn,
            sprint_id,
            actor,
            event_type,
            source_type=source_type,
            work_item_id=work_item_id,
            payload=payload,
        )


def create_work_item(
    conn: sqlite3.Connection,
    sprint_id: int,
    track_id: int,
    title: str,
    description: str = "",
    assignee: str | None = None,
    priority: int | None = None,
) -> int:
    return _workitemcore.create_work_item(
        _WorkItemSqlite(conn), sprint_id, track_id, title, description, assignee, priority
    )


@contextmanager
def _carryover_transaction(conn: sqlite3.Connection):
    """Own exactly one carryover item; public CRUD keeps committing normally."""
    if conn.in_transaction:
        raise ValueError("carryover requires an idle SQLite connection")
    try:
        conn.execute("BEGIN IMMEDIATE")
        wi = _WorkItemSqlite(conn, commit_insert=False)
        track = _TrackSqlite(conn, commit_insert=False)
        dep = _DepSqlite(conn, commit_insert=False)
        yield _maintaincore.CarryoverParticipant(
            get_sprint=lambda sid: get_sprint(conn, sid),
            lock_item=lambda iid: wi.lock_for_update("work_item", iid),
            get_track=lambda tid: get_track(conn, tid),
            create_track=lambda sid, name: _trackcore.get_or_create_track(track, sid, name),
            create_item=lambda *args, **kwargs: _workitemcore.create_work_item(wi, *args, **kwargs),
            insert_event=lambda *args, **kwargs: _insert_event(conn, *args, **kwargs),
            decide=lambda item, decision: _decide_locked(conn, item, decision),
            get_item=lambda iid: get_work_item(conn, iid),
            list_blocking=lambda iid: _depcore.list_deps_blocking(dep, iid),
            list_blocked_by=lambda iid: _depcore.list_deps_blocked_by(dep, iid),
            list_holds=lambda iid: _dispatchcore.active_holds(_list_hold_events(conn, iid)),
            add_dep=lambda blocker, blocked: _depcore.add_dep(dep, blocker, blocked),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def set_work_item_priority(
    conn: sqlite3.Connection,
    item_id: int,
    priority: int | None,
) -> None:
    _workitemcore.set_work_item_priority(_WorkItemSqlite(conn), item_id, priority)


def get_work_item(conn: sqlite3.Connection, item_id: int) -> dict | None:
    return _workitemcore.get_work_item(_WorkItemSqlite(conn), item_id)


_SPRINT_STATUS_REVISION_RE = re.compile(
    r"^sprint:[0-9a-fA-F-]{36}@status:(planned|active|closed)$"
)


def sprint_status_revision(sprint: dict) -> str:
    """Return the CAS token for the status-transition state of one sprint."""
    return f"sprint:{sprint['aggregate_uuid']}@status:{sprint['status']}"


def validate_sprint_status_revision(revision: str) -> str:
    if not isinstance(revision, str) or not _SPRINT_STATUS_REVISION_RE.fullmatch(revision):
        raise ValueError("expected_revision must be a valid sprint status revision")
    return revision


def get_work_item_with_edit_revision(
    conn: sqlite3.Connection, item_id: int
) -> tuple[dict, str] | None:
    """Read an item and its description revision from one SQLite snapshot."""
    return _workitemcore.get_work_item_with_edit_revision(_WorkItemSqlite(conn), item_id)


def update_work_item_description(
    conn: sqlite3.Connection,
    item_id: int,
    description: str,
    *,
    expected_revision: str | None = None,
    actor: str = "actor",
) -> dict:
    """Atomically edit an item and append its immutable audit revision.

    ``expected_revision`` is optional only for compatibility with direct
    backend callers. Catalog and CLI callers always provide the revision read
    from :func:`get_work_item_with_edit_revision`.
    """
    return _workitemcore.update_work_item_description(
        _WorkItemSqlite(conn), item_id, description,
        expected_revision=expected_revision, actor=actor,
    )


def list_work_items(
    conn: sqlite3.Connection,
    sprint_id: int | None = None,
    track_name: str | None = None,
    status: str | None = None,
) -> list[dict]:
    return _workitemcore.list_work_items(_WorkItemSqlite(conn), sprint_id, track_name, status)


class _SessionReleaseSqlite:
    """Caller-owned release SQL; construction performs no reads or writes."""

    def __init__(self, conn):
        self.conn = conn

    def select_active(self, item_id: int, session_id: str) -> list[dict]:
        return [
            dict(row) for row in self.conn.execute(
                "SELECT * FROM reservation WHERE work_item_id = ? AND session_id = ? AND state = 'active'",
                (item_id, session_id),
            ).fetchall()
        ]

    def release_active(self, item_id: int, session_id: str, now: str) -> None:
        self.conn.execute(
            "UPDATE reservation SET state = 'released', released_at = ?, last_activity_at = ? "
            "WHERE work_item_id = ? AND session_id = ? AND state = 'active'",
            (now, now, item_id, session_id),
        )

    def insert_released_event(self, sprint_id: int, item_id: int, reservation_id: int, actor: str) -> None:
        _insert_event(
            self.conn, sprint_id, actor, "reservation.released",
            source_type="system", work_item_id=item_id,
            payload={"reservation_id": reservation_id},
        )


def _release_caller_reservations_locked(
    conn: sqlite3.Connection, item: dict, *, session_id: str | None, actor: str
) -> list[int]:
    """Release the caller's own active reservations on ``item``, in-transaction.

    Only the session named by ``session_id`` matches -- never a bare actor
    name, matching :func:`note_session_activity`.  No session is not an
    error: the caller may hold no reservation at all, and the transition
    still succeeds.
    """
    return _reservationcore._release_caller_reservations(
        _SessionReleaseSqlite(conn), item, session_id=session_id, actor=actor,
    )


def set_work_item_status(
    conn: sqlite3.Connection,
    item_id: int,
    new_status: str,
    actor: str | None = None,
    *,
    expected_revision: str | None = None,
    reason: str | None = None,
    session_id: str | None = None,
) -> None:
    if expected_revision is not None:
        expected_revision = validate_item_status_revision(expected_revision)
    _require_idle_connection(conn, operation="item status mutation")
    wi = _WorkItemSqlite(conn)
    try:
        # SQLite's write transaction is the transition's linearization point.
        # Re-read the item after acquiring it so a stale basis cannot create a
        # coordination event or update a row.
        wi.begin_txn()
        _set_work_item_status_locked(
            conn, wi, item_id, new_status, actor,
            expected_revision=expected_revision, reason=reason, session_id=session_id,
        )
        wi.commit()
    except Exception:
        wi.rollback()
        raise


def _set_work_item_status_locked(
    conn: sqlite3.Connection, wi: _WorkItemSqlite, item_id: int, new_status: str,
    actor: str | None = None, *, expected_revision: str | None = None,
    reason: str | None = None, session_id: str | None = None,
) -> None:
    """Apply the existing transition inside the caller's owned write transaction."""
    p = _workitemcore._LockedStatusParticipant(
        lock_item=lambda iid: wi.lock_for_update("work_item", iid),
        blockers=lambda iid: list_deps_blocking(conn, iid),
        write_status=lambda iid, status: wi.execute(
            f"UPDATE work_item SET status = ?, updated_at = {wi.updated_at_sql} WHERE id = ?",
            (status, iid),
        ),
        decide_accept=lambda item, decision: _decide_locked(conn, item, decision),
        release_session_reservations=lambda item, session, actor_value:
            _release_caller_reservations_locked(conn, item, session_id=session, actor=actor_value),
        end_work_leases=lambda iid, release_reason: None,
        insert_item_released=lambda item, actor_value, payload: _insert_event(
            conn, int(item["sprint_id"]), actor_value, "item-released",
            source_type="system", work_item_id=item_id, payload=payload,
        ),
    )
    _workitemcore._set_work_item_status_locked(
        p, item_id, new_status, actor, expected_revision=expected_revision,
        reason=reason, session_id=session_id, transitions=VALID_TRANSITIONS,
        release_reasons=RELEASE_REASONS, invalid_transition=InvalidTransition,
    )


@contextmanager
def _stale_item_transaction(conn: sqlite3.Connection):
    """Own one stale-item transition and its audit event, not the whole sweep."""
    if conn.in_transaction:
        raise ValueError("stale-item sweep requires an idle SQLite connection")
    try:
        conn.execute("BEGIN IMMEDIATE")
        wi = _WorkItemSqlite(conn)
        yield _maintaincore.StaleItemParticipant(
            lock_item=lambda iid: wi.lock_for_update("work_item", iid),
            get_item=lambda iid: get_work_item(conn, iid),
            get_track=lambda tid: get_track(conn, tid),
            block_item=lambda iid: _set_work_item_status_locked(conn, wi, iid, "blocked"),
            insert_event=lambda *args, **kwargs: _insert_event(conn, *args, **kwargs),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _validate_sprint_transition(current: str, new_status: str) -> None:
    if new_status not in SPRINT_TRANSITIONS[current]:
        allowed = sorted(SPRINT_TRANSITIONS[current]) or "none (terminal)"
        raise InvalidTransition(
            f"cannot transition sprint {current} -> {new_status}. Allowed: {allowed}"
        )


class _SprintStatusSqlite:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    @contextmanager
    def locked_sprint(self, sprint_id: int):
        sprint = get_sprint(self.conn, sprint_id)

        def write_value(value: str):
            self.conn.execute(
                "UPDATE sprint SET status = ? WHERE id = ?", (value, sprint_id),
            )

        yield sprint, write_value

    def revision(self, sprint: dict) -> str:
        return sprint_status_revision(sprint)

    @property
    def invalid_transition(self) -> type[ValueError]:
        return InvalidTransition

    def validate_transition(self, current: str, target: str) -> None:
        _validate_sprint_transition(current, target)


def set_sprint_status(
    conn: sqlite3.Connection,
    sprint_id: int,
    new_status: str,
    *,
    expected_revision: str | None = None,
) -> None:
    if expected_revision is not None:
        expected_revision = validate_sprint_status_revision(expected_revision)
    _require_idle_sprint_connection(conn)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _sprintcore._set_sprint_status_locked(
            _SprintStatusSqlite(conn), sprint_id, new_status, expected_revision,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# --- Event ---
#
# Event-table query shapes live in ``sprintctl.eventcore`` and are shared
# with the PostgreSQL backend; this module supplies only the SQLite
# execution adapter.  Public signatures are unchanged.  Transactional
# operations (create_event, create_archive_import_event,
# close_sprint_with_boundary_event) stay here: they control their own
# commit/rollback boundary and call other backend-specific functions.


class _EventSqlite:
    """SQLite execution adapter for ``eventcore`` event operations."""

    ph = "?"

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def tenant_params(self) -> tuple:
        return ()

    def query_all(self, sql: str, params: tuple) -> list[dict]:
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def insert_uncommitted(self, sql: str, params: tuple) -> int:
        cur = self._conn.execute(sql, params)
        return int(cur.lastrowid)


def _insert_event(
    conn: sqlite3.Connection,
    sprint_id: int,
    actor: str,
    event_type: str,
    source_type: str = "actor",
    work_item_id: int | None = None,
    payload: dict | None = None,
) -> int:
    canonical_payload = _contracts.canonicalize_event_payload(event_type, payload)
    payload_str = json.dumps(canonical_payload)
    return _eventcore.insert_event_row(
        _EventSqlite(conn), sprint_id, actor, event_type, source_type, work_item_id, payload_str
    )


def claim_refusals(conn: sqlite3.Connection, item_ids: list[int]) -> dict[int, list]:
    """Nothing: a local store has no claims, and refuses a start only for blockers."""
    return {}


def _prepare_dispatch_hold(
    conn: sqlite3.Connection, sprint_id: int, item_id: int | None, payload: dict | None
) -> dict:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    item = None
    if item_id is not None:
        item = _WorkItemSqlite(conn).lock_for_update("work_item", item_id)
    return _dispatchcore.prepare_hold(
        payload, sprint_id, item, _list_hold_events(conn, item_id)
    )


def _list_hold_events(conn: sqlite3.Connection, item_id: int | None) -> list[dict]:
    item_ids = [] if item_id is None else [item_id]
    return list_item_events(conn, item_ids, [_dispatchcore.HOLD_EVENT_TYPE])


def create_event(
    conn: sqlite3.Connection,
    sprint_id: int,
    actor: str,
    event_type: str,
    source_type: str = "actor",
    work_item_id: int | None = None,
    payload: dict | None = None,
    *,
    imported: bool = False,
) -> int:
    """Append one event. ``imported`` keeps a copied dispatch hold as it was written."""
    try:
        _contracts.require_generic_event_write_allowed(event_type)
        if event_type == _dispatchcore.HOLD_EVENT_TYPE and not imported:
            payload = _prepare_dispatch_hold(conn, sprint_id, work_item_id, payload)
        canonical_payload = _contracts.canonicalize_event_payload(event_type, payload)
        event_id = _insert_event(
            conn,
            sprint_id,
            actor,
            event_type,
            source_type=source_type,
            work_item_id=work_item_id,
            payload=canonical_payload,
        )
        conn.commit()
        return event_id
    except Exception:
        conn.rollback()
        raise


def create_archive_import_event(
    conn: sqlite3.Connection,
    sprint_id: int,
    actor: str,
    event_type: str,
    source_event_id: int,
    work_item_id: int | None = None,
    payload: dict | None = None,
    *,
    demote_item_edits: bool = False,
) -> int:
    """Insert a typed event as explicit non-authoritative imported history."""
    imported_type, imported_payload = _contracts.canonicalize_event_for_archive_import(
        event_type,
        payload,
        source_event_id,
        demote_item_edits=demote_item_edits,
    )
    if imported_type == event_type and not _contracts.is_archive_only_event_type(event_type):
        raise ValueError(f"{event_type} is not a reserved typed import event")
    try:
        event_id = _insert_event(
            conn,
            sprint_id,
            actor,
            imported_type,
            source_type="system",
            work_item_id=work_item_id,
            payload=imported_payload,
        )
        conn.commit()
        return event_id
    except Exception:
        conn.rollback()
        raise


class _SprintCloseSqlite:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    @contextmanager
    def locked_sprint(self, sprint_id: int):
        row = self.conn.execute(
            "SELECT * FROM sprint WHERE id = ?", (sprint_id,),
        ).fetchone()

        def mark_closed():
            self.conn.execute(
                "UPDATE sprint SET status = 'closed' WHERE id = ?", (sprint_id,),
            )

        yield (dict(row) if row is not None else None), mark_closed

    def revision(self, sprint: dict) -> str:
        return sprint_status_revision(sprint)

    def validate_transition(self, current: str, target: str) -> None:
        _validate_sprint_transition(current, target)

    def insert_event(self, *args, **kwargs) -> int:
        return _insert_event(self.conn, *args, **kwargs)


def close_sprint_with_boundary_event(
    conn: sqlite3.Connection,
    sprint_id: int,
    actor: str,
    *,
    expected_revision: str | None = None,
) -> int:
    """Atomically close an active sprint and append its local boundary event."""
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("actor must be a non-empty string")
    if expected_revision is not None:
        expected_revision = validate_sprint_status_revision(expected_revision)
    _require_idle_sprint_connection(conn)
    try:
        conn.execute("BEGIN IMMEDIATE")
        event_id = _sprintcore._close_sprint_with_boundary_event(
            _SprintCloseSqlite(conn), sprint_id, actor, expected_revision,
        )
        conn.commit()
        return event_id
    except Exception:
        conn.rollback()
        raise


def list_events(conn: sqlite3.Connection, sprint_id: int) -> list[dict]:
    return _eventcore.list_events(_EventSqlite(conn), sprint_id)


def list_item_events(conn: sqlite3.Connection, item_ids: list[int], event_types: list[str]) -> list[dict]:
    return _eventcore.list_item_events(_EventSqlite(conn), item_ids, event_types)


def list_events_limited(conn: sqlite3.Connection, sprint_id: int, limit: int = 50) -> list[dict]:
    return _eventcore.list_events_limited(_EventSqlite(conn), sprint_id, limit)


def list_takeup_history(
    conn: sqlite3.Connection,
    sprint_id: int | None = None,
) -> dict[str, list[dict]]:
    """Return active and released sprint takeup rows derived from events."""
    return _eventcore.list_takeup_history(_EventSqlite(conn), sprint_id)


def list_active_takeups(
    conn: sqlite3.Connection,
    sprint_id: int | None = None,
) -> list[dict]:
    return _eventcore.list_active_takeups(_EventSqlite(conn), sprint_id)


def list_knowledge_candidates(conn: sqlite3.Connection, sprint_id: int) -> list[dict]:
    """Return events of knowledge types for a sprint, with payload deserialized."""
    return _eventcore.list_knowledge_candidates(_EventSqlite(conn), sprint_id)


# --- Advisory reservations -------------------------------------------------
#
# Unlike legacy claims these rows are never credentials.  Keep these operations
# here beside the existing repository facade so local callers do not need to
# know which backend owns the SQL transaction.

def _reservation_event(conn: sqlite3.Connection, row: dict, event_type: str, actor: str, payload: dict) -> None:
    item = get_work_item(conn, int(row["work_item_id"]))
    if item is not None:
        create_event(conn, sprint_id=item["sprint_id"], work_item_id=item["id"], actor=actor,
                     event_type=event_type, source_type="system", payload=payload)


def _reservation_row(conn: sqlite3.Connection, reservation_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM reservation WHERE id = ?", (reservation_id,)).fetchone()
    return dict(row) if row else None


def get_reservation(conn: sqlite3.Connection, reservation_id: int) -> dict | None:
    row = _reservation_row(conn, reservation_id)
    return _reservation.display(row) if row else None


def list_reservations(conn: sqlite3.Connection, work_item_id: int | None = None, *, active_only: bool = True) -> list[dict]:
    where, params = [], []
    if work_item_id is not None:
        where.append("work_item_id = ?")
        params.append(work_item_id)
    if active_only:
        where.append("state = 'active'")
    clause = " WHERE " + " AND ".join(where) if where else ""
    rows = conn.execute(f"SELECT * FROM reservation{clause} ORDER BY last_activity_at DESC, id DESC", tuple(params)).fetchall()
    return [_reservation.display(dict(row)) for row in rows]


def write_scope_overlaps(conn: sqlite3.Connection, *, home: str) -> dict:
    """``write_scope.overlap_report`` over this store; one query, so one snapshot."""
    rows = conn.execute(
        "SELECT r.id, r.work_item_id AS item_id, r.actor, w.acceptance_contract FROM reservation r "
        "LEFT JOIN work_release w ON w.work_item_id = r.work_item_id AND w.release_digest = r.release_digest "
        "WHERE r.state = 'active' AND r.role = 'execution'"
    ).fetchall()
    return _write_scope.overlap_report(
        [{**dict(row), "acceptance_contract": None if row["acceptance_contract"] is None
          else json.loads(row["acceptance_contract"])} for row in rows],
        home=home,
    )


def list_reservations_by_sprint(conn: sqlite3.Connection, sprint_id: int, *, active_only: bool = True) -> list[dict]:
    clause = "AND r.state = 'active'" if active_only else ""
    rows = conn.execute(
        "SELECT r.* FROM reservation r JOIN work_item w ON w.id = r.work_item_id "
        "WHERE w.sprint_id = ? " + clause + " ORDER BY r.last_activity_at DESC, r.id DESC",
        (sprint_id,),
    ).fetchall()
    return [_reservation.display(dict(row)) for row in rows]


class _ReservationAdmissionSqlite:
    """Noncommitting SQL operations inside the existing admission owner."""

    def __init__(self, conn, item_id):
        self.conn, self.item_id = conn, item_id

    def release_basis(self):
        return _release_basis(self.conn, self.item_id)

    def freeze_release(self, item, revision, revise_count, actor, contract):
        return _freeze_release(self.conn, item, revision, revise_count,
            actor=actor, acceptance_contract=contract)

    def active_reservations(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM reservation WHERE work_item_id = ? AND state = 'active' ORDER BY id",
            (self.item_id,),
        ).fetchall()]

    def interrupt_execution(self, selected, now, reason):
        self.conn.execute(
            "UPDATE reservation SET state = 'interrupted', released_at = ?, interruption_reason = ? "
            "WHERE work_item_id = ? AND state = 'active' AND role = 'execution'",
            (now, reason, self.item_id),
        )

    def insert_reservation(self, session_id, actor, role, now, correlation_ref, release_digest):
        cur = self.conn.execute(
            "INSERT INTO reservation(work_item_id, session_id, actor, role, state, created_at, last_activity_at, correlation_ref, release_digest) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?)",
            (self.item_id, session_id, actor, role, now, now, correlation_ref, release_digest),
        )
        return cur.lastrowid

    def read_inserted(self, reservation_id):
        row = _reservation_row(self.conn, reservation_id)
        assert row is not None
        return row

    def event_item(self):
        item = get_work_item(self.conn, self.item_id)
        assert item is not None
        return item

    def event(self, item, row, kind, actor, payload):
        _reservation_event_in_transaction(self.conn, item, row, kind, actor, payload)


def reserve(conn: sqlite3.Connection, work_item_id: int, *, actor: str, session_id: str,
            role: str = _reservation.DEFAULT_ROLE, correlation_ref: str | None = None,
            interrupt_existing: bool = False, expected_revision: str | None = None,
            acceptance_contract: dict | None = None) -> dict:
    """Register a reservation, reporting -- never refusing -- overlap.

    Overlapping reservations are the expected case for collaborating sessions,
    so this always commits and returns the conflict set alongside the new row.
    ``interrupt_existing`` is a deliberate takeover: it interrupts the active
    execution reservations it displaced and records why, which is a different
    act from merely coexisting with them.

    An ``execution`` reservation freezes the item's Release in the same
    transaction (idempotently) and records its digest.  A queued request whose
    ``expected_revision`` basis moved on is refused with
    :class:`sprintctl.releases.StaleReleaseBasis`.
    """
    role = _reservation.normalize_role(role)
    if expected_revision is not None:
        expected_revision = _releases.validate_basis(expected_revision)
    contract = _releases.normalize_acceptance_contract(acceptance_contract)
    if "review_protocol" in contract:
        raise ValueError("browser review releases require the PostgreSQL owner")
    if contract.get("verification_profile") == _releases.INDEPENDENT_PROFILE:
        raise ValueError(
            "independent checks require the PostgreSQL owner: a local store authenticates "
            "nobody, so it cannot tell the verifier from the worker"
        )
    if get_work_item(conn, work_item_id) is None:
        raise ValueError(f"Work item #{work_item_id} not found")
    _require_idle_connection(conn, operation="reservation admission")
    now = _reservation.now_text()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Reservation admission and maintenance activation are mutually
        # exclusive: activation gates on "zero active reservations", so a
        # reservation granted under a live capability would silently break the
        # window it protects.  BEGIN IMMEDIATE's whole-database lock supplies
        # the serialization that PostgreSQL takes an advisory lock for.  This
        # is the only remaining refusal -- it is a property of the repository,
        # not of who else is working on the item.
        if conn.execute(
            "SELECT 1 FROM maintenance_capability WHERE state IN ('active','observing') "
            "AND julianday(expires_at) > julianday('now') LIMIT 1"
        ).fetchone() is not None:
            conn.rollback()
            raise ReservationConflict(
                "reservations are disabled while an exact-plan maintenance capability is active"
            )
        result = _reservationcore._reserve_admitted(
            _ReservationAdmissionSqlite(conn, work_item_id), work_item_id,
            actor=actor, session_id=session_id, role=role, now=now,
            correlation_ref=correlation_ref, interrupt_existing=interrupt_existing,
            expected_revision=expected_revision, contract=contract,
        )
        conn.commit()
        return result
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def _reservation_event_in_transaction(conn: sqlite3.Connection, item: dict, row: dict,
                                      event_type: str, actor: str, payload: dict) -> None:
    """Participate in the reservation transaction without committing it."""
    _contracts.require_generic_event_write_allowed(event_type)
    _insert_event(conn, item["sprint_id"], actor, event_type,
                  source_type="system", work_item_id=row["work_item_id"], payload=payload)


def note_session_activity(conn: sqlite3.Connection, work_item_id: int, *, session_id: str | None) -> list[dict]:
    """Bump the activity clock for reservations the caller's session holds.

    Activity is an operational heuristic, not a heartbeat and not proof of
    ownership: a successful item-scoped mutation attributable to the
    reservation's *session* is evidence that session is still working. Reads
    never qualify, and a matching actor name is not enough -- only the session
    that registered the reservation (or was reassigned it) can move its clock.
    """
    if not session_id:
        return []
    rows = conn.execute(
        "SELECT * FROM reservation WHERE work_item_id = ? AND session_id = ? AND state = 'active'",
        (work_item_id, session_id),
    ).fetchall()
    if not rows:
        return []
    now = _reservation.now_text()
    conn.execute(
        "UPDATE reservation SET last_activity_at = ? WHERE work_item_id = ? AND session_id = ? AND state = 'active'",
        (now, work_item_id, session_id),
    )
    conn.commit()
    return [_reservation.display(dict(_reservation_row(conn, row["id"]))) for row in rows]


class _ReservationLifecycleSqlite:
    """Private SQL participant for the shared reservation lifecycle workflow."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def peek(self, ident: int) -> dict | None:
        return _reservation_row(self.conn, ident)

    def event(self, item: dict, row: dict, kind: str, actor: str, payload: dict) -> None:
        _reservation_event_in_transaction(self.conn, item, row, kind, actor, payload)

    @contextmanager
    def transaction(self):
        # Refuse composition before entering our rollback handler.
        if self.conn.in_transaction:
            raise ValueError("reservation lifecycle requires an idle SQLite connection")
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            yield
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def lock_one(self, ident: int) -> tuple[dict, dict] | None:
        # BEGIN IMMEDIATE excludes other writers before this revalidation.
        row = self.peek(ident)
        if row is None:
            return None
        item = self.conn.execute("SELECT * FROM work_item WHERE id = ?", (row['work_item_id'],)).fetchone()
        return (dict(item), row) if item else None

    def lock_stale(self, cutoff: str) -> list[tuple[dict, dict]]:
        rows = self.conn.execute(
            "SELECT r.* FROM reservation r JOIN work_item i ON i.id = r.work_item_id "
            "WHERE r.state = 'active' AND r.last_activity_at <= ? AND i.status <> 'done' ORDER BY r.id",
            (cutoff,),
        ).fetchall()
        return [(dict(self.conn.execute("SELECT * FROM work_item WHERE id = ?", (r['work_item_id'],)).fetchone()), dict(r)) for r in rows]

    def _update(self, row: dict, assignment: str, params: tuple) -> dict:
        self.conn.execute(f"UPDATE reservation SET {assignment} WHERE id = ?", (*params, row['id']))
        updated = self.peek(row['id'])
        assert updated is not None
        return updated

    def touch(self, row: dict, now: str, correlation: str | None) -> dict:
        return self._update(row, "last_activity_at = ?, correlation_ref = COALESCE(?, correlation_ref)", (now, correlation))

    def reassign(self, row: dict, now: str, actor: str, session: str, correlation: str | None) -> dict:
        return self._update(row, "actor = ?, session_id = ?, last_activity_at = ?, correlation_ref = COALESCE(?, correlation_ref)", (actor, session, now, correlation))

    def release(self, row: dict, now: str) -> dict:
        return self._update(row, "state = 'released', released_at = ?, last_activity_at = ?", (now, now))

    def interrupt(self, row: dict, now: str, reason: str) -> dict:
        return self._update(row, "state = 'interrupted', released_at = ?, interruption_reason = ?", (now, reason))


def touch_reservation(conn: sqlite3.Connection, reservation_id: int, *, session_id: str,
                      correlation_ref: str | None = None) -> dict:
    return _reservationcore.touch(_ReservationLifecycleSqlite(conn), reservation_id,
        session_id=session_id, correlation_ref=correlation_ref)


def reassign_reservation(conn: sqlite3.Connection, reservation_id: int, *, actor: str, session_id: str,
                         correlation_ref: str | None = None) -> dict:
    return _reservationcore.reassign(_ReservationLifecycleSqlite(conn), reservation_id,
        actor=actor, session_id=session_id, correlation_ref=correlation_ref)


def release_reservation(conn: sqlite3.Connection, reservation_id: int, *, actor: str | None = None) -> dict:
    return _reservationcore.release(_ReservationLifecycleSqlite(conn), reservation_id, actor=actor)


def sweep_stale_reservations(conn: sqlite3.Connection, *, now: str | None = None,
                             interrupt_after: timedelta | None = None) -> list[dict]:
    """Atomically interrupt the selected idle reservations of open items."""
    return _reservationcore.sweep(_ReservationLifecycleSqlite(conn), now=now, interrupt_after=interrupt_after)


# --- Ref ---
#
# Ref-table query shapes live in ``sprintctl.refcore`` and are shared with
# the PostgreSQL backend; this module supplies only the SQLite execution
# adapter.  Public signatures are unchanged.


class _RefSqlite:
    """SQLite execution adapter for ``refcore`` ref operations."""

    ph = "?"

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def tenant_params(self) -> tuple:
        return ()

    def query_one(self, sql: str, params: tuple) -> dict | None:
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def query_all(self, sql: str, params: tuple) -> list[dict]:
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def mutate(self, sql: str, params: tuple) -> None:
        self._conn.execute(sql, params)
        self._conn.commit()

    def insert_id(self, sql: str, params: tuple) -> int:
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur.lastrowid


def add_ref(
    conn: sqlite3.Connection,
    work_item_id: int,
    ref_type: str,
    url: str,
    label: str = "",
) -> int:
    if ref_type not in REF_TYPES:
        raise ValueError(f"Invalid ref_type '{ref_type}'. Must be one of: {', '.join(REF_TYPES)}")
    url = _normalize_ref_target(url, ref_type)
    item = get_work_item(conn, work_item_id)
    if item is None:
        raise ValueError(f"Work item #{work_item_id} not found")
    return _refcore.add_ref(_RefSqlite(conn), work_item_id, ref_type, url, label)


def list_refs(conn: sqlite3.Connection, work_item_id: int) -> list[dict]:
    return [_serialize_ref(r) for r in _refcore.list_refs(_RefSqlite(conn), work_item_id)]


def list_refs_for_items(conn: sqlite3.Connection, work_item_ids: list[int]) -> dict[int, list[dict]]:
    rows = _refcore.list_refs_for_items(_RefSqlite(conn), work_item_ids)
    refs_by_item: dict[int, list[dict]] = {}
    for r in rows:
        refs_by_item.setdefault(r["work_item_id"], []).append(_serialize_ref(r))
    return refs_by_item


def remove_ref(conn: sqlite3.Connection, ref_id: int, work_item_id: int) -> None:
    _refcore.remove_ref(_RefSqlite(conn), ref_id, work_item_id)


# --- Dep ---
#
# Dep-table query shapes live in ``sprintctl.depcore`` and are shared with
# the PostgreSQL backend; this module supplies only the SQLite execution
# adapter.  Public signatures are unchanged.


class _DepSqlite:
    """SQLite execution adapter for ``depcore`` dep operations."""

    ph = "?"
    lock_removal_sql = ""

    def __init__(self, conn: sqlite3.Connection, *, commit_insert: bool = True) -> None:
        self._conn = conn
        self._commit_insert = commit_insert

    def tenant_params(self) -> tuple:
        return ()

    def query_one(self, sql: str, params: tuple) -> dict | None:
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def query_all(self, sql: str, params: tuple) -> list[dict]:
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    @contextmanager
    def atomic(self):
        # A caller's open transaction keeps its writes if this block fails and,
        # as with the other dep writes, is committed when it succeeds.
        nested = self._conn.in_transaction
        self._conn.execute("SAVEPOINT dep_write" if nested else "BEGIN IMMEDIATE")
        try:
            yield
            self._conn.commit()
        except Exception:
            if nested:
                self._conn.execute("ROLLBACK TO dep_write")
                self._conn.execute("RELEASE dep_write")
            else:
                self._conn.rollback()
            raise

    def execute(self, sql: str, params: tuple) -> None:
        self._conn.execute(sql, params)

    def insert_event(self, *args, **fields) -> int:
        return _insert_event(self._conn, *args, **fields)

    def insert_ignore(
        self, columns: tuple[str, ...], values: tuple, conflict_cols: tuple[str, ...]
    ) -> None:
        col_list = ", ".join(columns)
        placeholders = ", ".join(["?"] * len(values))
        self._conn.execute(
            f"INSERT OR IGNORE INTO dep ({col_list}) VALUES ({placeholders})",
            values,
        )
        if self._commit_insert:
            self._conn.commit()

    def join_tenant_clause(self, left_alias: str, right_alias: str) -> str:
        return ""


def add_dep(
    conn: sqlite3.Connection,
    item_id: int,
    blocked_item_id: int,
) -> int:
    """Record that item_id must be done before blocked_item_id can start.

    Both items must exist. An item cannot depend on itself.
    Duplicate deps are ignored (returns existing dep id).
    """
    _depcore._validate_add_dep(
        item_id, blocked_item_id, get_item=lambda ident: get_work_item(conn, ident)
    )
    return _depcore.add_dep(_DepSqlite(conn), item_id, blocked_item_id)


def list_deps_blocking(conn: sqlite3.Connection, item_id: int) -> list[dict]:
    """Return deps where item_id is blocked — i.e. items that must complete first."""
    return _depcore.list_deps_blocking(_DepSqlite(conn), item_id)


#: Every edge that can hold an item. A local store has one repository, so there
#: are no edges from others to add; ``pg.list_blockers`` adds them.
list_blockers = list_deps_blocking


def list_deps_blocked_by(conn: sqlite3.Connection, item_id: int) -> list[dict]:
    """Return deps where item_id is the blocker — i.e. items waiting on it."""
    return _depcore.list_deps_blocked_by(_DepSqlite(conn), item_id)


def remove_dep(
    conn: sqlite3.Connection, dep_id: int, item_id: int, *, actor: str = "actor"
) -> None:
    """Remove a dep and record its removal. item_id may be either side."""
    _depcore.remove_dep(_DepSqlite(conn), dep_id, item_id, actor=actor)


def get_ready_items(
    conn: sqlite3.Connection,
    sprint_id: int,
) -> list[dict]:
    """Return pending items in the sprint that have no unresolved blocking deps.

    An item is ready if all its blockers (items that must complete first) are done
    and none was abandoned (:func:`blockers.is_unresolved`).
    Items with no deps at all are always ready.
    """
    items = list_work_items(conn, sprint_id=sprint_id, status="pending")
    return _depcore._ready_items(items, lambda ident: list_deps_blocking(conn, ident))


# --- Work decisions (TS-5): the only writer of terminal status ---


def _decision_rows(cur: sqlite3.Cursor) -> list[dict]:
    columns = [column[0] for column in cur.description]
    return [_decision_row(dict(zip(columns, row))) for row in cur.fetchall()]


def _decision_row(row: dict) -> dict:
    decision = dict(row)
    digests = decision.get("evidence_digests")
    if isinstance(digests, str):
        decision["evidence_digests"] = json.loads(digests)
    return decision


def _decide_locked(conn: sqlite3.Connection, item: dict, decision: dict) -> dict:
    """Record one normalized decision inside the caller's write transaction.

    The decision row is written first and a terminal kind then closes the item
    in one statement that binds it, which is the order the triggers require.
    """

    if decision["kind"] == "accept" and conn.execute(
        "SELECT 1 FROM work_release r WHERE r.work_item_id=? "
        "AND json_extract(r.acceptance_contract, '$.review_protocol')=? "
        "AND r.revise_count=(SELECT count(*) FROM work_decision d "
        "WHERE d.work_item_id=r.work_item_id AND d.kind='revise') LIMIT 1",
        (item["id"], _releases.BROWSER_REVIEW_PROTOCOL),
    ).fetchone() is not None:
        raise InvalidTransition("This release requires acceptance of an exact report by a browser reviewer")
    if decision["kind"] == "accept" and conn.execute(
        "SELECT 1 FROM work_release WHERE work_item_id=? "
        "AND json_extract(acceptance_contract, '$.verification_profile')=? LIMIT 1",
        (item["id"], _releases.INDEPENDENT_PROFILE),
    ).fetchone() is not None:
        raise InvalidTransition(
            "This work requires independent checks, which a local store cannot establish: "
            "it authenticates nobody"
        )

    def successor_exists(superseded_by):
        return (
            conn.execute("SELECT 1 FROM work_item WHERE id = ?", (superseded_by,)).fetchone()
            is not None
        )

    def resolve_release(item_id, requested_digest):
        return _decision_release(conn, item_id, requested_digest)

    def insert(item_id, decision, release_digest, superseded_by):
        cur = conn.execute(
            "INSERT INTO work_decision (kind, work_item_id, release_digest, evidence_digests, "
            "rationale, actor, superseded_by_item_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                decision["kind"],
                item_id,
                release_digest,
                json.dumps(decision["evidence_digests"]),
                decision["rationale"],
                decision["actor"],
                superseded_by,
            ),
        )
        decision_id = cur.lastrowid
        return decision_id

    def stamp_reports(item_id, handle):
        pass  # SQLite has no awaiting-report store.

    def bind_legacy(item_id, resolution, handle):
        # Bind the historical closure without rewriting its status or close time.
        conn.execute(
            "UPDATE work_item SET resolution = ?, terminal_decision_id = ? WHERE id = ?",
            (resolution, handle, item_id),
        )

    def close_terminal(item_id, resolution, handle):
        conn.execute(
            "UPDATE work_item SET status = 'done', resolution = ?, terminal_decision_id = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id = ?",
            (resolution, handle, item_id),
        )

    def settle_active_leases(item_id, resolution):
        pass  # SQLite has no work-lease store.

    def result(handle):
        return _decision_rows(
            conn.execute("SELECT * FROM work_decision WHERE id = ?", (handle,))
        )[0]

    participant = _workitemcore._DecisionWriteParticipant(
        successor_exists=successor_exists,
        resolve_release=resolve_release,
        insert=insert,
        stamp_reports=stamp_reports,
        bind_legacy=bind_legacy,
        close_terminal=close_terminal,
        settle_active_leases=settle_active_leases,
        result=result,
    )

    return _workitemcore._write_decision_locked(
        participant, item, decision, invalid_transition=InvalidTransition,
    )


def record_decision(
    conn: sqlite3.Connection,
    item_id: int,
    kind: str,
    *,
    actor: str,
    rationale: str = "",
    evidence_digests: list[str] | None = None,
    release_digest: str | None = None,
    superseded_by_item_id: int | None = None,
    expected_revision: str | None = None,
    idempotency_key: str | None = None,
) -> dict:
    """Record a work decision and apply its terminal effect atomically."""
    recorded, _replayed = record_decision_keyed(
        conn,
        item_id,
        kind,
        actor=actor,
        rationale=rationale,
        evidence_digests=evidence_digests,
        release_digest=release_digest,
        superseded_by_item_id=superseded_by_item_id,
        expected_revision=expected_revision,
        idempotency_key=idempotency_key,
    )
    return recorded


def _keyed_decision(conn: sqlite3.Connection, idempotency_key: str) -> dict | None:
    rows = _decision_rows(
        conn.execute(
            "SELECT d.* FROM event e JOIN work_decision d "
            "ON d.id = CAST(json_extract(e.payload, '$.decision_id') AS INTEGER) "
            "WHERE e.event_type = ? AND json_extract(e.payload, '$.idempotency_key') = ? "
            "ORDER BY e.id LIMIT 1",
            (_decisions.ITEM_DECIDED_EVENT_TYPE, idempotency_key),
        )
    )
    return rows[0] if rows else None


def record_decision_keyed(
    conn: sqlite3.Connection,
    item_id: int,
    kind: str,
    *,
    actor: str,
    rationale: str = "",
    evidence_digests: list[str] | None = None,
    release_digest: str | None = None,
    superseded_by_item_id: int | None = None,
    expected_revision: str | None = None,
    idempotency_key: str | None = None,
) -> tuple[dict, bool]:
    """Record a decision; return it and whether it replayed an earlier request.

    With ``idempotency_key``, a request that repeats an earlier one under the
    same key returns the decision that request recorded; the same key with a
    different request raises :class:`~sprintctl.decisions.IdempotencyConflict`.
    """
    decision = _decisions.normalize_decision(
        kind,
        actor=actor,
        rationale=rationale,
        evidence_digests=evidence_digests,
        release_digest=release_digest,
        superseded_by_item_id=superseded_by_item_id,
    )
    idempotency_key = _decisions.validate_idempotency_key(idempotency_key)
    if expected_revision is not None:
        expected_revision = validate_item_status_revision(expected_revision)
    try:
        # BEGIN IMMEDIATE takes the database write lock before the key lookup,
        # so two requests with one key serialize whatever items they name
        # (PostgreSQL takes an advisory lock on the key instead).
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        def lock_item(ident):
            row = conn.execute("SELECT * FROM work_item WHERE id = ?", (ident,)).fetchone()
            return dict(row) if row is not None else None

        outcome = _workitemcore._record_decision_keyed_locked(
            _workitemcore._KeyedDecisionParticipant(
                lock_item=lock_item,
                keyed_decision=lambda key: _keyed_decision(conn, key),
                status_revision=lambda item: item_status_revision(item),
                decide=lambda item, value: _decide_locked(conn, item, value),
            ),
            item_id, decision, idempotency_key=idempotency_key,
            expected_revision=expected_revision,
        )
        if outcome.replayed:
            conn.rollback()
            return outcome.recorded, True
        item, recorded, remark = outcome.item, outcome.recorded, outcome.legacy_remark
        _insert_event(
            conn,
            int(item["sprint_id"]),
            decision["actor"],
            _decisions.ITEM_DECIDED_EVENT_TYPE,
            work_item_id=item_id,
            payload=_decisions.decided_event_payload(
                recorded, idempotency_key, legacy_remark=remark
            ),
        )
        conn.commit()
        return recorded, False
    except Exception:
        conn.rollback()
        raise


def list_decisions(conn: sqlite3.Connection, item_id: int | None = None) -> list[dict]:
    """Return work decisions, oldest first."""
    if item_id is None:
        return _decision_rows(conn.execute("SELECT * FROM work_decision ORDER BY id"))
    return _decision_rows(
        conn.execute(
            "SELECT * FROM work_decision WHERE work_item_id = ? ORDER BY id", (item_id,)
        )
    )


def list_unbound(
    conn: sqlite3.Connection,
    *,
    sprint_id: int | None = None,
    category: str | None = None,
    limit: int | None = None,
) -> dict:
    """Items not bound to a decision, by category (see :mod:`sprintctl.unbound`)."""

    def query_all(sql: str, params: dict) -> list[dict]:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]

    result = _unbound.list_unbound(
        query_all,
        param=lambda name: f":{name}",
        tenant=lambda alias: "",
        params={},
        sprint_id=sprint_id,
        category=category,
        limit=limit,
    )
    # #2446: reported alongside the categories, not one of them and not
    # filtered by --category.  Report-only -- see list_unmet_obligations.
    result["unmet_obligations"] = list_unmet_obligations(conn, sprint_id=sprint_id, limit=limit)
    return result


# --- Releases (S3 PR2) ---
#
# What an execution reservation froze.  See ``sprintctl.releases`` for the
# digest and the "current release" rule; PostgreSQL mirrors every function.


def _release_basis(conn: sqlite3.Connection, item_id: int) -> tuple[dict, str, int]:
    """Read the basis inside the caller's SQLite transaction."""
    row = conn.execute(
        _releasecore._basis_query(ph="?", tenant_scoped=False, lock_item=False),
        (_contracts.ITEM_EDITED_EVENT_TYPE, item_id),
    ).fetchone()
    return _releasecore._basis_from_item(
        dict(row) if row is not None else None,
        item_id,
        description_revision=lambda item, version: _description_revision(item, version),
    )


def _freeze_release(
    conn: sqlite3.Connection,
    item: dict,
    revision: str,
    revise_count: int,
    *,
    actor: str,
    acceptance_contract: dict,
) -> str:
    """Create the release for an item's current state, idempotently."""
    refs = [
        dict(row)
        for row in conn.execute(
            "SELECT ref_type, url, label FROM ref WHERE work_item_id = ?", (item["id"],)
        ).fetchall()
    ]
    canonicalize_refs = _releases.canonical_context_refs

    def insert(values_supplier):
        conn.execute(
            "INSERT OR IGNORE INTO work_release (work_item_id, item_revision, revise_count, "
            "release_digest, acceptance_contract, context_refs, actor) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            values_supplier(),
        )

    return _releasecore._freeze(
        item, revision, revise_count, actor=actor,
        acceptance_contract=acceptance_contract, refs=refs,
        canonicalize_refs=canonicalize_refs, insert=insert,
    )


def _current_release_row(conn: sqlite3.Connection, item_id: int) -> dict | None:
    row = conn.execute(
        _releasecore._current_release_query(ph="?", tenant_scoped=False),
        (item_id,),
    ).fetchone()
    return _releases.release_row(dict(row)) if row else None


def _decision_release(
    conn: sqlite3.Connection, item_id: int, release_digest: str | None
) -> str | None:
    """Default a decision's release to the current one; refuse a foreign one."""
    def member(digest):
        return conn.execute(
            "SELECT 1 FROM work_release WHERE release_digest = ? AND work_item_id = ?",
            (digest, item_id),
        ).fetchone() is not None

    return _releasecore._resolve_decision_release(
        item_id, release_digest,
        current=lambda: _current_release_row(conn, item_id), member=member,
    )


def get_release(conn: sqlite3.Connection, digest: str) -> dict | None:
    """Return one release by digest."""
    digest = _releases.validate_digest(digest)
    row = conn.execute(
        "SELECT * FROM work_release WHERE release_digest = ?", (digest,)
    ).fetchone()
    return _releases.release_row(dict(row)) if row else None


def list_releases(conn: sqlite3.Connection, work_item_id: int) -> list[dict]:
    """Return an item's releases, oldest first."""
    return [
        _releases.release_row(dict(row))
        for row in conn.execute(
            "SELECT * FROM work_release WHERE work_item_id = ? ORDER BY id", (work_item_id,)
        ).fetchall()
    ]


def current_release(conn: sqlite3.Connection, work_item_id: int) -> dict | None:
    """Return the item's current release, or None after a revise decision."""
    return _current_release_row(conn, work_item_id)


class _ObligationsSqlite:
    """Backend reads for the private shared obligation report."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def release(self, digest: str) -> dict | None:
        return get_release(self.conn, digest)

    def accepted_decisions(self, digest: str) -> list[dict]:
        return _decision_rows(self.conn.execute(
            "SELECT * FROM work_decision WHERE release_digest = ? AND kind = 'accept'",
            (digest,),
        ))

    def release_digests(self, sprint_id: int | None) -> list[str]:
        sprint_clause = ""
        params: list = []
        if sprint_id is not None:
            sprint_clause = " AND wi.sprint_id = ?"
            params.append(sprint_id)
        rows = self.conn.execute(
            "SELECT DISTINCT wr.release_digest FROM work_release wr "
            "JOIN work_item wi ON wi.id = wr.work_item_id "
            "WHERE json_type(wr.acceptance_contract, '$.evidence_obligations') = 'array' "
            "AND json_array_length(wr.acceptance_contract, '$.evidence_obligations') > 0"
            f"{sprint_clause}",
            params,
        ).fetchall()
        return [row["release_digest"] for row in rows]


def unmet_obligations(conn: sqlite3.Connection, release_digest: str) -> list[dict]:
    """Report a release's declared evidence obligations that went unmet (#2446).

    A Release's ``acceptance_contract`` may declare ``evidence_obligations``:
    labels naming evidence it owes.  For every ``accept`` Decision bound to
    this release, this returns the declared labels that have no matching
    evidence.  Evidence digests carry no ``kind`` in the current schema (a
    digest is just a sha256 hex string, see :mod:`sprintctl.decisions`), so
    the rule that applies is the fallback one: any evidence digest on the
    Decision satisfies every declared label, and a Decision with none leaves
    them all unmet.

    Returns ``[]`` when the release has no declared obligations (including
    when it does not exist) and never raises for that case.  This is a pure
    report: nothing here is consulted by a transition or a validator.
    """
    return _obligationscore.unmet_obligations(_ObligationsSqlite(conn), release_digest)


def list_unmet_obligations(
    conn: sqlite3.Connection, *, sprint_id: int | None = None, limit: int | None = None
) -> dict:
    """All unmet evidence obligations, across every release that declares them.

    Same shape as one category of :func:`sprintctl.unbound.list_unbound`: a
    total ``count`` and up to ``limit`` ``items`` rows.  See
    :func:`unmet_obligations` for the matching rule.
    """
    return _obligationscore.list_unmet_obligations(_ObligationsSqlite(conn), sprint_id=sprint_id, limit=limit)


def list_release_commits(conn: sqlite3.Connection, digest: str) -> list[dict]:
    """Return the commits observed for a release, oldest first."""
    digest = _releases.validate_digest(digest)
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM release_commit WHERE release_digest = ? ORDER BY id", (digest,)
        ).fetchall()
    ]


def item_release_revision(conn: sqlite3.Connection, work_item_id: int) -> str:
    """Return the item revision an execution reservation would freeze now."""
    return _release_basis(conn, work_item_id)[1]


@contextmanager
def legacy_import_gate(conn: sqlite3.Connection):
    """Admit rows that were legacy at their source, inside the caller's txn."""
    conn.execute("INSERT INTO legacy_import_gate (opened) VALUES (1)")
    try:
        yield
    finally:
        conn.execute("DELETE FROM legacy_import_gate")




# --- Backlog seeding ---

class _BacklogSeedSqlite:
    """Existing readers and one owned writer transaction per selected event."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def get_sprint(self, ident: int) -> dict | None:
        return get_sprint(self.conn, ident)

    def candidates(self, source: int) -> list[dict]:
        return list_knowledge_candidates(self.conn, source)

    def seeded_event_ids(self, target: int) -> set:
        seeded = set()
        for event in list_events(self.conn, target):
            if event["event_type"] == "backlog-seeded":
                payload = json.loads(event.get("payload") or "{}")
                if "source_event_id" in payload:
                    seeded.add(payload["source_event_id"])
        return seeded

    def candidate(self, source: int, ident: int) -> dict | None:
        placeholders = ", ".join("?" for _ in KNOWLEDGE_EVENT_TYPES)
        row = self.conn.execute(
            "SELECT * FROM event WHERE id = ? AND sprint_id = ? "
            f"AND event_type IN ({placeholders})", (ident, source, *KNOWLEDGE_EVENT_TYPES),
        ).fetchone()
        if row is None:
            return None
        event = dict(row)
        event["payload"] = _decode_event_payload(event)
        return event

    @contextmanager
    def transaction(self, source: int, target: int):
        # Refuse before our rollback handler can touch unrelated caller work.
        if self.conn.in_transaction:
            raise ValueError("backlog seeding requires an idle SQLite connection")
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            wi = _WorkItemSqlite(self.conn, commit_insert=False)
            track = _TrackSqlite(self.conn, commit_insert=False)
            yield _backlogcore.SeedParticipant(
                get_sprint=self.get_sprint, candidate=self.candidate,
                seeded_event_ids=self.seeded_event_ids,
                create_track=lambda sid, name: _trackcore.get_or_create_track(track, sid, name),
                create_item=lambda *args, **kwargs: _workitemcore.create_work_item(wi, *args, **kwargs),
                insert_event=lambda *args, **kwargs: _insert_event(self.conn, *args, **kwargs),
                get_item=lambda ident: get_work_item(self.conn, ident),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise


def backlog_seed_from_candidates(
    conn: sqlite3.Connection,
    source_sprint_id: int,
    target_sprint_id: int,
    actor: str = "system",
) -> list[dict]:
    """Seed each fresh candidate atomically with its linkage and prepared result.

    Return newly created items; earlier candidates survive a later failure.
    Initially empty/all-linked calls do not create a track or commit caller
    work. Deduplication relies on conforming writers and durable link events.
    """
    return _backlogcore.seed_candidates(_BacklogSeedSqlite(conn), source_sprint_id, target_sprint_id, actor)


# --- Database maintenance ---

# recovery_record is deliberately absent: it is this database's own
# operational provenance ("was I recovered, when, from where"), not portable
# business data. Carrying the source's records across would conflate the
# source's history with this database's.
# Decisions precede the items that name them, because the terminal-binding
# triggers read the decision row immediately; the decision's own foreign key
# to its item is deferred to commit (see write_recovery_snapshot).
# Releases before decisions (the decision release guards read them; their
# item foreign key is deferred), decisions before the items that name them.
_RECOVERY_TABLE_ORDER = (
    "sprint", "track", "work_release", "release_commit", "work_decision",
    "work_item", "event", "work_legacy_evidence", "reservation",
    "claim_history", "ref", "dep",
)


class RecoverySchemaMismatch(Exception):
    """A snapshot row's column set does not exactly match the local SQLite table."""

    def __init__(self, table: str, missing: list[str], unexpected: list[str]):
        self.table = table
        self.missing = missing
        self.unexpected = unexpected
        super().__init__(
            f"recovery schema mismatch on '{table}': "
            f"missing={missing} unexpected={unexpected}"
        )


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def write_recovery_snapshot(
    conn: sqlite3.Connection,
    snapshot: dict[str, list[dict]],
    *,
    provenance: dict | None = None,
) -> dict[str, int]:
    """Bulk-insert a repo-scoped Postgres snapshot into a fresh local SQLite
    database, preserving original row IDs. Bypasses status-transition and
    claim-lifecycle validation by design: this restores a prior authoritative
    state rather than replaying business operations.

    Ownership is not restored. Active reservations are recorded as
    'interrupted', and in the archive any surviving claim_token is stripped
    and active claims are closed as 'expired'. A recovered database is a new
    authority instance — work must be re-reserved against it, and the file
    must never carry usable secrets.

    Every snapshot row must match the local table's column set exactly
    (modulo the Postgres-only repo_id); any drift raises
    RecoverySchemaMismatch instead of silently writing partial rows.

    When provenance is given, one row is written to ``recovery_record``
    inside the same transaction, so provenance is all-or-nothing with the
    data. That replaced one synthetic ``recovery.completed`` event per
    recovered sprint: a recovery is a property of the database, not of each
    sprint in it, and the old form both scaled with sprint count and put an
    operational fact into the append-only business event log. Returned counts
    cover source rows only.
    """
    counts: dict[str, int] = {}
    claims_closed = 0
    reservations_interrupted = 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        # ``PRAGMA foreign_keys`` is a no-op inside a transaction, so it never
        # switched checking off here.  Deferring keeps every foreign key
        # checked, at commit, once decisions and items both exist.
        conn.execute("PRAGMA defer_foreign_keys = ON")
        conn.execute("INSERT INTO legacy_import_gate (opened) VALUES (1)")
        for table in _RECOVERY_TABLE_ORDER:
            rows = snapshot.get(table, [])
            table_cols = set(_table_columns(conn, table))
            n = 0
            for row in rows:
                row_cols = set(row) - {"repo_id"}
                if row_cols != table_cols:
                    raise RecoverySchemaMismatch(
                        table=table,
                        missing=sorted(table_cols - row_cols),
                        unexpected=sorted(row_cols - table_cols),
                    )
                insert_cols = [c for c in row if c != "repo_id"]
                values = []
                for col in insert_cols:
                    value = row[col]
                    if table == "event" and col == "payload" and not isinstance(value, str):
                        value = json.dumps(value)
                    elif (
                        table == "work_decision"
                        and col == "evidence_digests"
                        and not isinstance(value, str)
                    ):
                        value = json.dumps(value if value is not None else [])
                    elif (
                        table == "work_release"
                        and col in ("acceptance_contract", "context_refs")
                        and not isinstance(value, str)
                    ):
                        value = _releases.canonical_json(value)
                    elif table == "work_item" and col == "legacy":
                        value = 1 if value else 0
                    elif table == "claim_history" and col == "exclusive":
                        value = 1 if value else 0
                    elif table == "claim_history" and col == "claim_token":
                        # Defence in depth. Migration 20 nulls these at rest,
                        # but a snapshot can come from a remote that has not
                        # reached migration 10 yet, and a recovered file must
                        # never carry proof material either way.
                        value = None
                    elif table == "claim_history" and col == "status" and value == "active":
                        value = "expired"
                        claims_closed += 1
                    elif table == "reservation" and col == "state" and value == "active":
                        # Ownership never survives recovery. The claim path
                        # closed active claims for this reason and the rule
                        # was not ported when reservations replaced them: a
                        # recovered database is a new authority instance, so a
                        # session that held work against the old one must not
                        # appear to still hold it here.
                        value = "interrupted"
                        reservations_interrupted += 1
                    values.append(value)
                placeholders = ",".join("?" for _ in insert_cols)
                conn.execute(
                    f"INSERT INTO {table} ({','.join(insert_cols)}) VALUES ({placeholders})",
                    values,
                )
                n += 1
            counts[table] = n
        if provenance is not None:
            conn.execute(
                "INSERT INTO recovery_record (recovered_at, source_repo_id, "
                "schema_version, source_row_counts, reservations_interrupted, "
                "claims_closed) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    provenance["recovered_at"],
                    provenance["source_repo_id"],
                    CURRENT_SCHEMA_VERSION,
                    json.dumps(counts, sort_keys=True),
                    reservations_interrupted,
                    claims_closed,
                ),
            )
        conn.execute("DELETE FROM legacy_import_gate")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return counts


def vacuum_database(conn: sqlite3.Connection) -> dict:
    """Run VACUUM and report page counts and reclaimed bytes."""
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    pages_before = conn.execute("PRAGMA page_count").fetchone()[0]
    freelist_before = conn.execute("PRAGMA freelist_count").fetchone()[0]
    conn.commit()  # VACUUM cannot run inside a transaction
    conn.execute("VACUUM")
    pages_after = conn.execute("PRAGMA page_count").fetchone()[0]
    return {
        "backend": "local",
        "page_size": page_size,
        "pages_before": pages_before,
        "pages_after": pages_after,
        "freelist_pages_before": freelist_before,
        "bytes_reclaimed": max(0, (pages_before - pages_after) * page_size),
    }


def check_integrity(conn: sqlite3.Connection) -> dict:
    """Run integrity_check and foreign_key_check; report structural health."""
    integrity_rows = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
    fk_rows = [
        {"table": r[0], "rowid": r[1], "parent": r[2], "fk_index": r[3]}
        for r in conn.execute("PRAGMA foreign_key_check").fetchall()
    ]
    table_counts = {}
    for table in (
        "sprint", "track", "work_item", "event", "reservation",
        "claim_history", "ref", "dep", "recovery_record",
    ):
        table_counts[table] = conn.execute(
            f"SELECT COUNT(*) FROM {table}"  # noqa: S608 — fixed identifier set
        ).fetchone()[0]
    ok = integrity_rows == ["ok"] and not fk_rows
    return {
        "backend": "local",
        "ok": ok,
        "integrity_check": integrity_rows,
        "foreign_key_violations": fk_rows,
        "table_counts": table_counts,
    }
