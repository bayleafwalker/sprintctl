"""Repository-scoped work authority service.

The public compatibility module remains sprintctl.application; this module
owns the single-repository service implementation.
"""

from __future__ import annotations

from . import continuation_basis as _continuation_basis

import hashlib
import json
import re
from contextlib import contextmanager
from functools import partial

from .application_common import *
from . import agent_inbox as _inbox
from . import operator_request as _operator_request_contract
from . import approval as _approval
from . import blockers as _blockers
from . import contracts as _contracts
from . import decisions as _decisions
from . import effect_intent as _effect
from . import independent_checks as _independent
from . import effect_verification as _effect_verification
from . import effect_preview as _preview
from . import effect_attempt as _attempt
from . import delegation as _delegation_contract
from . import delegation_pg as _delegation_storage
from . import reservation as _reservation
from . import releases as _releases
from . import volatile_context as _volatile_context


#: MCP tools this repo's E2 record bucket serves (agentops#2466), and the
#: only ``tool`` values ``work.idempotency.*`` accepts -- a whitelist, not a
#: free-form string, so one caller's tool name cannot collide with another's
#: ledger partition by typo or by construction.
_IDEMPOTENT_RECORD_TOOLS = frozenset({
    "register_run", "append_evidence", "write_session_note", "claim_work", "report_outcome",
    "delegate_run", "revoke_delegation",
})


def _identity_binding(context: InvocationContext) -> tuple[str, str]:
    """The (principal_id, workspace_id) a run/evidence/session-note operation
    binds to.  Always the authenticated identity, never a client-supplied
    argument -- mirrors how ``work.identity.current`` treats ``actor``."""
    identity = context.identity
    principal_id = getattr(identity, "principal_id", None)
    workspace_id = getattr(identity, "workspace_id", None)
    if not principal_id or not workspace_id:
        raise ApplicationRejection(
            "identity-unbound",
            "the caller's identity carries no principal_id or workspace_id to bind a run to",
            403,
        )
    return principal_id, workspace_id


def _grant_binding(context: InvocationContext) -> tuple[str | None, str | None]:
    """The caller's OAuth (client_id, grant_id), None where the identity
    asserts none.  Part of a run's binding (vuoro_mcp_edge.runs.RunBinding):
    a run minted under one grant is not another grant's, even for the same
    principal (E2/E3 shared contract section 4)."""
    identity = context.identity
    return (
        getattr(identity, "client_id", None) or None,
        getattr(identity, "grant_id", None) or None,
    )


_TASK_STATUSES = ("pending", "active", "blocked", "done", "cancelled")
_MAX_COMMENT = 4000


def _task_status(item: Mapping[str, Any]) -> str:
    """The item's status in ``update-v1``'s terms."""
    if item["status"] != "done":
        return item["status"]
    if item["resolution"] == "withdrawn":
        return "cancelled"
    return "done" if item["resolution"] in (None, "accepted") else item["resolution"]


_AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,62}")


def _declared_agent(value: Any) -> str | None:
    """The name a bot declares for itself: trimmed, never verified.

    It is recorded beside the actor and decides nothing.
    """
    if value is None:
        return None
    name = value.strip() if isinstance(value, str) else ""
    if not _AGENT_NAME.fullmatch(name):
        raise ApplicationRejection(
            "invalid-arguments",
            "agent must be 1 to 63 letters, digits, spaces, '.', '_' or '-', starting "
            "with a letter or digit; leave it out if you have no name",
            422,
        )
    return name


def _refuse_task_event_type(event_type: str) -> None:
    if event_type in _contracts.TASK_EVENT_TYPES:
        raise ApplicationRejection(
            "event-type-reserved",
            f"{event_type} is reserved: it is recorded by the task and lease operations",
            422,
        )


def _request_digest(tool: str, arguments: dict, *, exclude: frozenset[str] = frozenset()) -> str:
    """sha256 of the tool name and canonical JSON of the non-key arguments.

    Independent of, but deliberately the same shape as,
    ``vuoro_mcp_edge.idempotency.request_digest``: this repo does not depend
    on that package, and the two only need to agree on *behaviour*
    (replay/conflict), never on byte-identical digest values, since each
    lives entirely on its own side of the invoke boundary.

    ``exclude`` additionally drops fields that are not part of the caller's
    request identity even though they travel in ``arguments`` -- e.g.
    ``append_evidence``'s ``chain_seq``/``chain_prev_digest``, which the edge
    computes from the tail it observed before calling, not from anything the
    original tool caller supplied. Digesting them would make a retry's digest
    depend on how far a concurrent, unrelated append has since moved the same
    run's chain, turning an ordinary idempotent replay into a spurious
    ``idempotency-conflict``.
    """
    excluded = {"idempotency_key"} | exclude
    body = {key: value for key, value in arguments.items() if key not in excluded}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{tool}\n{canonical}".encode()).hexdigest()


def _owner_read_digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _owner_text_digest(value: str) -> str:
    """Hash the exact UTF-8 text bytes represented by a bounded excerpt."""
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


@contextmanager
def _capture_application_rejection(errors: list[tuple[str, str, int, Any]]):
    """Let a read-only snapshot finish before re-raising frozen rejections."""
    try:
        yield
    except ApplicationRejection as exc:
        errors.append((exc.code, exc.message, exc.http_status, exc.details))


#: The lease TTL is authority configuration, never the caller's
#: (agentops#253 decision 1): SPRINTCTL_LEASE_TTL_SECONDS, else 600 s.  A
#: tenant runtime serves one workspace, so the environment variable is the
#: per-workspace setting.
DEFAULT_LEASE_TTL_SECONDS = 600
_MAX_OUTCOME_SUMMARY = 4000
_MAX_OUTCOME_PAYLOAD_BYTES = 64 * 1024
_MAX_OUTCOME_CHECKS = 64


#: What an outcome report did to the work (agentops#253 decision 4): the
#: worker reports, the authority settles, and says so.
_SETTLEMENT_EFFECTS = {
    "settled": "settled",
    "recorded": "lease-released",
    "awaiting-verification": "awaiting-verification",
    "rejected": "none",
}


def _lease_ttl() -> int:
    """The authority's lease TTL: the configured value within bounds, or
    the default (a malformed value falls back to the default)."""
    from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

    raw = os.environ.get("SPRINTCTL_LEASE_TTL_SECONDS")
    try:
        value = int(raw) if raw else DEFAULT_LEASE_TTL_SECONDS
    except ValueError:
        value = DEFAULT_LEASE_TTL_SECONDS
    return min(max(value, _pg.LEASE_TTL_MIN_SECONDS), _pg.LEASE_TTL_MAX_SECONDS)


_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


def _idempotency_key(value: Any) -> str:
    if not isinstance(value, str) or not _IDEMPOTENCY_KEY_RE.fullmatch(value):
        raise ApplicationRejection(
            "invalid-arguments",
            "idempotency_key must be 8-128 characters of A-Z a-z 0-9 . _ : -",
            422,
        )
    return value


def _outcome_summary(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > _MAX_OUTCOME_SUMMARY or not _json_text_ok(value):
        raise ApplicationRejection(
            "invalid-arguments",
            f"summary must be a string of at most {_MAX_OUTCOME_SUMMARY} characters",
            422,
        )
    return value


_MAX_REASON_REF = 512


def _outcome_parking(outcome: str, arguments: dict[str, Any]) -> tuple[str | None, str | None]:
    """(disposition, reason_ref) of a report that asks to park its work
    (agentops#2543), or (None, None).  The two go together, and only with a
    failed outcome: parking is a denial of the work, not a way to file a
    success."""
    disposition = arguments.get("disposition")
    reason_ref = arguments.get("reason_ref")
    if disposition is None and reason_ref is None:
        return None, None
    if disposition != "parked":
        raise ApplicationRejection(
            "invalid-arguments", "disposition, when given, must be 'parked'", 422
        )
    if outcome != "failed":
        raise ApplicationRejection(
            "invalid-arguments", "only a failed outcome can be parked", 422
        )
    if (
        not isinstance(reason_ref, str)
        or not reason_ref.strip()
        or reason_ref != reason_ref.strip()
        or len(reason_ref) > _MAX_REASON_REF
        or not _json_text_ok(reason_ref)
    ):
        raise ApplicationRejection(
            "invalid-arguments",
            "a parked outcome needs a reason_ref: a non-empty string without "
            f"surrounding whitespace, at most {_MAX_REASON_REF} characters",
            422,
        )
    return "parked", reason_ref


def _json_text_ok(value: Any) -> bool:
    """No NUL and no lone surrogate in any string, key or value (PostgreSQL
    jsonb refuses both, and they would surface as a raw storage error)."""
    if isinstance(value, str):
        if "\x00" in value:
            return False
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, Mapping):
        return all(_json_text_ok(k) and _json_text_ok(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_json_text_ok(item) for item in value)
    return True


def _outcome_payload(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ApplicationRejection("invalid-arguments", "payload must be an object", 422)
    invalid = ApplicationRejection(
        "invalid-arguments",
        f"payload must be JSON of at most {_MAX_OUTCOME_PAYLOAD_BYTES} bytes with no NaN, "
        "Infinity, NUL characters or unpaired surrogates",
        422,
    )
    if not _json_text_ok(value):
        raise invalid
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise invalid from exc
    if len(encoded.encode()) > _MAX_OUTCOME_PAYLOAD_BYTES:
        raise invalid
    return json.loads(encoded)


def _outcome_checks(value: Any) -> list[dict[str, Any]]:
    """Reported checks: ``[{name, status: passed|failed, ref?}]``, names unique."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > _MAX_OUTCOME_CHECKS:
        raise ApplicationRejection(
            "invalid-arguments", f"checks must be an array of at most {_MAX_OUTCOME_CHECKS}", 422
        )
    checks: list[dict[str, Any]] = []
    for check in value:
        if (
            not isinstance(check, Mapping)
            or set(check) - {"name", "status", "ref"}
            or not isinstance(check.get("name"), str)
            or not 1 <= len(check["name"]) <= 128
            or "\x00" in check["name"]
            or check.get("status") not in ("passed", "failed")
            or not isinstance(check.get("ref", ""), str)
            or len(check.get("ref", "")) > 512
            or "\x00" in check.get("ref", "")
        ):
            raise ApplicationRejection(
                "invalid-arguments",
                "each check is {name: 1-128 characters, status: passed|failed, ref?: string}",
                422,
            )
        checks.append({key: check[key] for key in ("name", "status", "ref") if key in check})
    if len({check["name"] for check in checks}) != len(checks):
        raise ApplicationRejection("invalid-arguments", "check names must be unique", 422)
    return sorted(checks, key=lambda check: check["name"])


def _require_effect_authority(operation: str, context: InvocationContext) -> None:
    """``authority-required`` unless the caller holds the operation's own
    ``work.effect.*`` capability.

    The Vuoro service already refuses a call whose identity lacks the
    catalog's ``required_authority``; this is the application's own check, so
    a caller that reaches ``invoke`` directly cannot skip it.  It fails closed:
    an identity that carries no authorities holds none.  Effect capabilities
    are separate from ``work:claim`` / ``work:write``, so ordinary work
    authority never satisfies it.
    """
    required = _effect.EFFECT_OPERATION_AUTHORITIES.get(operation) or _attempt.OPERATION_AUTHORITIES.get(operation)
    if required is None:
        return
    authorities = getattr(getattr(context, "identity", None), "authorities", None) or ()
    if required not in authorities:
        raise ApplicationRejection(
            "authority-required",
            f"{operation} requires the {required} capability",
            403,
        )


def _effect_arguments(arguments: Mapping[str, Any], allowed: frozenset[str]) -> None:
    """Refuse an argument the operation does not define.

    The proposer, acceptor, digest of a proposal and state are not wire
    arguments: the authenticated identity and the authority supply them, so a
    caller that tries to name one is refused rather than ignored.
    """
    unknown = sorted(set(arguments) - allowed)
    if unknown:
        raise ApplicationRejection(
            "invalid-arguments",
            f"not an argument of this operation: {', '.join(unknown)}; the proposer, "
            "acceptor and digest come from the authenticated identity and the authority",
            422,
        )


def _effect_text(value: Any, field: str, limit: int) -> str:
    """A non-empty string kept exactly as sent (a diff's whitespace matters)."""
    if (
        not isinstance(value, str) or not value or len(value) > limit
        or not _json_text_ok(value)
    ):
        raise ApplicationRejection(
            "invalid-arguments",
            f"{field} must be a non-empty string of at most {limit} characters "
            "without NUL or lone surrogates",
            422,
        )
    return value


_EFFECT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_EFFECT_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_EFFECT_COMMIT_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_EFFECT_PR_URL_RE = re.compile(r"^https?://\S+$")
_EFFECT_PROPOSE_ARGUMENTS = frozenset({
    "run_id", "item_id", "repository", "base_commit", "title", "rationale",
    "unified_diff", "idempotency_key",
})


def _effect_intent_id(arguments: Mapping[str, Any]) -> str:
    intent_id = arguments.get("intent_id")
    if not isinstance(intent_id, str) or not _EFFECT_ID_RE.fullmatch(intent_id):
        raise ApplicationRejection(
            "invalid-arguments", "intent_id must be 1-128 characters of A-Z a-z 0-9 . _ : -", 422
        )
    return intent_id


def _effect_binding(arguments: Mapping[str, Any]) -> tuple[str, int, str]:
    """The (intent_id, revision, digest) a transition names."""
    intent_id = _effect_intent_id(arguments)
    revision = _positive_int(arguments.get("revision"), "revision")
    digest = arguments.get("canonical_intent_digest")
    if not isinstance(digest, str) or not _EFFECT_DIGEST_RE.fullmatch(digest):
        raise ApplicationRejection(
            "invalid-arguments",
            "canonical_intent_digest must be 64 lowercase hexadecimal characters",
            422,
        )
    return intent_id, revision, digest


def _reservation_actor_mismatch(given: object, authenticated: object) -> ApplicationRejection:
    """Name both actors, so the caller need not guess which one is accepted.

    The authenticated actor is the caller's own identity, so returning it to
    that caller discloses nothing it could not read from work.identity.current.
    """
    return ApplicationRejection(
        "actor-mismatch",
        "reservation actor must match the authenticated identity "
        f"(given {given!r}; authenticated {authenticated!r})",
        403,
    )


def _is_postgres_data_error(error: BaseException) -> bool:
    try:
        from psycopg import DataError
    except ImportError:  # standalone SQLite has no psycopg
        return False
    return isinstance(error, DataError)


def _transaction_status(conn: Any) -> Any:
    info = getattr(conn, "info", None)  # None for SQLite or no connection
    return None if info is None else info.transaction_status


def _end_transaction_opened_by_operation(conn: Any, status_before: Any) -> None:
    """Close a transaction the operation itself left open on PostgreSQL.

    Reads open an implicit transaction and nothing ended it, so a pooled
    connection sat "idle in transaction" holding ACCESS SHARE locks until its
    next use.  The schema 14 ALTER queued behind one in production, and every
    later query queued behind the ALTER.  Writes commit inside their handlers,
    so a transaction still open here holds nothing worth keeping.  A
    transaction the caller already had open before the operation is theirs and
    is left alone.
    """
    try:
        from psycopg.pq import TransactionStatus
    except ImportError:  # pragma: no cover - psycopg is present wherever info is
        return
    if status_before != TransactionStatus.IDLE:
        return
    if _transaction_status(conn) in (TransactionStatus.INTRANS, TransactionStatus.INERROR):
        conn.rollback()


#: Upper bound for the readiness probe's ``SELECT 1``, in milliseconds.
_READINESS_STATEMENT_TIMEOUT_MS = 2000


def _connection_is_dead(conn: Any) -> bool:
    """Whether a runtime connection can no longer carry a command."""
    return (
        conn is None
        or bool(getattr(conn, "closed", False))
        or bool(getattr(conn, "broken", False))
    )


def _is_postgres_connection_loss(error: BaseException, conn: Any) -> bool:
    """Return whether ``error`` means the PostgreSQL session itself is gone.

    Either the server said so with a connection-loss SQLSTATE (57P0x or class
    08), or psycopg raised an ``OperationalError`` without one -- a socket
    that died between requests, "consuming input failed" -- and left the
    connection closed or broken.  Anything else is the operation's own
    failure.  The SQLSTATE check needs no psycopg import, so the standalone
    SQLite path never loads it.
    """
    sqlstate = getattr(error, "sqlstate", None)
    if isinstance(sqlstate, str) and sqlstate.startswith(
        _POSTGRES_CONNECTION_LOSS_SQLSTATE_PREFIXES
    ):
        return True
    try:
        from psycopg import OperationalError
    except ImportError:  # standalone SQLite has no psycopg
        return False
    return isinstance(error, OperationalError) and _connection_is_dead(conn)


def _probe_connection(conn: Any) -> None:
    """Run a bounded ``SELECT 1`` in its own rolled-back transaction.

    ``SET LOCAL`` confines the statement timeout to that transaction, and the
    forced rollback leaves the session exactly as it was.  A connection with
    a transaction already open belongs to a running operation; it is alive,
    and probing would join that transaction, so it is left alone.
    """
    try:
        from psycopg.pq import TransactionStatus

        idle = TransactionStatus.IDLE
    except ImportError:  # a test double without psycopg; IDLE is 0 there too
        idle = 0
    if _transaction_status(conn) != idle:
        return
    with conn.transaction(force_rollback=True):
        conn.execute(f"SET LOCAL statement_timeout = {_READINESS_STATEMENT_TIMEOUT_MS}")
        conn.execute("SELECT 1").fetchone()


DECISION_LIKE_EVENT_REJECTION = "decision-like-event-type"


def _refuse_decision_like_event_type(event_type: str) -> None:
    """A generic event or note cannot pose as a work decision (S3)."""
    if _contracts.is_decision_like_event_type(event_type):
        raise ApplicationRejection(
            DECISION_LIKE_EVENT_REJECTION,
            f"{event_type} is reserved: it is a decision-like event type, and a "
            "note cannot pose as a work decision; record one with work.decision.record",
            422,
        )


@dataclass(slots=True)
class WorkApplication:
    """One repository-scoped work authority application."""

    repo_id: str
    store: Any
    backend: Any
    ingest_records: RecordIngestor
    arbitrate_command: CommandArbiter
    list_records: RecordReader
    list_decisions: DecisionReader
    repo_root: Path | None = None
    _connection_recovery_lock: RLock = field(default_factory=RLock, repr=False)
    _postgres_runtime_available: bool = field(default=True, repr=False)

    @classmethod
    def postgres(
        cls,
        store: Any,
        *,
        repo_root: Path | None = None,
    ) -> WorkApplication:
        """Compose the served application from sprintctl's PostgreSQL authority.

        ``store.repo_id`` seeds the instance returned here, but every served
        invocation re-scopes to the calling identity's ``repo_id`` (see
        :meth:`invoke` and :meth:`_scoped_for`); one running application can
        serve every repository tenant a bound identity is authorized for.
        """

        from . import pg  # Lazy: standalone SQLite needs no psycopg.

        return cls(
            repo_id=store.repo_id,
            store=store,
            backend=pg,
            **cls._store_bound_callables(store),
            repo_root=repo_root,
        )

    @staticmethod
    def _store_bound_callables(store: Any) -> dict[str, Any]:
        from . import authority, pg  # Lazy: standalone SQLite needs no psycopg.

        return {
            "ingest_records": lambda records: pg.ingest_records(store, records),
            "arbitrate_command": lambda record, authenticated_actor=None: authority.arbitrate_command(
                store,
                record,
                authenticated_actor=authenticated_actor,
            ),
            "list_records": lambda after, limit: pg.list_ingested_records(
                store, after_offset=after, limit=limit
            ),
            "list_decisions": lambda after, limit: authority.list_authority_decisions(
                store, after_offset=after, limit=limit
            ),
        }

    def _scoped_for(
        self, repo_id: str, reads_repo: Callable[[str], bool] | None = None
    ) -> WorkApplication:
        """Return a copy of this application bound to ``repo_id`` for one call.

        ``reads_repo`` is the calling identity's repository check; the scoped
        store uses it to decide what to show of blockers in other repositories.

        The underlying connection (``store.conn``) is shared, unchanged from
        today's single-tenant behavior; only the repository scope is
        request-local. When ``store`` is a real :class:`~sprintctl.pg.PgStore`
        (the only backend production composition uses), this rebuilds
        ``store``, ``ingest_records``, ``arbitrate_command``, ``list_records``,
        and ``list_decisions`` so every backend call this copy makes resolves
        against ``repo_id``. Test doubles that pass a bare connection or no
        store at all (``WorkApplication`` also backs local-SQLite and
        unit-test call sites that have no concept of a repo-scoped store) are
        left exactly as constructed; only the ``repo_id`` field is updated for
        them.
        """

        from dataclasses import fields, is_dataclass, replace

        store = self.store
        if is_dataclass(store) and any(field.name == "repo_id" for field in fields(store)):
            scoped_store = replace(store, repo_id=repo_id)
            if hasattr(scoped_store, "reads_repo"):
                scoped_store.reads_repo = reads_repo
            return replace(
                self,
                repo_id=repo_id,
                store=scoped_store,
                **self._store_bound_callables(scoped_store),
            )
        return replace(self, repo_id=repo_id)

    @staticmethod
    def _is_pure_read(operation: str) -> bool:
        return (
            operation.startswith("work.read.")
            or operation in {"work.completion.assess-v1", "work.lease.currentness-v1"}
            or operation in _ADMIN_SHUTDOWN_READ_OPERATIONS
        )

    @staticmethod
    def _can_retry_after_admin_shutdown(
        operation: str, context: InvocationContext
    ) -> bool:
        if WorkApplication._is_pure_read(operation):
            return True
        return (
            operation in _ADMIN_SHUTDOWN_IDEMPOTENT_OPERATIONS
            and getattr(context, "idempotency_requirement", None) == "required"
            and bool(getattr(context, "idempotency_key", None))
        )

    def _runtime_connection_factory(self) -> Callable[[], Any] | None:
        factory = getattr(self.store, "connection_factory", None)
        return factory if callable(factory) else None

    def _replace_runtime_connection(self, failed_connection: Any) -> bool:
        """Replace the shared runtime connection, without exposing its DSN.

        A request-scoped ``PgStore`` is a dataclass copy that shares the root
        application's connection.  Updating the root store means the retry and
        later invocations both use the same fresh connection.  If a concurrent
        request already replaced it with a live one, the caller can proceed
        without opening another connection.
        """
        factory = self._runtime_connection_factory()
        if factory is None:
            self._discard_runtime_connection(failed_connection)
            return False
        with self._connection_recovery_lock:
            current = getattr(self.store, "conn", None)
            if current is not failed_connection and not _connection_is_dead(current):
                self._postgres_runtime_available = True
                return True
            try:
                replacement = factory()
            except Exception:
                replacement = None
            if replacement is None:
                self._discard_runtime_connection(current)
                return False
            self.store.conn = replacement
            self._postgres_runtime_available = True
            if current is not None:
                try:
                    current.close()
                except Exception:
                    pass
            return True

    def _discard_runtime_connection(self, failed_connection: Any) -> None:
        """Drop a lost connection so nothing more is sent through it.

        The next invocation, or the next readiness probe, replaces it through
        the store's connection factory before anything is dispatched, so a
        loss never latches the runtime unavailable.  The flag only matters to
        an application without a factory, which has no way to recover.
        """
        with self._connection_recovery_lock:
            if getattr(self.store, "conn", None) is not failed_connection:
                return
            self.store.conn = None
            self._postgres_runtime_available = False
            if failed_connection is None:
                return
            try:
                failed_connection.close()
            except Exception:
                pass

    def served_runtime_ready(self) -> bool:
        """Whether the essential served PostgreSQL runtime answers now.

        Service composition uses this boolean for its readiness probe, so it
        asks the database rather than remembering a past failure: it replaces
        a lost connection, then runs a ``SELECT 1`` bounded by a short
        statement timeout.  A connection that only turns out to be lost during
        the probe is replaced and probed once more.  It never raises.  Local
        SQLite and test-only applications have no connection factory and
        report their passive state, which stays true.
        """
        with self._connection_recovery_lock:
            if self._runtime_connection_factory() is None:
                return self._postgres_runtime_available
            for _attempt in range(2):
                conn = getattr(self.store, "conn", None)
                if _connection_is_dead(conn):
                    if not self._replace_runtime_connection(conn):
                        return False
                    conn = self.store.conn
                try:
                    _probe_connection(conn)
                except Exception as exc:
                    if not _is_postgres_connection_loss(exc, conn):
                        return False
                    self._discard_runtime_connection(conn)
                    continue
                return True
            return False

    def _ensure_postgres_runtime_available(self) -> bool:
        """Replace a lost shared connection before any handler sees it.

        Nothing has been sent on the replacement yet, so this is safe before
        every operation, mutations included: there is no in-doubt write to
        replay.  An application without a connection factory keeps its
        passive state.
        """
        with self._connection_recovery_lock:
            if self._runtime_connection_factory() is None:
                return self._postgres_runtime_available
            conn = getattr(self.store, "conn", None)
            if not _connection_is_dead(conn):
                return True
            return self._replace_runtime_connection(conn)

    def _runtime_unavailable(self) -> ApplicationRejection:
        return ApplicationRejection(
            "postgres-runtime-unavailable",
            "served PostgreSQL runtime is unavailable; nothing was sent, retry after readiness recovers",
            503,
        )

    def _connection_lost(self, operation: str) -> ApplicationRejection:
        """The rejection for an operation whose connection was lost mid-flight."""
        if self._is_pure_read(operation):
            message = "served PostgreSQL connection was lost during this read; retry it"
        else:
            message = (
                "served PostgreSQL connection was lost while this command ran, so its "
                "outcome is unknown: re-read the current state, or resend the same "
                "request with the same idempotency key"
            )
        return ApplicationRejection("postgres-runtime-unavailable", message, 503)

    def invoke(
        self,
        operation: str,
        arguments: Mapping[str, Any],
        context: InvocationContext,
        *,
        _admin_shutdown_retry: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(arguments, Mapping):
            raise ApplicationRejection(
                "invalid-arguments", "operation arguments must be an object", 422
            )
        # The server has already authorized context.repo_id against the
        # caller's identity before invoke() runs (vuoro_service.app._dispatch
        # + Identity.authorizes_repo) -- this only needs a value to scope to.
        # A context with no repo_id at all (every existing protocol-v1-only
        # test double, and any caller built before the envelope field
        # existed) falls back to the application's own construction-time
        # repo_id, preserving today's single-tenant behavior exactly.
        requested_repo_id = getattr(context, "repo_id", None) or self.repo_id
        if not requested_repo_id:
            raise ApplicationRejection(
                "repo-id-required",
                "identity is not bound to a repository",
                403,
            )
        # Pre-admission (S1, owner decision D3): nothing credential-shaped is
        # admitted through any served operation, whatever field carries it.
        try:
            _contracts.reject_credential_shaped_values(dict(arguments), operation)
        except ValueError as exc:
            raise ApplicationRejection("credential-shaped-value", str(exc), 422) from exc
        _require_effect_authority(operation, context)
        try:
            delegated = _delegation_contract.validate_delegated_context(
                getattr(context.identity, "delegation", None)
            ) if getattr(context.identity, "delegation", None) is not None else None
        except _delegation_contract.DelegationRefused as exc:
            raise ApplicationRejection(exc.code, str(exc), exc.http_status) from exc
        if delegated is not None and operation not in _delegation_contract.DELEGATED_OPERATIONS:
            raise ApplicationRejection(
                "delegation-operation-not-allowed",
                "delegated identities cannot invoke this operation",
                403,
            )
        if (operation in _delegation_contract.PUBLIC_OPERATIONS or delegated is not None) and (
            getattr(self.store, "remote_schema_version", None) or 0
        ) < _delegation_contract.SCHEMA_VERSION:
            raise ApplicationRejection(
                "owner-capability-unavailable",
                "run delegations require the PostgreSQL schema 27 owner",
                503,
            )
        if not self._ensure_postgres_runtime_available():
            raise self._runtime_unavailable()
        if operation in {
            "work.run.register-correlated-v1",
            "work.run.invocation-receipt-get-v1",
        } and (getattr(self.store, "remote_schema_version", None) or 0) < 23:
            raise ApplicationRejection(
                "owner-capability-unavailable",
                "run invocation receipts require the compatible PostgreSQL schema 23 owner",
                503,
            )
        target = self._scoped_for(
            requested_repo_id, getattr(context.identity, "authorizes_repo", None)
        )
        handlers = {
            "work.identity.current": target._identity_current,
            "work.read.sprints": target._read_sprints,
            "work.read.item": target._read_item,
            "work.read.item-projection": target._read_item_projection,
            "work.public.list-v1": target._public_list,
            "work.public.item-v1": target._public_item,
            "work.validate.item-status-mutation": target._validate_item_status_mutation,
            "work.read.items": target._read_items,
            "work.read.repositories": target._read_repositories,
            "work.read.write-scope-overlaps": target._read_write_scope_overlaps,
            "work.read.reservations": target._read_reservations,
            "work.read.reservation": target._read_reservation,
            "work.read.context": target._read_context,
            "work.read.context-candidates": target._read_context_candidates,
            "work.read.handoff": target._read_handoff,
            "work.read.next-work": target._read_next_work,
            "work.read.next-work-explain": target._read_next_work_explain,
            "work.read.records": target._read_records,
            "work.read.decisions": target._read_decisions,
            "work.read.events": target._read_events,
            "work.read.sprint": target._read_sprint,
            "work.read.sprint-detail": target._read_sprint_detail,
            "work.maintain.check": target._maintain_check,
            "work.read.maintenance-capability": target._maintenance_get,
            "work.maintenance.prepare": target._maintenance_prepare,
            "work.maintenance.transition": target._maintenance_transition,
            "work.maintenance.recovery-record": target._maintenance_recovery_append,
            "work.maintenance.resource.prepare": target._maintenance_resource_prepare,
            "work.maintenance.resource.get": target._maintenance_resource_get,
            "work.maintenance.resource.changes": target._maintenance_resource_changes,
            "work.sprint.create": target._sprint_create,
            "work.sprint.kind": target._sprint_kind,
            "work.event.add": target._event_add,
            "work.handoff.record": target._handoff_record,
            "work.item.create": target._item_create,
            "work.item.create-v1": target._item_create_keyed,
            "work.item.create-v2": target._item_create_v2,
            "work.item.update-v1": target._item_update,
            "work.item.comment-v1": target._item_comment,
            "work.item.edit": target._item_edit,
            "work.item.priority": target._item_priority,
            "work.item.ref.add": target._item_ref_add,
            "work.item.ref.remove": target._item_ref_remove,
            "work.item.dep.add": target._item_dep_add,
            "work.item.dep.remove": target._item_dep_remove,
            "work.reservation.reserve": target._reservation_reserve,
            "work.reservation.reserve-v1": target._reservation_reserve_v1,
            "work.reservation.touch": target._reservation_touch,
            "work.reservation.reassign": target._reservation_reassign,
            "work.reservation.release": target._reservation_release,
            "work.lifecycle.arbitrate": target._lifecycle_arbitrate,
            "work.evidence.ingest": target._evidence_ingest,
            "work.item.note": target._item_note,
            "work.batch.apply": target._batch_apply,
            "work.decision.record": target._decision_record,
            "work.read.item-decisions": target._read_item_decisions,
            "work.read.release": target._read_release,
            "work.read.unbound": target._read_unbound,
            "work.run.register-v1": target._run_register,
            "work.run.register-correlated-v1": target._run_register_correlated,
            "work.run.invocation-receipt-get-v1": target._run_invocation_receipt_get,
            "work.run.resolve-v1": target._run_resolve,
            "work.run.resolve-v2": target._run_resolve_v2,
            _delegation_contract.OP_DELEGATE: target._run_delegate,
            _delegation_contract.OP_REVOKE: target._run_delegation_revoke,
            _delegation_contract.OP_GET: target._run_delegation_get,
            "work.run.predecessor-context-v1": target._run_predecessor_context,
            "work.run.continuation-delta-v1": target._read_run_continuation_delta,
            "work.evidence.tail-v1": target._evidence_tail,
            "work.evidence.entry-v1": target._evidence_entry,
            "work.lease.parking-context-v1": target._parking_context,
            "work.evidence.evaluate-v1": target._evidence_evaluate,
            "work.evidence.evaluate-v2": target._evidence_evaluate_v2,
            "work.completion.assess-v1": target._completion_assess,
            "work.evidence.append-v1": target._evidence_append,
            "work.session-note.write-v1": target._session_note_write,
            "work.lease.acquire-v1": target._claim_acquire,
            "work.lease.heartbeat-v1": target._claim_heartbeat,
            "work.lease.acquire-v2": target._claim_acquire_v2,
            "work.lease.heartbeat-v2": target._claim_heartbeat_v2,
            "work.lease.report-outcome-v3": target._claim_complete_v3,
            "work.lease.report-outcome-v1": target._claim_complete,
            "work.lease.report-outcome-v2": target._claim_complete_current,
            "work.lease.currentness-v1": target._lease_currentness,
            # Deprecated alias (agentops#2540): the same operation, ledger
            # and digest, so a key used under either name is one report.
            "work.lease.complete-v1": target._claim_complete,
            "work.lease.read-v1": target._claim_read,
            "work.outcome.accept-v1": target._outcome_accept,
            _independent.OPERATION: target._outcome_verify,
            "work.outcome.review-v1": target._outcome_review,
            "work.archive.export-v1": target._work_archive_export,
            "work.archive.restore-v1": target._work_archive_restore,
            "work.archive.restored-source-v1": target._work_archive_restored_source,
            "work.outcome.review-queue-v1": target._outcome_review_queue,
            _effect.OPERATION_PROPOSE: target._effect_propose,
            _effect.OPERATION_BOUND_PROPOSE: target._effect_propose_bound,
            _effect.OPERATION_GET: target._effect_get,
            _effect.OPERATION_EXPORT_PROPOSAL: target._export_effect_proposal,
            _effect.OPERATION_EXPORT_PROPOSAL_V3: target._export_effect_proposal_v3,
            _effect.OPERATION_EXPORT_PROPOSAL_V4: target._export_effect_proposal_v4,
            _effect.OPERATION_BASIS: target._read_effect_basis,
            _effect.OPERATION_BASIS_V2: target._read_effect_basis_v2,
            _effect.OPERATION_ACCEPTANCE_SNAPSHOT: target._read_effect_acceptance_snapshot,
            _effect.OPERATION_PREVIEW: target._effect_preview,
            _effect.OPERATION_LIST_PROPOSED: target._effect_list_proposed,
            _effect.OPERATION_LIST_ACCEPTED: target._effect_list_accepted,
            _effect.OPERATION_ACCEPT: target._effect_accept,
            _effect.OPERATION_REJECT: target._effect_reject,
            _effect.OPERATION_MARK_APPLIED: target._effect_mark_applied,
            _attempt.OPERATION_OPEN: target._effect_attempt_open,
            _attempt.OPERATION_REDEEM: target._effect_attempt_redeem,
            _attempt.OPERATION_SEAL_UNUSED: target._effect_attempt_seal_unused,
            _attempt.OPERATION_REPORT: target._effect_attempt_report,
            _attempt.OPERATION_GET: target._effect_attempt_get,
            _attempt.OPERATION_STATE: target._effect_state,
            **{name: target._agent_inbox for name in _inbox.OPERATIONS},
            **{name: target._operator_request for name in _operator_request_contract.OPERATIONS},
            _approval.OPERATION_RECORD: target._approval_record,
            _approval.OPERATION_GET: target._approval_get,
        }
        try:
            handler = handlers[operation]
            if operation in _inbox.OPERATIONS:
                handler = partial(handler, operation)
            elif operation in _operator_request_contract.OPERATIONS:
                handler = partial(handler, operation)
        except KeyError as exc:
            raise ApplicationRejection(
                "unknown-work-operation", f"unknown work operation: {operation}", 404
            ) from exc
        status_before = _transaction_status(getattr(target.store, "conn", None))
        try:
            result = handler(dict(arguments), context)
            target._note_implicit_activity(operation, arguments, result)
            return result
        except ApplicationRejection:
            raise
        except _delegation_contract.DelegationRefused as exc:
            raise ApplicationRejection(exc.code, str(exc), exc.http_status) from exc
        except StaleCapabilityRevision as exc:
            raise ApplicationRejection(
                "maintenance-revision-conflict", str(exc), 409
            ) from exc
        except MaintenanceCapabilityError as exc:
            raise ApplicationRejection(
                "maintenance-capability-rejected", str(exc), 422
            ) from exc
        except ValueError as exc:
            raise ApplicationRejection("validation-failed", str(exc), 422) from exc
        except Exception as exc:
            if _is_postgres_data_error(exc):
                # A value PostgreSQL cannot store (a NUL character in text, for
                # example) is the caller's input, not a server fault. Only the
                # first line goes back: psycopg appends context and the query.
                first_line = str(exc).strip().partition("\n")[0]
                raise ApplicationRejection(
                    "invalid-value", f"PostgreSQL refused a value: {first_line}", 422
                ) from exc
            failed_connection = getattr(target.store, "conn", None)
            if not _is_postgres_connection_loss(exc, failed_connection):
                raise
            # Nothing more may go through the lost session.  The next request
            # (or readiness probe) reconnects before it dispatches anything.
            self._discard_runtime_connection(failed_connection)
            if _admin_shutdown_retry or not self._can_retry_after_admin_shutdown(
                operation, context
            ):
                raise self._connection_lost(operation) from exc
            if not self._ensure_postgres_runtime_available():
                raise self._connection_lost(operation) from exc
            return self.invoke(
                operation,
                arguments,
                context,
                _admin_shutdown_retry=True,
            )
        finally:
            final_connection = getattr(target.store, "conn", None)
            try:
                _end_transaction_opened_by_operation(final_connection, status_before)
            except Exception as exc:
                # Ending a read's implicit transaction on a session that died
                # afterwards discards nothing worth keeping: drop the session
                # and let the operation's own result or error stand.
                if not _is_postgres_connection_loss(exc, final_connection):
                    raise
                self._discard_runtime_connection(final_connection)

    def _identity_current(
        self, _arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """Return the authenticated work actor without exposing credentials.

        ``authorities`` is what the service compares with an operation's
        ``required_authority`` for this same identity.  It is left out when it
        would not settle that: a delegated run credential is also limited to
        named operations, and an identity may carry no authority set at all.
        """
        identity = context.identity
        result: dict[str, Any] = {"repo_id": self.repo_id, "actor": identity.actor}
        authorities = getattr(identity, "authorities", None)
        if authorities is not None and getattr(identity, "delegation", None) is None:
            result["authorities"] = sorted(authorities)
        return result

    def _read_sprints(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        active_only = bool(arguments.get("active_only", False))
        rows = (
            self.backend.list_active_sprints(self.store)
            if active_only
            else self.backend.list_sprints(self.store)
        )
        if not active_only:
            kinds = {"active_sprint"}
            if arguments.get("include_backlog", False):
                kinds.add("backlog")
            if arguments.get("include_archive", False):
                kinds.add("archive")
            rows = [row for row in rows if row.get("kind", "active_sprint") in kinds]
        return {"repo_id": self.repo_id, "sprints": rows}

    def _read_item(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        current = self.backend.get_work_item_with_edit_revision(self.store, item_id)
        if current is None:
            raise ApplicationRejection(
                "item-not-found", f"Item #{item_id} not found", 404
            )
        item, edit_revision = current
        return {
            "repo_id": self.repo_id,
            "item": {
                **item,
                "edit_revision": edit_revision,
                "status_revision": self.backend.item_status_revision(item),
            },
            "events": [
                event
                for event in self.backend.list_events(self.store, item["sprint_id"])
                if event.get("work_item_id") == item_id
            ],
            "active_reservations": self._with_release_warnings(
                self.backend.list_reservations(self.store, item_id, active_only=True)
            ),
            "refs": self.backend.list_refs(self.store, item_id),
            "deps": {
                "blocked_by": self.backend.list_deps_blocking(self.store, item_id),
                "blocks": self.backend.list_deps_blocked_by(self.store, item_id),
                # Edges to other repositories, when the authority stores them.
                **getattr(self.backend, "remote_deps", lambda *_: {})(self.store, item_id),
            },
        }

    def _read_item_projection(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        projection = _volatile_context.project_work_item(
            self.backend, self.store, repo_id=self.repo_id, item_id=item_id
        )
        if projection is None:
            raise ApplicationRejection(
                "item-not-found", f"Item #{item_id} not found", 404
            )
        return {"repo_id": self.repo_id, "projection": projection}

    # -- work.public.* -----------------------------------------------------
    # The workspace-scoped public-work contract (agentops#2514).  These two
    # reads are the only thing the E1 edge surface may call, and their result
    # schemas are the emission boundary: every object is
    # additionalProperties:false, so a field the handler leaks fails the
    # served result gate.  The handler builds each public record from an
    # explicit field list -- never ``**item`` -- and derives ``blocked`` /
    # ``blocked_by`` from the structured dep rows, never from description
    # text, which the disclosure audit found carries internal hostnames,
    # paths, command lines and an unremediated finding.  Workspace scope
    # comes from the resolver (context.repo_id -> _scoped_for), never from
    # the request body.

    def _public_envelope(self) -> dict[str, Any]:
        return {
            "authority": "sprintctl",
            "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "state": "ok",
        }

    def _public_unresolved_blockers(self, item_id: int) -> list[dict[str, Any]]:
        """Unresolved dependency rows, never description text.

        Same rule as :func:`get_ready_items` (:func:`depcore.is_unresolved`).
        """
        return [
            dep for dep in self.backend.list_blockers(self.store, item_id)
            if _blockers.is_unresolved(dep)
        ]

    @staticmethod
    def _public_list_fields(item: Mapping[str, Any], blocked: bool) -> dict[str, Any]:
        title = str(item["title"])
        if len(title) > _contracts.PUBLIC_WORK_TITLE_MAX_LENGTH:
            title = title[: _contracts.PUBLIC_WORK_TITLE_MAX_LENGTH]
        return {
            "work_id": int(item["id"]),
            "title": title,
            "priority": item.get("priority"),
            "status": item["status"],
            "blocked": blocked,
            "updated_at": item["updated_at"],
        }

    def _public_list(
        self, _arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        """``work.public.list-v1``: every open item in the workspace.

        Open means status is not ``done``; a consumer that wants only ready
        work filters on ``blocked``.  Ordering is native priority first
        (unset last), then creation order, the same order next-work uses.
        """
        items = [
            item
            for item in self.backend.list_work_items(self.store)
            if item["status"] != "done"
        ]
        items.sort(
            key=lambda item: (
                item.get("priority") is None,
                item.get("priority") or 0,
                item["created_at"],
                int(item["id"]),
            )
        )
        return {
            **self._public_envelope(),
            "items": [
                self._public_list_fields(
                    item, bool(self._public_unresolved_blockers(int(item["id"])))
                )
                for item in items
            ],
        }

    def _public_item(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        """``work.public.item-v1``: one item, any status, by work_id."""
        work_id = _positive_int(arguments.get("work_id"), "work_id")
        current = self.backend.get_work_item_with_edit_revision(self.store, work_id)
        if current is None:
            raise ApplicationRejection(
                "item-not-found", f"Item #{work_id} not found", 404
            )
        item, _edit_revision = current
        blocked_by = self._public_unresolved_blockers(work_id)
        return {
            **self._public_envelope(),
            "item": {
                **self._public_list_fields(item, bool(blocked_by)),
                "created_at": item["created_at"],
                "resolution": item.get("resolution"),
                # A blocker in another repository counts for ``blocked`` only.
                "blocked_by": [
                    int(dep["item_id"]) for dep in blocked_by if not _blockers.is_remote(dep)
                ],
            },
        }

    def _validate_item_status_mutation(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        expected_revision = arguments.get("expected_revision")
        if expected_revision is not None and not isinstance(expected_revision, str):
            raise ApplicationRejection(
                "invalid-arguments", "expected_revision must be a string or null", 422
            )
        result = _volatile_context.validate_status_mutation(
            self.backend,
            self.store,
            repo_id=self.repo_id,
            item_id=item_id,
            expected_revision=expected_revision,
        )
        if result is None:
            raise ApplicationRejection(
                "item-not-found", f"Item #{item_id} not found", 404
            )
        return {"repo_id": self.repo_id, **result}

    def _read_items(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        sprint_id = _optional_positive_int(arguments.get("sprint_id"), "sprint_id")
        track_name = _optional_text(arguments.get("track_name"), "track_name")
        status = _optional_text(arguments.get("status"), "status")
        if status is not None and status not in {"pending", "active", "done", "blocked"}:
            raise ApplicationRejection("invalid-arguments", "status must be pending, active, done, or blocked", 422)
        return {"repo_id": self.repo_id, "items": self.backend.list_work_items(
            self.store, sprint_id=sprint_id, track_name=track_name, status=status
        )}

    def _read_repositories(self, _arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        """Stored repositories this identity may read; says nothing about others."""
        authorizes_repo = getattr(context.identity, "authorizes_repo", None)
        if not callable(authorizes_repo):
            raise ApplicationRejection(
                "repository-authorization-required",
                "repository inventory requires an identity with per-repository authorization",
                403,
            )
        list_repos = getattr(self.backend, "list_repos", None)
        # A SQLite store holds one repository and does not record its name.
        stored = [self.repo_id] if list_repos is None else list_repos(self.store.conn)
        return {
            "repo_id": self.repo_id,
            "repositories": [{"repo_id": name} for name in stored if authorizes_repo(name)],
        }

    def _read_write_scope_overlaps(self, _arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        return self.backend.write_scope_overlaps(self.store, home=self.repo_id)

    def _read_context(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        """Return ContextContract v1 from one repeatable-read server snapshot.

        This intentionally returns the contract itself, with no transport
        envelope fields: ``usage --context --json`` has a frozen top-level
        shape.  PostgreSQL is the production served backend; the transaction
        makes the several domain reads that feed the aggregate observe one
        point in time instead of exposing a client-composed partial result.
        """
        now = datetime.now(timezone.utc)
        authorities = getattr(context.identity, "authorities", None)
        snapshot = getattr(self.backend, "repeatable_read_snapshot", None)
        if callable(snapshot):
            # Never alter the service's shared connection: a prior invocation
            # may have started its implicit non-autocommit transaction.
            with snapshot(self.store) as snapshot_store:
                snapshot_app = replace(self, store=snapshot_store)
                return context_contract.build_context_contract(
                    snapshot_store,
                    snapshot_app._resolve_sprint(arguments.get("sprint_id")),
                    now,
                    backend=self.backend, authorities=authorities,
                )
        return context_contract.build_context_contract(
            self.store, self._resolve_sprint(arguments.get("sprint_id")), now,
            backend=self.backend, authorities=authorities,
        )

    def _read_context_candidates(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        """Build the bounded, read-only Tier-1 dispatch packet at the authority."""
        sprint = self._resolve_sprint(arguments.get("sprint_id"))
        explicit_item_id = _optional_positive_int(arguments.get("item_id"), "item_id")
        raw_paths = arguments.get("target_paths", [])
        if not isinstance(raw_paths, list) or any(
            not isinstance(path, str) or not path for path in raw_paths
        ):
            raise ApplicationRejection(
                "invalid-arguments", "target_paths must be an array of non-empty strings", 422
            )
        query = _optional_text(arguments.get("query"), "query")
        limit = _positive_int(
            arguments.get("limit", context_candidates.DEFAULT_CANDIDATE_LIMIT), "limit"
        )
        ready_items = self.backend.get_ready_items(self.store, sprint["id"])
        refs_by_item = self.backend.list_refs_for_items(
            self.store, [item["id"] for item in ready_items]
        )
        explicit_item = (
            self.backend.get_work_item(self.store, explicit_item_id)
            if explicit_item_id is not None
            else None
        )
        payload = context_candidates.build_context_candidates(
            ready_items=ready_items,
            refs_by_item=refs_by_item,
            explicit_item_id=explicit_item_id,
            explicit_item=explicit_item,
            target_paths=raw_paths,
            query=query,
            limit=limit,
            watermark=None,
        )
        payload["sprint"] = {"id": sprint["id"], "name": sprint["name"]}
        payload["projection"] = {
            "enabled": False,
            "source": "backend",
            "fallback_reason": "served-authority",
            "watermark_offset": None,
            "watermark_age_seconds": None,
            "schema_version": None,
        }
        return payload

    def _maintain_check(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        """Return the owning maintenance diagnostic from one server snapshot."""
        now = datetime.now(timezone.utc)

        def build(store: Any) -> dict[str, Any]:
            snapshot_app = replace(self, store=store)
            requested = arguments.get("sprint_id")
            # A repo with no active sprint has nothing to diagnose, which is a
            # healthy answer rather than a failure: preflight callers ask
            # without a sprint_id and must not see a rejection for it.  An
            # explicit sprint_id that does not exist is still rejected.
            if requested is None and self.backend.get_active_sprint(store) is None:
                return self._maintain_check_without_sprint()
            report = maintain.check(
                store,
                snapshot_app._resolve_sprint(requested)["id"],
                now,
                _m=self.backend,
            )
            pending_threshold = report["pending_threshold"]
            return {
                "repo_id": self.repo_id,
                "sprint": report["sprint"],
                "risk": report["risk"],
                "stale_items": report["stale_items"],
                "track_health": report["track_health"],
                "findings": report["findings"],
                "threshold_hours": report["threshold"].total_seconds() / 3600,
                "pending_threshold_hours": (
                    pending_threshold.total_seconds() / 3600
                    if pending_threshold is not None
                    else None
                ),
            }

        snapshot = getattr(self.backend, "repeatable_read_snapshot", None)
        if callable(snapshot):
            with snapshot(self.store) as snapshot_store:
                return build(snapshot_store)
        return build(self.store)

    def _maintain_check_without_sprint(self) -> dict[str, Any]:
        """Return the clean diagnostic for a repo that has no active sprint."""
        pending_threshold = maintain._pending_stale_threshold()
        return {
            "repo_id": self.repo_id,
            "sprint": None,
            "risk": {
                "date_bound": False,
                "days_remaining": None,
                "active_items": 0,
                "at_risk": False,
                "overdue": False,
            },
            "stale_items": [],
            "track_health": {},
            "findings": [],
            "threshold_hours": maintain._stale_threshold().total_seconds() / 3600,
            "pending_threshold_hours": (
                pending_threshold.total_seconds() / 3600
                if pending_threshold is not None
                else None
            ),
        }

    def _maintenance_store(self) -> Any:
        """Bind the owner lifecycle to this invocation's repository scope."""
        if hasattr(self.store, "repo_id") and hasattr(self.store, "conn"):
            return PostgresMaintenanceCapabilityStore(self.store)
        return SQLiteMaintenanceCapabilityStore(self.store)

    def _maintenance_resource_store(self) -> MaintenanceResourceStore:
        return MaintenanceResourceStore(self._maintenance_store())

    def maintenance_resource_schema_available(self) -> bool:
        """Gate catalog publication on the installed owner-storage release."""
        if hasattr(self.store, "repo_id"):
            return int(getattr(self.store, "remote_schema_version", 0) or 0) >= 7
        if self.store is None or not hasattr(self.store, "execute"):
            return False
        row = self.store.execute("SELECT version FROM schema_version").fetchone()
        return bool(row and int(row[0]) >= 17 and MaintenanceResourceStore.schema_exists(self._maintenance_store()))

    @staticmethod
    def _maintenance_request_identity(
        context: InvocationContext, request_id: Any
    ) -> str:
        if not isinstance(request_id, str) or not request_id:
            raise ApplicationRejection(
                "invalid-arguments", "request_id must be a non-empty string", 422
            )
        if context.idempotency_key != request_id:
            raise ApplicationRejection(
                "idempotency-mismatch",
                "idempotency_key must exactly equal the maintenance request_id",
                409,
            )
        return request_id

    @staticmethod
    def _maintenance_now() -> str:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def _maintenance_get(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        capability_id = _optional_text(arguments.get("capability_id"), "capability_id")
        if capability_id is None:
            raise ApplicationRejection(
                "invalid-arguments", "capability_id is required", 422
            )
        row = self._maintenance_store().get(capability_id)
        if row is None:
            raise ApplicationRejection(
                "maintenance-capability-not-found",
                "unknown maintenance capability",
                404,
            )
        public_fields = (
            "capability_id", "envelope_id", "envelope_digest", "plan_ref",
            "operator_identity", "not_before", "expires_at", "state",
            "revision", "next_sequence", "created_at", "updated_at",
        )
        capability = {
            field: (
                value.isoformat().replace("+00:00", "Z")
                if isinstance((value := row.get(field)), datetime)
                else value
            )
            for field in public_fields
        }
        return {"repo_id": self.repo_id, "capability": capability}

    def _maintenance_effect_result(self, result: dict[str, Any]) -> dict[str, Any]:
        """Project a lifecycle effect onto its published, closed result schema.

        The receipt's database decision instant stays owner-side evidence:
        the published result contracts do not declare it.
        """
        return {
            "repo_id": self.repo_id,
            **{key: value for key, value in result.items() if key != "decided_at"},
        }

    def _maintenance_prepare(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        request_id = self._maintenance_request_identity(context, context.request_id)
        envelope = arguments.get("envelope")
        if not isinstance(envelope, Mapping):
            raise ApplicationRejection(
                "invalid-arguments", "envelope must be an object", 422
            )
        operator = envelope.get("operator")
        if not isinstance(operator, Mapping) or operator.get("identity") != context.identity.actor:
            raise ApplicationRejection(
                "maintenance-actor-mismatch",
                "authenticated actor must equal the frozen envelope operator",
                403,
            )
        result = self._maintenance_store().prepare(
            capability_id=arguments.get("capability_id"),
            request_id=request_id,
            envelope=envelope,
            actor=context.identity.actor,
            at=self._maintenance_now(),
        )
        return self._maintenance_effect_result(result)

    def _maintenance_transition(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        request_id = self._maintenance_request_identity(context, context.request_id)
        result = self._maintenance_store().transition(
            capability_id=arguments.get("capability_id"),
            request_id=request_id,
            action=arguments.get("action"),
            expected_revision=arguments.get("expected_revision"),
            actor=context.identity.actor,
            at=self._maintenance_now(),
            step_id=arguments.get("step_id"),
            command_id=arguments.get("command_id"),
            command_ref=arguments.get("command_ref"),
            effect_ref=arguments.get("effect_ref"),
            reconciliation=arguments.get("reconciliation"),
        )
        return self._maintenance_effect_result(result)

    def _maintenance_resource_prepare(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        request_id = self._maintenance_request_identity(context, context.request_id)
        envelope = arguments.get("envelope")
        if not isinstance(envelope, Mapping):
            raise ApplicationRejection("invalid-arguments", "envelope must be an object", 422)
        operator = envelope.get("operator")
        if not isinstance(operator, Mapping) or operator.get("identity") != context.identity.actor:
            raise ApplicationRejection("maintenance-actor-mismatch", "authenticated actor must equal the frozen envelope operator", 403)
        result = self._maintenance_store().prepare(
            capability_id=arguments.get("capability_id"), request_id=request_id,
            envelope=envelope, actor=context.identity.actor,
            at=self._maintenance_now(), resource=True,
        )
        return self._maintenance_effect_result(result)

    def maintenance_resource_reference(self, result: dict[str, Any]) -> dict[str, Any]:
        """Owner decoder registered at Vuoro's service composition boundary."""
        return self._maintenance_resource_store().reference_envelope(result["capability_id"])

    def maintenance_resource_visible(self, resource_ref: Any, *, authorized: bool) -> bool:
        """Owner half of Vuoro's frozen non-disclosing visibility guard."""
        return self._maintenance_resource_store().visible(resource_ref, authorized=authorized)

    def _maintenance_resource_get(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        try:
            return self._maintenance_resource_store().snapshot(arguments.get("resource_ref"))
        except ResourceNotFound as error:
            raise ApplicationRejection("resource_not_found", "resource not found", 404) from error

    def _maintenance_resource_changes(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        try:
            return self._maintenance_resource_store().changes(
                arguments.get("resource_ref"), arguments.get("cursor"), arguments.get("wait_seconds", 0)
            )
        except ResourceNotFound as error:
            raise ApplicationRejection("resource_not_found", "resource not found", 404) from error
        except CursorExpired as error:
            raise ApplicationRejection("cursor_expired", "fetch a fresh snapshot", 409) from error
        except ValueError as error:
            raise ApplicationRejection("invalid_wait", str(error), 400) from error

    def _maintenance_recovery_append(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        record_id = self._maintenance_request_identity(context, context.request_id)
        result = self._maintenance_store().append_recovery_record(
            capability_id=arguments.get("capability_id"),
            record_id=record_id,
            kind=arguments.get("kind"),
            payload_ref=arguments.get("payload_ref"),
            actor=context.identity.actor,
            at=self._maintenance_now(),
        )
        return {"repo_id": self.repo_id, **result}

    def _read_handoff(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        events_limit = _positive_int(arguments.get("events_limit"), "events_limit")
        if events_limit > 500:
            raise ApplicationRejection("invalid-arguments", "events_limit must be at most 500", 422)
        git_context = arguments.get("git_context")
        if git_context is not None and not isinstance(git_context, dict):
            raise ApplicationRejection("invalid-arguments", "git_context must be an object or null", 422)
        def build(store):
            snapshot_app = replace(self, store=store)
            sprint = snapshot_app._resolve_sprint(arguments.get("sprint_id"))
            return handoff.build_handoff_bundle(
                store, sprint, events_limit, backend=self.backend,
                version=__import__("sprintctl").__version__, git_context=git_context,
                authorities=getattr(context.identity, "authorities", None),
            )

        snapshot = getattr(self.backend, "repeatable_read_snapshot", None)
        if callable(snapshot):
            rejections: list[tuple[str, str, int, Any]] = []
            with snapshot(self.store) as snapshot_store, _capture_application_rejection(rejections):
                return build(snapshot_store)
            if rejections:
                raise ApplicationRejection(*rejections[0])
        return build(self.store)

    def _handoff_record(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        sprint_id = _positive_int(arguments.get("sprint_id"), "sprint_id")
        if self.backend.get_sprint(self.store, sprint_id) is None:
            raise ApplicationRejection("sprint-not-found", f"Sprint #{sprint_id} not found", 404)
        bundle = arguments.get("bundle")
        if not isinstance(bundle, dict) or bundle.get("bundle_type") != "handoff" or bundle.get("bundle_version") != "1":
            raise ApplicationRejection("invalid-arguments", "bundle must be a HandoffBundle v1", 422)
        if bundle.get("sprint", {}).get("id") != sprint_id:
            raise ApplicationRejection("invalid-arguments", "bundle sprint must match sprint_id", 422)
        event_id = handoff.record_handoff_generated(self.store, sprint_id, bundle, backend=self.backend, actor=context.identity.actor)
        return {"event_id": event_id, "sprint_id": sprint_id, "actor": context.identity.actor}

    def _item_ref_add(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        ref_type = _optional_text(arguments.get("ref_type"), "ref_type")
        url = _optional_text(arguments.get("url"), "url")
        label = arguments.get("label", "")
        if not ref_type or not url or not isinstance(label, str):
            raise ApplicationRejection("invalid-arguments", "item_id, ref_type, url, and string label are required", 422)
        try:
            ref_id = self.backend.add_ref(self.store, item_id, ref_type, url, label)
        except ValueError as exc:
            raise ApplicationRejection("ref-rejected", str(exc), 422) from exc
        return {"repo_id": self.repo_id, "item_id": item_id, "ref_id": ref_id}

    def _item_ref_remove(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        ref_id = _positive_int(arguments.get("ref_id"), "ref_id")
        try:
            self.backend.remove_ref(self.store, ref_id, item_id)
        except ValueError as exc:
            raise ApplicationRejection("ref-rejected", str(exc), 422) from exc
        return {"repo_id": self.repo_id, "item_id": item_id, "ref_id": ref_id}

    def _item_dep_add(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        blocked_item_id = _positive_int(arguments.get("blocked_item_id"), "blocked_item_id")
        try:
            dep_id = self.backend.add_dep(self.store, item_id, blocked_item_id)
        except ValueError as exc:
            raise ApplicationRejection("dependency-rejected", str(exc), 422) from exc
        return {"repo_id": self.repo_id, "item_id": item_id, "dep_id": dep_id}

    def _item_dep_remove(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        dep_id = _positive_int(arguments.get("dep_id"), "dep_id")
        try:
            self.backend.remove_dep(self.store, dep_id, item_id, actor=context.identity.actor)
        except ValueError as exc:
            raise ApplicationRejection("dependency-rejected", str(exc), 422) from exc
        return {"repo_id": self.repo_id, "item_id": item_id, "dep_id": dep_id}

    def _read_events(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        sprint_id = _positive_int(arguments.get("sprint_id"), "sprint_id")
        sprint = self.backend.get_sprint(self.store, sprint_id)
        if sprint is None:
            raise ApplicationRejection(
                "sprint-not-found", f"Sprint #{sprint_id} not found", 404
            )
        work_item_id = _optional_positive_int(
            arguments.get("work_item_id"), "work_item_id"
        )
        events = self.backend.list_events(self.store, sprint_id)
        if work_item_id is not None:
            events = [
                event for event in events if event.get("work_item_id") == work_item_id
            ]
        after, limit = _pagination(arguments)
        if after:
            events = events[after:]
        if limit is not None:
            events = events[:limit]
        return {"repo_id": self.repo_id, "events": events}

    def _read_sprint(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        from .sprintcore import sprint_kind_revision
        sprint = self._resolve_sprint(arguments.get("sprint_id"))
        return {"repo_id": self.repo_id, "sprint": {**sprint, "kind_revision": sprint_kind_revision(sprint)}}

    def _read_sprint_detail(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        """Build the complete detail view within one server-side snapshot."""
        now = datetime.now(timezone.utc)
        snapshot = getattr(self.backend, "repeatable_read_snapshot", None)
        if callable(snapshot):
            # A request may follow an unrelated read on the shared service
            # connection.  Use a sibling read-only repeatable snapshot, just
            # like ``work.read.context``, rather than reconfiguring it.
            with snapshot(self.store) as snapshot_store:
                snapshot_app = replace(self, store=snapshot_store)
                sprint = snapshot_app._resolve_sprint(arguments.get("sprint_id"))
                return {
                    "repo_id": self.repo_id,
                    "sprint": sprint_detail.build_sprint_show_detail(
                        snapshot_store, sprint, backend=self.backend, now=now
                    ),
                }
        sprint = self._resolve_sprint(arguments.get("sprint_id"))
        return {
            "repo_id": self.repo_id,
            "sprint": sprint_detail.build_sprint_show_detail(
                self.store, sprint, backend=self.backend, now=now
            ),
        }

    def _sprint_kind(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        from .sprintcore import validate_kind_revision, validate_sprint_kind_id

        if "work:sprint" not in (getattr(context.identity, "authorities", None) or ()):
            raise ApplicationRejection("authority-required", "sprint kind requires work:sprint", 403)
        if set(arguments) != {"sprint_id", "kind", "expected_revision"}:
            raise ApplicationRejection("invalid-arguments", "sprint_id, kind and expected_revision are required", 422)
        sprint_id = _positive_int(arguments.get("sprint_id"), "sprint_id")
        kind = arguments.get("kind")
        if not isinstance(kind, str) or kind not in {"active_sprint", "backlog", "archive"}:
            raise ApplicationRejection("invalid-arguments", "kind must be active_sprint, backlog, or archive", 422)
        try:
            validate_sprint_kind_id(sprint_id)
            expected = validate_kind_revision(arguments.get("expected_revision"))
        except ValueError as exc:
            raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        try:
            sprint = self.backend.set_sprint_kind(self.store, sprint_id, kind, expected_revision=expected)
        except self.backend.StatusConflict as exc:
            raise ApplicationRejection("sprint-kind-conflict", str(exc), 409) from exc
        except ValueError as exc:
            raise ApplicationRejection("sprint-kind-rejected", str(exc), 422) from exc
        return {"repo_id": self.repo_id, "sprint": sprint}

    def _sprint_create(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        """Create a sprint inside the authenticated repository scope."""
        name = _optional_text(arguments.get("name"), "name")
        goal = arguments.get("goal", "")
        start_date = arguments.get("start_date")
        end_date = arguments.get("end_date")
        status = arguments.get("status", "planned")
        kind = arguments.get("kind", "active_sprint")
        if not name or not isinstance(goal, str):
            raise ApplicationRejection("invalid-arguments", "name and string goal are required", 422)
        if start_date is not None and not isinstance(start_date, str):
            raise ApplicationRejection("invalid-arguments", "start_date must be a string or null", 422)
        if end_date is not None and not isinstance(end_date, str):
            raise ApplicationRejection("invalid-arguments", "end_date must be a string or null", 422)
        if status not in {"planned", "active", "closed"}:
            raise ApplicationRejection("invalid-arguments", "status must be planned, active, or closed", 422)
        if kind not in {"active_sprint", "backlog", "archive"}:
            raise ApplicationRejection("invalid-arguments", "kind must be active_sprint, backlog, or archive", 422)
        try:
            sprint_id = self.backend.create_sprint(
                self.store, name, goal, start_date, end_date, status, kind=kind
            )
        except ValueError as exc:
            raise ApplicationRejection("sprint-create-rejected", str(exc), 422) from exc
        sprint = self.backend.get_sprint(self.store, sprint_id)
        if sprint is None:  # pragma: no cover - backend postcondition
            raise ApplicationRejection("sprint-create-failed", "created sprint could not be read back", 500)
        return {"repo_id": self.repo_id, "sprint": sprint}

    def _event_add(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        """Synchronously create a generic event as the authenticated actor."""
        sprint_id = _positive_int(arguments.get("sprint_id"), "sprint_id")
        event_type = _optional_text(arguments.get("event_type"), "event_type")
        if not event_type:
            raise ApplicationRejection("invalid-arguments", "event_type is required", 422)
        _refuse_decision_like_event_type(event_type)
        _refuse_task_event_type(event_type)
        if self.backend.get_sprint(self.store, sprint_id) is None:
            raise ApplicationRejection("sprint-not-found", f"Sprint #{sprint_id} not found", 404)
        work_item_id = _optional_positive_int(arguments.get("work_item_id"), "work_item_id")
        if work_item_id is not None and self.backend.get_work_item(self.store, work_item_id) is None:
            raise ApplicationRejection("item-not-found", f"Work item #{work_item_id} not found", 404)
        source_type = arguments.get("source_type", "actor")
        if source_type not in {"actor", "daemon", "system"}:
            raise ApplicationRejection("invalid-arguments", "source_type must be actor, daemon, or system", 422)
        payload = arguments.get("payload")
        if payload is not None and not isinstance(payload, dict):
            raise ApplicationRejection("invalid-arguments", "payload must be an object or null", 422)
        try:
            event_id = self.backend.create_event(
                self.store, sprint_id, actor=context.identity.actor, event_type=event_type,
                source_type=source_type, work_item_id=work_item_id, payload=payload,
            )
        except ValueError as exc:
            raise ApplicationRejection("event-rejected", str(exc)) from exc
        return {"event_id": event_id, "sprint_id": sprint_id, "item_id": work_item_id,
                "type": event_type, "actor": context.identity.actor, "source": source_type}

    def _item_create_keyed(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        if (getattr(self.store, "remote_schema_version", None) or 0) < 17:
            raise ApplicationRejection(
                "owner-capability-unavailable",
                "keyed task creation requires the PostgreSQL schema 17 owner",
                503,
            )
        require_review = arguments.get("require_review", False)
        if type(require_review) is not bool:
            raise ApplicationRejection("invalid-arguments", "require_review must be a boolean", 422)
        if require_review and self.store.remote_schema_version < 29:
            raise ApplicationRejection(
                "owner-capability-unavailable", "Reviewer-gated tasks require schema 29", 503,
            )
        key = _idempotency_key(arguments.get("idempotency_key"))
        if context.idempotency_key is not None and context.idempotency_key != key:
            raise ApplicationRejection(
                "invalid-arguments",
                "invocation and task idempotency keys must match",
                422,
            )
        request = {name: value for name, value in arguments.items() if value is not None}
        if not require_review:
            request.pop("require_review", None)
        return self._idempotent_write(
            context, "work.item.create-v1", request,
            lambda _cur, _digest: self._item_create(
                arguments, context, transactional=True,
                review_actor=context.identity.actor if require_review else None,
            ),
        )

    def _require_task_owner(self, schema: int, what: str) -> None:
        if (getattr(self.store, "remote_schema_version", None) or 0) < schema:
            raise ApplicationRejection(
                "owner-capability-unavailable",
                f"{what} requires the PostgreSQL schema {schema} owner",
                503,
            )

    def _task_write(
        self, context: InvocationContext, tool: str, arguments: dict[str, Any],
        effect: Callable[[Any], dict[str, Any]],
    ) -> dict[str, Any]:
        """One keyed task write: effect and ledger commit together; ``agent``
        is not part of the request, so a retry without it replays."""
        key = _idempotency_key(arguments.get("idempotency_key"))
        if context.idempotency_key is not None and context.idempotency_key != key:
            raise ApplicationRejection(
                "invalid-arguments",
                "invocation and task idempotency keys must match",
                422,
            )
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        def refusing(cur: Any, _digest: str) -> dict[str, Any]:
            try:
                return effect(cur)
            except (_pg.TaskRefused, _pg.LeaseRefused) as exc:
                raise ApplicationRejection(
                    exc.code, str(exc), getattr(exc, "http_status", 409), details=exc.details,
                ) from exc

        return self._idempotent_write(
            context, tool, arguments, refusing, digest_exclude=frozenset({"agent"}),
        )

    def _item_create_v2(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """``create-v1`` with an optional sprint and a declared agent."""
        self._require_task_owner(17, "keyed task creation")
        require_review = arguments.get("require_review", False)
        if type(require_review) is not bool:
            raise ApplicationRejection("invalid-arguments", "require_review must be a boolean", 422)
        if require_review:
            self._require_task_owner(29, "a reviewer-gated task")
        agent = _declared_agent(arguments.get("agent"))
        sprint_id = _optional_positive_int(arguments.get("sprint_id"), "sprint_id")
        request = {name: value for name, value in arguments.items() if value is not None}
        if not require_review:
            request.pop("require_review", None)
        actor = context.identity.actor

        def effect(cur: Any) -> dict[str, Any]:
            if sprint_id is None:
                sprint, opened = self.backend.resolve_task_sprint(self.store, cur)
            else:
                sprint, opened = self.backend.get_sprint(self.store, sprint_id), False
                if sprint is None:
                    raise ApplicationRejection(
                        "sprint-not-found", f"Sprint #{sprint_id} not found", 404
                    )
            result = self._item_create(
                {**arguments, "sprint_id": int(sprint["id"])}, context, transactional=True,
                review_actor=actor if require_review else None,
            )
            item = result["item"]
            self.backend.record_task_event(
                self.store, item, _contracts.ITEM_CREATED_EVENT_TYPE, actor,
                {"agent": agent, "sprint_id": int(sprint["id"]), "sprint_opened": opened,
                 "title": item["title"], "priority": item["priority"],
                 "assignee": item["assignee"]},
            )
            result["sprint"] = {"id": int(sprint["id"]), "name": sprint["name"], "opened": opened}
            return result

        return self._task_write(context, "work.item.create-v2", request, effect)

    def _item_update(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """Change a task's title, description, priority, assignee or status.

        A field that already has the value sent is left alone.  Null clears
        ``priority`` and ``assignee``, so presence, not value, selects a field.
        """
        self._require_task_owner(29, "task updates")
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        agent = _declared_agent(arguments.get("agent"))
        fields = {
            name: arguments[name]
            for name in ("title", "description", "priority", "assignee", "status")
            if name in arguments
        }
        if not fields:
            raise ApplicationRejection(
                "invalid-arguments",
                "send at least one of title, description, priority, assignee, status",
                422,
            )
        try:
            if "title" in fields:
                title = fields["title"]
                if not isinstance(title, str) or not title.strip() or "\x00" in title:
                    raise ValueError("title must be a non-empty string")
            if "description" in fields:
                db.validate_work_item_description(fields["description"])
            if "priority" in fields:
                db.validate_priority(fields["priority"])
        except ValueError as exc:
            raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        assignee = fields.get("assignee")
        if assignee is not None and (not isinstance(assignee, str) or not assignee.strip()):
            raise ApplicationRejection(
                "invalid-arguments", "assignee must be a non-empty string or null", 422
            )
        status = fields.get("status")
        if "status" in fields and status not in _TASK_STATUSES:
            raise ApplicationRejection(
                "invalid-arguments", f"status must be one of: {', '.join(_TASK_STATUSES)}", 422
            )
        reason = arguments.get("reason")
        if reason is not None and status != "pending":
            raise ApplicationRejection(
                "invalid-arguments", "reason is only accepted with status pending", 422
            )
        principal_id, _workspace_id = _identity_binding(context)
        actor = context.identity.actor

        def effect(cur: Any) -> dict[str, Any]:
            item = self.backend.lock_task(self.store, cur, item_id)
            changes: dict[str, Any] = {}
            plain = {
                name: fields[name] for name in ("title", "priority", "assignee")
                if name in fields and fields[name] != item[name]
            }
            for name, value in plain.items():
                changes[name] = {"from": item[name], "to": value}
            description_changes = (
                "description" in fields and fields["description"] != item["description"]
            )
            for name, changing in (
                ("title", "title" in plain), ("description", description_changes),
            ):
                if changing:
                    self.backend.refuse_task_text_change(
                        self.store, cur, item, name, principal_id=principal_id,
                    )
            if description_changes:
                edited = self.backend.set_task_description(
                    self.store, cur, item_id, fields["description"], actor=actor,
                )
                # Both texts are on that item-edited event.
                changes["description"] = {"event_id": edited["event_id"]}
            current = _task_status(item)
            if status is not None and status != current:
                if item["status"] == "done":
                    raise ApplicationRejection(
                        "item-terminal",
                        f"item #{item_id} is closed ({item['resolution'] or 'done'}) and a closed "
                        "task cannot be reopened; create a new task that refers to it",
                        409,
                    )
                steps = self.backend.set_task_status(
                    self.store, cur, item, status,
                    principal_id=principal_id, actor=actor, reason=reason,
                )
                changes["status"] = {"from": current, "to": status, "steps": steps}
            if plain or changes:
                self.backend.set_task_fields(self.store, cur, item_id, plain)
            updated = self.backend.get_work_item(self.store, item_id)
            event_id = self.backend.record_task_event(
                self.store, updated, _contracts.ITEM_UPDATED_EVENT_TYPE, actor,
                {"agent": agent, "changes": changes,
                 **({"reason": reason} if reason is not None else {})},
            )
            return {
                "repo_id": self.repo_id, "item_id": item_id, "item": updated,
                "changed": sorted(changes), "event_id": event_id,
                "actor": actor, "agent": agent,
            }

        return self._task_write(context, "work.item.update-v1", arguments, effect)

    def _item_comment(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """Add a comment to a task, read back with ``work.read.item``."""
        self._require_task_owner(17, "task comments")
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        agent = _declared_agent(arguments.get("agent"))
        text = _required_text(arguments.get("text"), "text")
        if len(text) > _MAX_COMMENT or "\x00" in text:
            raise ApplicationRejection(
                "invalid-arguments",
                f"text must be at most {_MAX_COMMENT} characters without NUL", 422,
            )
        actor = context.identity.actor

        def effect(cur: Any) -> dict[str, Any]:
            item = self._require_item(item_id)
            event_id = self.backend.record_task_event(
                self.store, item, _contracts.ITEM_COMMENTED_EVENT_TYPE, actor,
                {"agent": agent, "text": text},
            )
            return {
                "repo_id": self.repo_id, "item_id": item_id, "event_id": event_id,
                "actor": actor, "agent": agent,
            }

        return self._task_write(context, "work.item.comment-v1", arguments, effect)

    def _item_create(
        self, arguments: dict[str, Any], _context: InvocationContext, *,
        transactional: bool = False, review_actor: str | None = None,
    ) -> dict[str, Any]:
        """Create an item and resolve its track in the server-side repository scope."""
        sprint_id = _positive_int(arguments.get("sprint_id"), "sprint_id")
        track_name = _optional_text(arguments.get("track_name"), "track_name")
        title = _optional_text(arguments.get("title"), "title")
        if not track_name or not title:
            raise ApplicationRejection("invalid-arguments", "track_name and title are required", 422)
        if self.backend.get_sprint(self.store, sprint_id) is None:
            raise ApplicationRejection("sprint-not-found", f"Sprint #{sprint_id} not found", 404)
        description = arguments.get("description")
        if description is not None:
            try:
                db.validate_work_item_description(description)
            except ValueError as exc:
                raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        assignee = arguments.get("assignee")
        if assignee is not None and not isinstance(assignee, str):
            raise ApplicationRejection("invalid-arguments", "assignee must be a string or null", 422)
        priority = arguments.get("priority")
        release_digest = None
        try:
            db.validate_priority(priority)
            if transactional:
                item_id, release_digest = self.backend.create_work_item_in_transaction(
                    self.store, sprint_id, track_name, title,
                    description=description or "", assignee=assignee, priority=priority,
                    review_actor=review_actor,
                )
            else:
                track_id = self.backend.get_or_create_track(self.store, sprint_id, track_name)
                item_id = self.backend.create_work_item(self.store, sprint_id, track_id, title,
                    description=description or "", assignee=assignee, priority=priority)
        except ValueError as exc:
            raise ApplicationRejection("item-create-rejected", str(exc)) from exc
        item = self.backend.get_work_item(self.store, item_id)
        if item is None:  # pragma: no cover - backend postcondition
            raise ApplicationRejection("item-create-failed", "created item could not be read back", 500)
        result = {"item": item, "track_name": track_name}
        if release_digest is not None:
            result["review_release_digest"] = release_digest
        return result

    def _item_edit(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """CAS-edit an item and append an audit event as the authenticated actor."""
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        description = arguments.get("description")
        try:
            db.validate_work_item_description(description)
        except ValueError as exc:
            raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        expected_revision = _optional_text(
            arguments.get("expected_revision"), "expected_revision"
        )
        if not expected_revision:
            raise ApplicationRejection(
                "invalid-arguments", "expected_revision is required", 422
            )
        try:
            db.validate_item_edit_revision(expected_revision)
        except ValueError as exc:
            raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        if self.backend.get_work_item(self.store, item_id) is None:
            raise ApplicationRejection(
                "item-not-found", f"Item #{item_id} not found", 404
            )
        try:
            result = self.backend.update_work_item_description(
                self.store,
                item_id,
                description,
                expected_revision=expected_revision,
                actor=context.identity.actor,
            )
        except db.EditConflict as exc:
            raise ApplicationRejection("item-edit-conflict", str(exc), 409) from exc
        except ValueError as exc:
            raise ApplicationRejection("item-edit-rejected", str(exc), 422) from exc
        return {
            "repo_id": self.repo_id,
            "item_id": item_id,
            "actor": context.identity.actor,
            **result,
        }

    def _item_priority(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        """Set or clear an item's native priority."""
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        priority = arguments.get("priority")
        try:
            priority = db.validate_priority(priority)
        except ValueError as exc:
            raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        if self.backend.get_work_item(self.store, item_id) is None:
            raise ApplicationRejection(
                "item-not-found", f"Item #{item_id} not found", 404
            )
        try:
            self.backend.set_work_item_priority(self.store, item_id, priority)
        except ValueError as exc:
            raise ApplicationRejection("item-priority-rejected", str(exc), 422) from exc
        item = self.backend.get_work_item(self.store, item_id)
        if item is None:  # pragma: no cover - backend postcondition
            raise ApplicationRejection(
                "item-priority-failed", "updated item could not be read back", 500
            )
        return {"item": item}

    def _resolve_sprint(
        self, requested: Any, *, prefer_backlog: bool = False
    ) -> dict[str, Any]:
        if requested is not None:
            sprint_id = _positive_int(requested, "sprint_id")
            sprint = self.backend.get_sprint(self.store, sprint_id)
            if sprint is None:
                raise ApplicationRejection(
                    "sprint-not-found", f"Sprint #{sprint_id} not found", 404
                )
            return sprint
        if prefer_backlog:
            backlog = [
                row
                for row in self.backend.list_sprints(self.store)
                if row.get("kind") == "backlog" and row.get("status") != "closed"
            ]
            if len(backlog) == 1:
                return backlog[0]
            if len(backlog) > 1:
                raise ApplicationRejection(
                    "ambiguous-sprint", "multiple open backlog sprints are available"
                )
        active = self.backend.get_active_sprint(self.store)
        if active is None:
            raise ApplicationRejection(
                "sprint-not-found", "no active sprint found", 404
            )
        return active

    def _read_next_work(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        return self.next_work(arguments.get("sprint_id"), identity=context.identity)

    def _note_implicit_activity(
        self, operation: str, arguments: Mapping[str, Any], result: Mapping[str, Any]
    ) -> None:
        """Move the activity clock for the caller's own reservations.

        This is what keeps ``last_activity_at`` a measure of work rather than
        of remembered ceremony, without reintroducing a heartbeat: nothing is
        required, nothing lapses, and a session that does its work outside
        sprintctl still has explicit ``reservation touch``.

        Attribution is by session, not by actor name, and a failure here is
        never allowed to fail the operation that already committed.  Which
        operations qualify -- and which argument names their item -- lives in
        :mod:`sprintctl.reservation` so the served and direct paths cannot
        disagree about it.
        """
        session_id = arguments.get("session_id")
        if not session_id:
            return
        item_id = _reservation.activity_item_id(operation, arguments, result)
        if item_id is None:
            return
        note = getattr(self.backend, "note_session_activity", None)
        if note is None:
            return
        try:
            note(self.store, item_id, session_id=str(session_id))
        except Exception:  # pragma: no cover - advisory bookkeeping only
            pass

    def _read_reservations(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        return {"repo_id": self.repo_id, "reservations": self.backend.list_reservations(
            self.store, arguments.get("item_id"), active_only=arguments.get("active_only", True))}

    def _read_reservation(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        reservation_id = _positive_int(arguments.get("reservation_id"), "reservation_id")
        value = self.backend.get_reservation(self.store, reservation_id)
        if value is None:
            raise ApplicationRejection("reservation-not-found", "reservation not found", 404)
        return {"repo_id": self.repo_id, "reservation": self._with_release_warnings([value])[0]}

    def _with_release_warnings(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return _releases.annotate_reservations(
            rows, lambda digest: self.backend.get_release(self.store, digest))

    def _reservation_reserve(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        actor = _required_text(arguments.get("actor"), "actor")
        authenticated_actor = getattr(context.identity, "actor", None)
        if authenticated_actor is not None and actor != authenticated_actor:
            raise _reservation_actor_mismatch(actor, authenticated_actor)
        expected_revision = arguments.get("expected_revision")
        contract = None
        if "acceptance_contract" in arguments:
            if not isinstance(arguments["acceptance_contract"], dict):
                raise ApplicationRejection("invalid-arguments", "acceptance_contract must be an object", 422)
            if expected_revision is None or (arguments.get("role") or _reservation.DEFAULT_ROLE) != "execution":
                raise ApplicationRejection("invalid-arguments",
                    "an explicit acceptance contract requires an execution reservation and expected_revision", 422)
            try:
                contract = _releases.normalize_acceptance_contract(arguments["acceptance_contract"])
            except ValueError as exc:
                raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        if expected_revision is not None:
            try:
                _releases.validate_basis(expected_revision)
            except ValueError as exc:
                raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        try:
            row = self.backend.reserve(self.store, _positive_int(arguments.get("item_id"), "item_id"),
                actor=actor, session_id=_required_text(arguments.get("session_id"), "session_id"),
                role=arguments.get("role") or _reservation.DEFAULT_ROLE,
                correlation_ref=arguments.get("correlation_ref"),
                interrupt_existing=bool(arguments.get("interrupt_existing", False)),
                expected_revision=expected_revision, acceptance_contract=contract)
        except _releases.StaleReleaseBasis as exc:
            # A queued request made against an item revision that has since
            # moved on: the same stale-basis refusal authority commands get.
            raise ApplicationRejection(exc.reason_code, str(exc), 409) from exc
        return {"repo_id": self.repo_id, "reservation": row}

    def _reservation_reserve_v1(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        """Bound native replay. Legacy reserve remains a separate operation."""
        if "work:write" not in (getattr(context.identity, "authorities", None) or ()):
            raise ApplicationRejection("authority-required", "reserve-v1 requires work:write", 403)
        principal_id, workspace_id = _identity_binding(context)
        participant = getattr(self.backend, "reserve_in_transaction", None)
        if not callable(participant):
            raise ApplicationRejection("reservation-replay-unavailable", "native reserve replay is unavailable", 422)
        allowed = {"item_id", "actor", "session_id", "role", "correlation_ref", "interrupt_existing", "expected_revision", "acceptance_contract"}
        if set(arguments) - allowed:
            raise ApplicationRejection("invalid-arguments", "reserve-v1 arguments must match its closed schema", 422)
        key = _idempotency_key(getattr(context, "idempotency_key", None))
        actor = _required_text(arguments.get("actor"), "actor")
        authenticated_actor = getattr(context.identity, "actor", None)
        if authenticated_actor is not None and actor != authenticated_actor:
            raise _reservation_actor_mismatch(actor, authenticated_actor)
        role = arguments.get("role", _reservation.DEFAULT_ROLE)
        interrupt = arguments.get("interrupt_existing", False)
        if role not in _reservation.ROLES or not isinstance(interrupt, bool):
            raise ApplicationRejection("invalid-arguments", "invalid reserve role or interruption flag", 422)
        basis = arguments.get("expected_revision")
        if basis is not None:
            try:
                basis = _releases.validate_basis(basis)
            except ValueError as exc:
                raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        correlation = arguments.get("correlation_ref")
        if correlation is not None and not isinstance(correlation, str):
            raise ApplicationRejection("invalid-arguments", "correlation_ref must be text or null", 422)
        if "acceptance_contract" in arguments:
            if not isinstance(arguments["acceptance_contract"], dict):
                raise ApplicationRejection("invalid-arguments", "acceptance_contract must be an object", 422)
            if basis is None or role != "execution":
                raise ApplicationRejection("invalid-arguments",
                    "an explicit acceptance contract requires an execution reservation and expected_revision", 422)
        # The ledger digest covers the scope as sent, so a request accepted
        # before scopes were checked still replays; only a new one is checked.
        given = arguments.get("acceptance_contract")
        try:
            contract = (_releases.read_acceptance_contract(given) if given is not None
                        else _releases.normalize_acceptance_contract(None))
        except ValueError as exc:
            raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        normalized = {"item_id": _positive_int(arguments.get("item_id"), "item_id"),
                      "actor": actor, "session_id": _required_text(arguments.get("session_id"), "session_id"),
                      "role": role, "correlation_ref": correlation,
                      "interrupt_existing": interrupt, "expected_revision": basis,
                      "acceptance_contract": contract}
        from . import pg as _pg

        def effect(cur: Any) -> dict[str, Any]:
            try:
                checked = _releases.normalize_acceptance_contract(contract)
            except ValueError as exc:
                raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
            row = participant(cur, self.store, normalized["item_id"],
                **{**{name: value for name, value in normalized.items() if name != "item_id"},
                   "acceptance_contract": checked})
            # Native ledger snapshots are JSON; direct compatibility callers
            # retain their existing backend timestamp representations.
            return {**_pg._norm(row), "conflicting_reservations": [
                _pg._norm(conflict) for conflict in row["conflicting_reservations"]
            ]}

        try:
            snapshot, replayed = self.backend.idempotent_write(
                self.store, workspace_id=workspace_id, principal_id=principal_id,
                tool="reservation.reserve-v1", key=key,
                request_digest=_request_digest("reservation.reserve-v1", normalized),
                effect=effect,
                with_replay=True,
            )
        except _pg.IdempotencyConflict as exc:
            raise ApplicationRejection(exc.code, str(exc), 409) from exc
        except _releases.StaleReleaseBasis as exc:
            raise ApplicationRejection(exc.reason_code, str(exc), 409) from exc
        except _reservation.ReservationConflict as exc:
            raise ApplicationRejection("reservations-disabled-maintenance", str(exc), 409) from exc
        current = self.backend.current_reservation_with_conflicts(self.store, snapshot["id"])
        if current is None:
            raise ApplicationRejection("reservation-receipt-unavailable", "stored reservation is unavailable", 409)
        return {"repo_id": self.repo_id, "reservation": {
            **current, "admission_snapshot": snapshot, "replayed": replayed,
        }}

    def _reservation_touch(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        row = self.backend.touch_reservation(self.store, _positive_int(arguments.get("reservation_id"), "reservation_id"),
            session_id=_required_text(arguments.get("session_id"), "session_id"), correlation_ref=arguments.get("correlation_ref"))
        return {"repo_id": self.repo_id, "reservation": row}

    def _reservation_reassign(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        actor = _required_text(arguments.get("actor"), "actor")
        authenticated_actor = getattr(context.identity, "actor", None)
        if authenticated_actor is not None and actor != authenticated_actor:
            raise _reservation_actor_mismatch(actor, authenticated_actor)
        row = self.backend.reassign_reservation(self.store, _positive_int(arguments.get("reservation_id"), "reservation_id"),
            actor=actor, session_id=_required_text(arguments.get("session_id"), "session_id"), correlation_ref=arguments.get("correlation_ref"))
        return {"repo_id": self.repo_id, "reservation": row}

    def _reservation_release(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        # The supplied actor is not decoration: `release_reservation` writes it as
        # the `reservation.released` event actor (`db.py`/`pg.py`), so an
        # unvalidated value is recorded in the durable work record as the party
        # that released. `reserve` and `reassign` have always bound this to the
        # authenticated identity; `release` did not, which made attribution
        # forgeable by any principal authorized for the repository. Bind it the
        # same way, and default to the authenticated actor when none is given
        # rather than falling through to the original reserver.
        authenticated_actor = getattr(context.identity, "actor", None)
        actor = arguments.get("actor")
        if actor is not None and authenticated_actor is not None and actor != authenticated_actor:
            raise _reservation_actor_mismatch(actor, authenticated_actor)
        row = self.backend.release_reservation(self.store, _positive_int(arguments.get("reservation_id"), "reservation_id"), actor=actor or authenticated_actor)
        return {"repo_id": self.repo_id, "reservation": row}

    # -- work.run.* / work.evidence.* / work.session-note.* ----------------
    # agentops#2466 (E2): run handles, the evidence chain and session notes
    # the vuoro-mcp-edge record bucket serves (vuoro:evidence.record ->
    # work:evidence). Every operation binds to the authenticated identity's
    # principal_id/workspace_id and OAuth client_id/grant_id, never to a
    # client-supplied value -- the same
    # rule work.identity.current applies to actor. Each write operation is
    # its own idempotent unit (see the module comment on
    # WORK_OPERATION_CONTRACTS in vuoro_adapter.py for why the ledger is
    # embedded rather than exposed as its own operations).

    def _require_owned_run(self, run_id: str, context: InvocationContext) -> dict[str, Any]:
        """The run row if it belongs to the caller; ``run-not-found`` otherwise.

        One rejection code for an unknown run id and for a run bound to a
        different principal, workspace, client or grant, so a caller cannot
        use this to probe which run ids exist (mirrors
        vuoro_mcp_edge.runs.RunRegistry.resolve's contract).
        """
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        try:
            return self.backend.resolve_run(
                self.store, run_id, principal_id=principal_id, workspace_id=workspace_id,
                client_id=client_id, grant_id=grant_id,
            )
        except _pg.RunNotFound as exc:
            raise ApplicationRejection("run-not-found", str(exc), 404) from exc

    def _delegated_context(
        self, context: InvocationContext, operation: str, run_id: str
    ) -> _delegation_contract.DelegatedRunContext | None:
        raw = getattr(context.identity, "delegation", None)
        if raw is None:
            return None
        delegated = _delegation_contract.validate_delegated_context(raw)
        if operation not in _delegation_contract.DELEGATED_OPERATIONS:
            raise _delegation_contract.DelegationRefused(
                "delegation-operation-not-allowed", "operation is outside the delegated surface", 403
            )
        if delegated.run_id != run_id:
            raise _delegation_contract.DelegationRefused(
                "delegation-run-mismatch", "operation run_id differs from the delegated run", 403
            )
        return delegated

    def _revalidate_delegation(
        self,
        cur: Any,
        context: InvocationContext,
        delegated: _delegation_contract.DelegatedRunContext | None,
        operation: str,
        run_id: str,
    ) -> None:
        if delegated is None:
            return
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        _delegation_storage.require_live(
            cur, self.store, context=delegated, operation=operation, run_id=run_id,
            principal_id=principal_id, workspace_id=workspace_id,
            client_id=client_id, grant_id=grant_id,
            authorities=set(getattr(context.identity, "authorities", ()) or ()),
        )

    def resolve_run_delegation_digest(
        self, token_sha256: str
    ) -> _delegation_contract.ResolvedRunDelegation:
        """Resolve a delegated credential through the owner, for service auth.

        This is intentionally not a catalog operation and takes only a token
        digest. The returned record's repository and parent binding are
        authoritative; callers must scope any subsequent request to exactly
        that owner-returned repository. The operation handler rechecks the
        stored row in its own transaction.
        """
        if not callable(getattr(self.backend, "resolve_run", None)) or (
            getattr(self.store, "remote_schema_version", None) or 0
        ) < _delegation_contract.SCHEMA_VERSION:
            raise _delegation_contract.DelegationRefused(
                "owner-capability-unavailable",
                "run delegation resolution requires the PostgreSQL schema 27 owner",
                503,
            )
        return _delegation_storage.resolve_token_digest(self.store, token_sha256)

    def _idempotent_write(
        self,
        context: InvocationContext,
        tool: str,
        arguments: dict[str, Any],
        effect: Callable[[Any, str], dict[str, Any]],
        *,
        digest_exclude: frozenset[str] = frozenset(),
        digest_binding: Mapping[str, Any] | None = None,
        after_result: Callable[[Any, dict[str, Any], bool], Any] | None = None,
    ) -> dict[str, Any]:
        """Replay a stored result, refuse a conflicting one, or perform ``effect``.

        Mirrors ``vuoro_mcp_edge.idempotency.replay_or_conflict``'s contract:
        same key, same digest -> the stored result and no second effect; same
        key, different digest -> ``idempotency-conflict``.  The ledger claim,
        ``effect(cur)`` and the stored result commit in one transaction (see
        ``pg.idempotent_write``), so concurrent same-key callers run the
        effect at most once and a failed effect leaves nothing committed.
        ``effect``'s own exceptions propagate after that rollback, so a caller
        can retry the same idempotency_key with corrected arguments after a
        non-idempotency rejection (e.g. ``evidence-chain-conflict``) instead
        of being permanently stuck on a key that never stored a result.

        ``effect(cur, request_digest)`` receives the transaction's cursor and
        must do all of its writes through it -- a write that commits on its
        own would escape the rollback.  It stores ``request_digest`` on the
        row it writes, so the storage layer refuses a same-key retry with
        different arguments on its own as well (``pg.IdempotencyConflict``),
        whatever order the ledger and the row were written in.

        ``digest_exclude`` is passed to ``_request_digest`` (see its
        docstring) for arguments that vary with server-observed state rather
        than caller intent.  ``digest_binding`` adds identity-derived values
        that are part of the request (a run's client/grant binding) without
        making them wire arguments.

        PostgreSQL only: these operations are served solely by
        ``WorkApplication.postgres``; the local SQLite backend has no run,
        evidence or ledger storage, so it has no second ledger to keep
        consistent.
        """
        principal_id, workspace_id = _identity_binding(context)
        key = _required_text(arguments.get("idempotency_key"), "idempotency_key")
        digest = _request_digest(
            tool, {**arguments, **(digest_binding or {})}, exclude=digest_exclude
        )
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        try:
            call = {
                "workspace_id": workspace_id,
                "principal_id": principal_id,
                "tool": tool,
                "key": key,
                "request_digest": digest,
                "effect": lambda cur: effect(cur, digest),
            }
            if after_result is not None:
                call["after_result"] = after_result
            return self.backend.idempotent_write(self.store, **call)
        except _pg.IdempotencyConflict as exc:
            raise ApplicationRejection(exc.code, str(exc), 409) from exc

    def _run_register(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        # agentops#2525: callers omit predecessor_run_id when there is none
        # (the schema admits only a string), so a register request without
        # one keeps the digest it always had and replays unchanged.
        predecessor_run_id = arguments.get("predecessor_run_id")
        if predecessor_run_id is not None:
            # Eligibility includes work:read (contract section 4); the edge
            # checks it first, and the owner does not rely on that.
            authorities = getattr(getattr(context, "identity", None), "authorities", None) or ()
            if "work:read" not in authorities:
                raise ApplicationRejection(
                    "authority-required",
                    "naming a predecessor run requires the work:read authority",
                    403,
                )
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        def effect(cur: Any, request_digest: str) -> dict[str, Any]:
            try:
                return _register(cur, request_digest)
            except _pg.PredecessorNotEligible as exc:
                raise ApplicationRejection(exc.code, str(exc), 422) from exc

        def _register(cur: Any, request_digest: str) -> dict[str, Any]:
            row = self.backend.register_run(
                self.store,
                principal_id=principal_id,
                workspace_id=workspace_id,
                client_id=client_id,
                grant_id=grant_id,
                idempotency_key=arguments["idempotency_key"],
                request_digest=request_digest,
                harness_id=arguments["harness_id"],
                harness_build=arguments["harness_build"],
                model_id=arguments["model_id"],
                recipe_id=arguments["recipe_id"],
                observed_profile=arguments["observed_profile"],
                predecessor_run_id=predecessor_run_id,
                cur=cur,
            )
            return {"repo_id": self.repo_id, "run": row}

        # The binding is part of the request: the same key under another
        # grant is a conflict, never a replay of that grant's run.
        return self._idempotent_write(
            context, "register_run", arguments, effect,
            digest_binding={"client_id": client_id, "grant_id": grant_id},
        )

    def _run_delegate(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        identity = context.identity
        if getattr(identity, "delegation", None) is not None:
            raise _delegation_contract.DelegationRefused(
                "delegation-depth-exceeded", "delegated identities cannot mint another delegation", 403
            )
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        run_id = _required_text(arguments.get("run_id"), "run_id")
        creator_instance_id = _required_text(
            arguments.get("creator_instance_id"), "creator_instance_id"
        )
        if _inbox.INSTANCE_ID_RE.fullmatch(creator_instance_id) is None:
            raise _delegation_contract.DelegationRefused(
                "invalid-arguments", "creator_instance_id is malformed", 422
            )
        authorities = set(getattr(identity, "authorities", ()) or ())
        operations = _delegation_storage.validate_operations(
            arguments.get("operations"), authorities
        )
        if (_delegation_contract.CURRENTNESS_OPERATION in operations
                and (getattr(self.store,"remote_schema_version",None) or 0) < 31):
            raise ApplicationRejection("owner-capability-unavailable", "Currentness delegation requires schema31", 503)
        ttl_seconds = _delegation_storage.validate_ttl_seconds(arguments.get("ttl_seconds"))
        key = _delegation_storage.validate_idempotency_key(arguments.get("idempotency_key"))
        parent_expires_at = _delegation_storage.parse_parent_expiry(
            getattr(identity, "expires_at", None)
        )
        token = _delegation_storage.mint_token()

        def effect(cur: Any, request_digest: str) -> dict[str, Any]:
            return _delegation_storage.mint(
                cur, self.store, principal_id=principal_id, workspace_id=workspace_id,
                client_id=client_id, grant_id=grant_id, authorities=authorities,
                run_id=run_id, creator_instance_id=creator_instance_id,
                operations=operations, ttl_seconds=ttl_seconds,
                parent_expires_at=parent_expires_at, idempotency_key=key,
                request_digest=request_digest,
                token_sha256=hashlib.sha256(token.encode("ascii")).hexdigest(),
            )

        def release_token(_cur: Any, result: dict[str, Any], replayed: bool) -> dict[str, Any]:
            record = result["delegation"]
            issued = not replayed and result.get("_owner_created") is True
            return {
                **record,
                "token": token if issued else None,
                "replayed": replayed or not issued,
            }

        return self._idempotent_write(
            context, "delegate_run", arguments, effect,
            digest_binding={"client_id": client_id, "grant_id": grant_id},
            after_result=release_token,
        )

    def _run_delegation_revoke(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        key = _delegation_storage.validate_idempotency_key(arguments.get("idempotency_key"))
        delegation_id = _required_text(arguments.get("delegation_id"), "delegation_id")
        reason = arguments.get("reason")

        def effect(cur: Any, _request_digest: str) -> dict[str, Any]:
            return _delegation_storage.revoke(
                cur, self.store, principal_id=principal_id, workspace_id=workspace_id,
                client_id=client_id, grant_id=grant_id,
                delegation_id=delegation_id, reason=reason,
            )

        return self._idempotent_write(
            context, "revoke_delegation", arguments, effect,
            digest_binding={"client_id": client_id, "grant_id": grant_id},
            after_result=lambda _cur, result, replayed: {
                **result, "replayed": replayed,
            },
        )

    def _run_delegation_get(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        with self.store.conn.cursor() as cur:
            return _delegation_storage.get(
                cur, self.store, principal_id=principal_id, workspace_id=workspace_id,
                client_id=client_id, grant_id=grant_id,
                delegation_id=arguments.get("delegation_id"),
            )

    def _run_register_correlated(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """Register a run and append its verified invocation receipt atomically.

        Correlation metadata is read only from the identity object that the
        serving boundary constructed after validating its signed assertion;
        it is deliberately absent from the operation arguments and digest.
        """
        identity = getattr(context, "identity", None)
        if "work:evidence" not in (getattr(identity, "authorities", None) or ()):
            raise ApplicationRejection(
                "authority-required", "correlated registration requires work:evidence", 403
            )
        invocation_id = getattr(identity, "invocation_id", None)
        attempt_id = getattr(identity, "attempt_id", None)
        principal_epoch = getattr(identity, "principal_epoch", None)
        from .run_invocation import ATTEMPT_ID_RE, INVOCATION_ID_RE

        if (
            not isinstance(invocation_id, str)
            or not INVOCATION_ID_RE.fullmatch(invocation_id)
            or not isinstance(attempt_id, str)
            or not ATTEMPT_ID_RE.fullmatch(attempt_id)
            or isinstance(principal_epoch, bool)
            or not isinstance(principal_epoch, int)
            or not 0 <= principal_epoch <= 9007199254740991
        ):
            raise ApplicationRejection(
                "invocation-correlation-required",
                "correlated registration requires a verified invocation, attempt, and principal epoch",
                422,
            )

        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        request_digest = _request_digest(
            "register_run", {**arguments, "client_id": client_id, "grant_id": grant_id}
        )
        predecessor_run_id = arguments.get("predecessor_run_id")
        if predecessor_run_id is not None:
            authorities = getattr(identity, "authorities", None) or ()
            if "work:read" not in authorities:
                raise ApplicationRejection(
                    "authority-required",
                    "naming a predecessor run requires the work:read authority",
                    403,
                )
        from . import pg as _pg

        run_created: list[bool] = []

        def effect(cur: Any, request_digest: str) -> dict[str, Any]:
            row, created = self.backend.register_run(
                self.store,
                principal_id=principal_id,
                workspace_id=workspace_id,
                client_id=client_id,
                grant_id=grant_id,
                idempotency_key=arguments["idempotency_key"],
                request_digest=request_digest,
                harness_id=arguments["harness_id"],
                harness_build=arguments["harness_build"],
                model_id=arguments["model_id"],
                recipe_id=arguments["recipe_id"],
                observed_profile=arguments["observed_profile"],
                predecessor_run_id=predecessor_run_id,
                cur=cur,
                return_created=True,
            )
            run_created.append(created)
            return {"repo_id": self.repo_id, "run": row}

        def append_receipt(
            cur: Any, legacy_result: dict[str, Any], replayed: bool
        ) -> dict[str, Any]:
            receipt = self.backend.record_run_invocation_attempt(
                self.store,
                cur=cur,
                run_id=legacy_result["run"]["run_id"],
                invocation_id=invocation_id,
                attempt_id=attempt_id,
                principal_id=principal_id,
                principal_epoch=principal_epoch,
                workspace_id=workspace_id,
                client_id=client_id,
                grant_id=grant_id,
                owner_request_digest=request_digest,
                allow_new_binding=bool(not replayed and run_created and run_created[-1]),
            )
            return {
                "repo_id": legacy_result["repo_id"],
                "run": legacy_result["run"],
                "correlation_status": "bound" if receipt is not None else "legacy-unbound",
                "receipt": receipt,
            }

        try:
            return self._idempotent_write(
                context,
                "register_run",
                arguments,
                effect,
                digest_binding={"client_id": client_id, "grant_id": grant_id},
                after_result=append_receipt,
            )
        except _pg.PredecessorNotEligible as exc:
            raise ApplicationRejection(exc.code, str(exc), 422) from exc
        except _pg.RunInvocationConflict as exc:
            raise ApplicationRejection("invocation-correlation-conflict", str(exc), 409) from exc
        except _pg.RunInvocationIntegrityError as exc:
            raise ApplicationRejection(
                "run-invocation-integrity-unknown",
                "run receipt integrity could not be verified; retry or inspect owner state",
                503,
            ) from exc
        except ApplicationRejection:
            raise
        except Exception as exc:
            raise ApplicationRejection(
                "run-invocation-write-unknown",
                "the owner write outcome is unknown; retry with the same idempotency key",
                503,
            ) from exc

    def _run_invocation_receipt_get(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        run_id = _required_text(arguments.get("run_id"), "run_id")
        invocation_id = _required_text(arguments.get("invocation_id"), "invocation_id")
        attempt_id = _required_text(arguments.get("attempt_id"), "attempt_id")
        identity = getattr(context, "identity", None)
        if "work:read" not in (getattr(identity, "authorities", None) or ()):
            raise ApplicationRejection(
                "authority-required", "invocation receipt reads require work:read", 403
            )
        principal_epoch = getattr(identity, "principal_epoch", None)
        if (
            isinstance(principal_epoch, bool)
            or not isinstance(principal_epoch, int)
            or not 0 <= principal_epoch <= 9007199254740991
        ):
            raise ApplicationRejection(
                "identity-unbound", "the caller has no verified principal epoch", 403
            )
        # The same current owner lookup is the privacy gate and runs before
        # correlation storage is queried.
        self._require_owned_run(run_id, context)
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        from . import pg as _pg
        try:
            receipt = self.backend.get_run_invocation_receipt(
                self.store,
                run_id=run_id,
                invocation_id=invocation_id,
                attempt_id=attempt_id,
                principal_id=principal_id,
                principal_epoch=principal_epoch,
                workspace_id=workspace_id,
                client_id=client_id,
                grant_id=grant_id,
            )
        except _pg.RunNotFound as exc:
            raise ApplicationRejection("run-not-found", str(exc), 404) from exc
        except _pg.RunInvocationIntegrityError as exc:
            raise ApplicationRejection(
                "run-invocation-integrity-unknown",
                "run receipt integrity could not be verified",
                503,
            ) from exc
        if receipt is None:
            raise ApplicationRejection(
                "correlation-absent", "the owned run has no exact invocation receipt", 404
            )
        return receipt

    def _run_resolve(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        delegated = self._delegated_context(
            context, "work.run.resolve-v1", arguments["run_id"]
        )
        if delegated is not None:
            with self.store.conn.cursor() as cur:
                self._revalidate_delegation(
                    cur, context, delegated, "work.run.resolve-v1", arguments["run_id"]
                )
        row = self._require_owned_run(arguments["run_id"], context)
        return {
            "repo_id": self.repo_id,
            "run_id": row["run_id"],
            "principal_id": row["principal_id"],
            "workspace_id": row["workspace_id"],
            "client_id": row["client_id"],
            "grant_id": row["grant_id"],
        }

    def _run_resolve_v2(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        """resolve-v1's binding plus ``issued_at``, ``superseded_by_run_id``
        and ``state`` (active | superseded), under the same binding rule."""
        if not callable(getattr(self.backend, "resolve_run_facts", None)):
            raise ApplicationRejection(
                "unsupported-backend", "run resolution requires the PostgreSQL owner", 501
            )
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        try:
            facts = self.backend.resolve_run_facts(
                self.store, arguments["run_id"], principal_id=principal_id,
                workspace_id=workspace_id, client_id=client_id, grant_id=grant_id,
            )
        except _pg.RunNotFound as exc:
            raise ApplicationRejection("run-not-found", str(exc), 404) from exc
        return {"repo_id": self.repo_id, **facts}

    def _require_approval_capability(self, operation: str, context: InvocationContext) -> None:
        # The service checks the catalog authority first; this is the owner's
        # own fail-closed check for a caller that reaches invoke directly.
        required = _approval.OPERATION_AUTHORITIES[operation]
        authorities = getattr(getattr(context, "identity", None), "authorities", None) or ()
        if required not in authorities:
            raise ApplicationRejection(
                "authority-required", f"{operation} requires the {required} authority", 403
            )
        if not callable(getattr(self.backend, "idempotent_write", None)):
            raise ApplicationRejection(
                "unsupported-backend",
                "approvals require the PostgreSQL owner; standalone SQLite does not store them",
                501,
            )
        if (getattr(self.store, "remote_schema_version", None) or 0) < _approval.SCHEMA_VERSION:
            raise ApplicationRejection(
                "owner-capability-unavailable",
                f"approvals require the PostgreSQL schema {_approval.SCHEMA_VERSION} owner",
                503,
            )

    def _approval_record(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        self._require_approval_capability(_approval.OPERATION_RECORD, context)
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        try:
            fields = _approval.record_arguments(arguments)
        except _approval.ApprovalRefused as exc:
            raise ApplicationRejection(exc.code, str(exc), exc.http_status) from exc

        def effect(cur: Any, request_digest: str) -> dict[str, Any]:
            try:
                return _approval.record(
                    cur, self.store, principal_id=principal_id, workspace_id=workspace_id,
                    client_id=client_id, grant_id=grant_id,
                    idempotency_key=arguments["idempotency_key"], request_digest=request_digest,
                    **fields,
                )
            except _approval.ApprovalRefused as exc:
                raise ApplicationRejection(exc.code, str(exc), exc.http_status) from exc

        # The approver's grant is part of the request: the same key under
        # another grant is a conflict, never a replay of that grant's record.
        return self._idempotent_write(
            context, _approval.LEDGER_TOOL, arguments, effect,
            digest_binding={"client_id": client_id, "grant_id": grant_id},
            after_result=lambda _cur, result, replayed: {**result, "replayed": replayed},
        )

    def _approval_get(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        self._require_approval_capability(_approval.OPERATION_GET, context)
        _principal_id, workspace_id = _identity_binding(context)
        try:
            approval_id = _approval.get_arguments(arguments)
            with self.store.conn.cursor() as cur:
                return _approval.get(cur, self.store, workspace_id=workspace_id,
                                     approval_id=approval_id)
        except _approval.ApprovalRefused as exc:
            raise ApplicationRejection(exc.code, str(exc), exc.http_status) from exc

    def _run_predecessor_context(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """agentops#2525: the predecessor's notes and evidence, read through
        the caller's own run.  ``run_id`` must resolve to the caller's exact
        binding (``run-not-found`` otherwise, the same answer as for an
        unknown id); the predecessor itself is never resolved to the caller.
        """
        run_id = arguments["run_id"]
        delegated = self._delegated_context(
            context, "work.run.predecessor-context-v1", run_id
        )
        limit = _positive_int(
            arguments.get("limit", PREDECESSOR_CONTEXT_DEFAULT_LIMIT), "limit"
        )
        if limit > PREDECESSOR_CONTEXT_MAX_LIMIT:
            raise ApplicationRejection(
                "invalid-arguments",
                f"limit must be at most {PREDECESSOR_CONTEXT_MAX_LIMIT}",
                422,
            )
        after_note_id = arguments.get("after_note_id")
        after_chain_seq = arguments.get("after_chain_seq")
        if after_note_id is not None:
            after_note_id = _non_negative_int(after_note_id, "after_note_id")
        if after_chain_seq is not None:
            after_chain_seq = _non_negative_int(after_chain_seq, "after_chain_seq")
        if delegated is not None:
            with self.store.conn.cursor() as cur:
                self._revalidate_delegation(
                    cur, context, delegated, "work.run.predecessor-context-v1", run_id
                )
        self._require_owned_run(run_id, context)
        from . import pg as _pg
        try:
            continued = self.backend.predecessor_context(
                self.store, run_id, limit=limit,
                after_note_id=after_note_id, after_chain_seq=after_chain_seq,
            )
        except _pg.PredecessorContextEntryExceedsByteBudget as exc:
            raise ApplicationRejection(exc.code, str(exc), 413) from exc
        return {"repo_id": self.repo_id, "run_id": run_id, **continued}

    def _evidence_tail(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        run_id = arguments["run_id"]
        self._require_owned_run(run_id, context)
        item = self.backend.evidence_tail(self.store, run_id)
        return {"repo_id": self.repo_id, "run_id": run_id, "item": item}

    def _evidence_entry(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        if set(arguments) != {"run_id", "chain_seq"}:
            raise ApplicationRejection("invalid-arguments", "entry lookup requires only run_id and chain_seq", 422)
        if "work:evidence" not in (getattr(context.identity, "authorities", ()) or ()):
            raise ApplicationRejection("authority-required", "entry lookup requires work:evidence", 403)
        run_id = arguments["run_id"]
        if not isinstance(run_id, str) or not re.fullmatch(r"run_[0-9A-HJKMNP-TV-Z]{26}", run_id):
            raise ApplicationRejection("invalid-arguments", "invalid run_id", 422)
        sequence = _non_negative_int(arguments["chain_seq"], "chain_seq")
        if getattr(context, "idempotency_key", None) is not None:
            raise ApplicationRejection("invalid-arguments", "entry lookup forbids an idempotency key", 422)
        if sequence > 9007199254740991:
            raise ApplicationRejection("invalid-arguments", "chain_seq exceeds the wire integer range", 422)
        self._require_owned_run(run_id, context)
        item = self.backend.evidence_entry(self.store, run_id, sequence)
        return {"repo_id": self.repo_id, "run_id": run_id, "item": item}

    def _evidence_evaluate_v2(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        if not callable(getattr(self.backend, "evaluate_evidence_snapshot", None)):
            raise ApplicationRejection(
                "unsupported-backend", "evidence evaluation requires the PostgreSQL owner", 501
            )
        return self._evidence_evaluate(arguments, context, with_effect=True)

    def _evidence_evaluate(
        self, arguments: dict[str, Any], context: InvocationContext, *, with_effect: bool = False
    ) -> dict[str, Any]:
        from . import evidence_evaluation as evaluation
        from . import pg as _pg

        authorities = getattr(context.identity, "authorities", ()) or ()
        if not {"work:evidence", "work:read"} <= set(authorities):
            raise ApplicationRejection(
                "authority-required",
                "evaluation requires work:evidence and work:read",
                403,
            )
        if getattr(context, "idempotency_key", None) is not None:
            raise ApplicationRejection(
                "invalid-arguments",
                "evaluation is read-only and accepts no idempotency key",
                422,
            )
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        try:
            effect = {}
            if with_effect:
                named, arguments = evaluation.validate_request_v2(arguments)
                effect = {"named_effect": named}
            else:
                evaluation.validate_request(arguments)
            return self.backend.evaluate_evidence_snapshot(
                self.store,
                **effect,
                binding={
                    "principal_id": principal_id,
                    "workspace_id": workspace_id,
                    "client_id": client_id,
                    "grant_id": grant_id,
                },
                **arguments,
            )
        except _pg.RunNotFound as exc:
            raise ApplicationRejection("run-not-found", str(exc), 404) from exc
        except _pg.EffectRefused as exc:
            raise self._effect_refused(exc) from exc
        except evaluation.EvaluationError as exc:
            raise ApplicationRejection(exc.code, str(exc), exc.status) from exc

    def _completion_assess(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        from . import completion_assessment as assessment
        from . import pg as _pg

        if "work:read" not in (getattr(context.identity, "authorities", ()) or ()):
            raise ApplicationRejection(
                "authority-required", "completion assessment requires work:read", 403
            )
        if getattr(context, "idempotency_key", None) is not None:
            raise ApplicationRejection(
                "invalid-arguments",
                "completion assessment is read-only and accepts no idempotency key",
                422,
            )
        try:
            assessment.validate_request(arguments)
        except assessment.AssessmentError as exc:
            raise ApplicationRejection(exc.code, str(exc), exc.status) from exc
        if not callable(getattr(self.backend, "repeatable_read_snapshot", None)) or not callable(
            getattr(self.backend, "evaluate_work_completion_snapshot", None)
        ):
            raise ApplicationRejection(
                "unsupported-backend", "completion assessment requires the PostgreSQL owner", 501
            )
        try:
            return self.backend.evaluate_work_completion_snapshot(
                self.store,
                item_id=arguments["item_id"],
                expected_revision=arguments["expected_revision"],
                release_digest=arguments["release_digest"],
            )
        except _pg.CompletionItemNotFound as exc:
            raise ApplicationRejection("item-not-found", str(exc), 404) from exc

    def _evidence_append(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        run_id = arguments["run_id"]
        delegated = self._delegated_context(context, "work.evidence.append-v1", run_id)
        self._require_owned_run(run_id, context)
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        def effect(cur: Any, request_digest: str) -> dict[str, Any]:
            self._revalidate_delegation(
                cur, context, delegated, "work.evidence.append-v1", run_id
            )
            try:
                item = self.backend.append_evidence(
                    self.store,
                    run_id,
                    idempotency_key=arguments["idempotency_key"],
                    request_digest=request_digest,
                    item_id=arguments["item_id"],
                    kind=arguments["kind"],
                    ref=arguments["ref"],
                    digest=arguments["digest"],
                    collector=arguments["collector"],
                    validity=arguments["validity"],
                    claims=arguments.get("claims") or [],
                    provenance=arguments.get("provenance") or {},
                    chain_seq=arguments["chain_seq"],
                    chain_prev_digest=arguments["chain_prev_digest"],
                    cur=cur,
                )
            except _pg.EvidenceChainConflict as exc:
                raise ApplicationRejection("evidence-chain-conflict", str(exc), 409) from exc
            return {"repo_id": self.repo_id, "run_id": run_id, "item": item}

        result = self._idempotent_write(
            context,
            "append_evidence",
            arguments,
            effect,
            digest_exclude=frozenset({"chain_seq", "chain_prev_digest"}),
            digest_binding=(
                {
                    "delegation_id": delegated.delegation_id,
                    "client_id": _grant_binding(context)[0],
                    "grant_id": _grant_binding(context)[1],
                }
                if delegated is not None else None
            ),
            after_result=(
                (lambda cur, stored, _replayed: self._revalidate_delegation(
                    cur, context, delegated, "work.evidence.append-v1", run_id
                ) or stored)
                if delegated is not None else None
            ),
        )
        return result

    def _session_note_write(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        note = arguments.get("note")
        if not isinstance(note, str) or not 1 <= len(note) <= SESSION_NOTE_MAX_LENGTH:
            raise ApplicationRejection(
                "invalid-arguments",
                f"note must contain 1 to {SESSION_NOTE_MAX_LENGTH} characters",
                422,
            )
        run_id = arguments["run_id"]
        delegated = self._delegated_context(context, "work.session-note.write-v1", run_id)
        self._require_owned_run(run_id, context)

        def effect(cur: Any, request_digest: str) -> dict[str, Any]:
            self._revalidate_delegation(
                cur, context, delegated, "work.session-note.write-v1", run_id
            )
            written_note = self.backend.write_session_note(
                self.store,
                run_id,
                note=note,
                idempotency_key=arguments["idempotency_key"],
                request_digest=request_digest,
                cur=cur,
            )
            return {"repo_id": self.repo_id, "run_id": run_id, **written_note}

        return self._idempotent_write(
            context, "write_session_note", arguments, effect,
            digest_binding=(
                {
                    "delegation_id": delegated.delegation_id,
                    "client_id": _grant_binding(context)[0],
                    "grant_id": _grant_binding(context)[1],
                }
                if delegated is not None else None
            ),
            after_result=(
                (lambda cur, stored, _replayed: self._revalidate_delegation(
                    cur, context, delegated, "work.session-note.write-v1", run_id
                ) or stored)
                if delegated is not None else None
            ),
        )

    # -- work.agent.* / work.message.* --------------------------------------
    # Agent directory and durable inbox, vuoro contract v1
    # (docs/architecture/agent-directory-and-inbox.md).  PostgreSQL only.
    # principal_id and workspace_id come from the authenticated identity and
    # the repository from the call's scope, never from the wire.  register,
    # observe and retire claim the idempotency ledger with the caller's
    # idempotency_key; send claims it with the message_id (the contract's
    # idempotency key for a message), so a same-sender retry replays its
    # stamps.  Receipts and cancels take no key: their natural keys replay.

    def _agent_inbox(self, operation: str, arguments: dict[str, Any],
                     context: InvocationContext) -> dict[str, Any]:
        if not callable(getattr(self.backend, "idempotent_write", None)):
            raise ApplicationRejection(
                "unsupported-backend",
                "the agent directory and inbox require the PostgreSQL owner; "
                "standalone SQLite does not store them",
                501,
            )
        if (getattr(self.store, "remote_schema_version", None) or 0) < _inbox.SCHEMA_VERSION:
            raise ApplicationRejection(
                "owner-capability-unavailable",
                f"the agent directory and inbox require the PostgreSQL schema {_inbox.SCHEMA_VERSION} owner",
                503,
            )
        from . import agent_inbox_pg as storage
        from . import pg as _pg

        principal_id, workspace_id = _identity_binding(context)
        try:
            if operation in _inbox.READ_OPERATIONS:
                with self.store.conn.cursor() as cur:
                    return self._agent_inbox_read(storage, cur, operation, arguments,
                                                  principal_id, workspace_id)
            if operation in (_inbox.OPERATION_RECEIPT, _inbox.OPERATION_CANCEL):
                if operation == _inbox.OPERATION_RECEIPT:
                    message_id, instance_id, kind, fields = _inbox.receipt_arguments(arguments)
                    body = lambda cur: storage.receipt(cur, self.store, principal_id, workspace_id,
                                                       message_id, instance_id, kind, fields)
                else:
                    args = _inbox.cancel_arguments(arguments)
                    body = lambda cur: storage.cancel(cur, self.store, principal_id, workspace_id,
                                                      args["message_id"], args["reason"])
                return _pg._in_write_transaction(self.store, None, body)
            return self._agent_inbox_write(storage, operation, arguments, principal_id, workspace_id)
        except _inbox.InboxRefused as exc:
            raise ApplicationRejection(exc.code, str(exc), exc.http_status, details=exc.details) from exc

    def _agent_inbox_read(self, storage: Any, cur: Any, operation: str, arguments: dict[str, Any],
                          principal_id: str, workspace_id: str) -> dict[str, Any]:
        if operation == _inbox.OPERATION_LIST:
            include_retired = _inbox.list_arguments(arguments)
            return {"entries": storage.directory(cur, self.store, workspace_id,
                                                 include_retired=include_retired)}
        if operation == _inbox.OPERATION_DESCRIBE:
            wanted = _inbox.describe_arguments(arguments)
            entries = storage.directory(cur, self.store, workspace_id, principal_id=wanted)
            if not entries:
                raise _inbox.InboxRefused("not-found", "no such principal is registered in this repository")
            return entries[0]
        if operation == _inbox.OPERATION_READ:
            return storage.read(cur, self.store, principal_id, workspace_id, _inbox.read_arguments(arguments))
        return storage.status(cur, self.store, principal_id, workspace_id,
                              _inbox.status_arguments(arguments))

    def _agent_inbox_write(self, storage: Any, operation: str, arguments: dict[str, Any],
                           principal_id: str, workspace_id: str) -> dict[str, Any]:
        from . import pg as _pg

        if operation == _inbox.OPERATION_SEND:
            envelope, encoded = _inbox.send_arguments(arguments)
            key, tool = envelope["message_id"], "agent_message_send"
            effect = lambda cur: storage.send(cur, self.store, principal_id, workspace_id, envelope, encoded)
        else:
            validate, write, tool = {
                _inbox.OPERATION_REGISTER: (_inbox.register_arguments, storage.register, "agent_register"),
                _inbox.OPERATION_OBSERVE: (_inbox.observe_arguments, storage.observe, "agent_observe"),
                _inbox.OPERATION_RETIRE: (_inbox.retire_arguments, storage.retire, "agent_retire"),
            }[operation]
            args = validate(arguments)
            key = args["idempotency_key"]
            effect = lambda cur: write(cur, self.store, principal_id, workspace_id, args)
        try:
            result, replayed = self.backend.idempotent_write(
                self.store, workspace_id=workspace_id, principal_id=principal_id, tool=tool, key=key,
                request_digest=_request_digest(tool, arguments), effect=effect, with_replay=True,
            )
        except _pg.IdempotencyConflict as exc:
            if operation == _inbox.OPERATION_SEND:
                raise _inbox.InboxRefused(
                    "message-id-conflict", "that message_id was already sent with another envelope"
                ) from exc
            raise _inbox.InboxRefused(exc.code, str(exc)) from exc
        return {**result, "replayed": bool(replayed or result.get("replayed"))}

    # -- work.request.* ----------------------------------------------------
    # Operator-request/v1 is a separate owner record family. Its packet is
    # untrusted instruction content; this handler changes neither work item
    # status nor protected-effect authorization.

    def _operator_request(self, operation: str, arguments: dict[str, Any],
                          context: InvocationContext) -> dict[str, Any]:
        if not callable(getattr(self.backend, "idempotent_write", None)):
            raise ApplicationRejection(
                "unsupported-backend",
                "operator requests require the PostgreSQL owner; standalone SQLite does not store them",
                501,
            )
        if (getattr(self.store, "remote_schema_version", None) or 0) < 28:
            raise ApplicationRejection(
                "owner-capability-unavailable",
                "operator requests require the PostgreSQL schema 28 owner",
                503,
            )
        from . import operator_request_pg as storage
        from . import pg as _pg

        if (operation == _operator_request_contract.OPERATION_CONTINUATION
                and (getattr(self.store, "remote_schema_version", None) or 0) < 29):
            raise ApplicationRejection(
                "owner-capability-unavailable", "continuation snapshots require the schema29 owner", 503,
            )

        if (operation == _operator_request_contract.OPERATION_CONTINUATION_RECEIPT
                and (getattr(self.store, "remote_schema_version", None) or 0) < 30):
            raise ApplicationRejection("owner-capability-unavailable", "continuation receipts require schema30", 503)

        principal_id, workspace_id = _identity_binding(context)
        # Both descriptors share the owner ledger, including historical v1 retries.
        if operation == _operator_request_contract.OPERATION_PROGRESS_V2:
            operation = _operator_request_contract.OPERATION_PROGRESS
        scoped_reads = {_operator_request_contract.OPERATION_ATTENTION, _operator_request_contract.OPERATION_STEPS}
        if operation in scoped_reads | {_operator_request_contract.OPERATION_DEFER,
                                        _operator_request_contract.OPERATION_DEFER_CLEAR,
                                        _operator_request_contract.OPERATION_PROGRESS}:
            scope = "work:read" if operation in scoped_reads else "work:evidence"
            if scope not in (getattr(context.identity, "authorities", None) or ()):
                raise ApplicationRejection("authority-required", f"{operation} requires {scope}", 403)
        if (operation == _operator_request_contract.OPERATION_CONTINUATION_RECEIPT
                and "work:write" not in (getattr(context.identity, "authorities", frozenset()) or frozenset())):
            raise ApplicationRejection("authority-required", "continuation receipt requires work:write", 403)
        if operation in {_operator_request_contract.OPERATION_ATTEST,
                         _operator_request_contract.OPERATION_DECLINE}:
            authorities = getattr(context.identity, "authorities", frozenset()) or frozenset()
            if "work:approve" not in authorities:
                raise ApplicationRejection(
                    "authority-required",
                    f"{operation} requires the work:approve capability",
                    403,
                )
        try:
            if operation in _operator_request_contract.READ_OPERATIONS:
                # Request headers, dependants and current work revisions must
                # describe one owner snapshot. A sibling also leaves any
                # transaction already owned by the caller untouched.
                with _pg.repeatable_read_snapshot(self.store) as snapshot, snapshot.conn.cursor() as cur:
                    if operation == _operator_request_contract.OPERATION_CONTINUATION:
                        args = _operator_request_contract.get_arguments(arguments)
                        return storage.continuation(cur, snapshot, workspace_id, args["request_id"])
                    if operation == _operator_request_contract.OPERATION_STEPS:
                        args = _operator_request_contract.get_arguments(arguments)
                        return storage.steps(cur, snapshot, principal_id, workspace_id, args["request_id"])
                    if operation == _operator_request_contract.OPERATION_ATTENTION:
                        args = _operator_request_contract.get_arguments(arguments)
                        return storage.attention(cur, snapshot, workspace_id, args["request_id"])
                    if operation == _operator_request_contract.OPERATION_GET:
                        args = _operator_request_contract.get_arguments(arguments)
                        return storage.get(cur, snapshot, workspace_id, args["request_id"])
                    if operation == _operator_request_contract.OPERATION_LIST:
                        args = _operator_request_contract.list_arguments(arguments)
                        return storage.list_requests(cur, snapshot, workspace_id, args)
                    args = _operator_request_contract.events_arguments(arguments)
                    return storage.events(cur, snapshot, workspace_id, args)

            parsers = {
                _operator_request_contract.OPERATION_CONTINUATION_RECEIPT: (
                    _operator_request_contract.continuation_receipt_arguments, storage.continuation_receipt,
                    "operator_continuation_receipt"),
                _operator_request_contract.OPERATION_PUBLISH: (
                    _operator_request_contract.publish_arguments, storage.publish, "operator_request_publish"),
                _operator_request_contract.OPERATION_REVISE: (
                    _operator_request_contract.revise_arguments, storage.revise, "operator_request_revise"),
                _operator_request_contract.OPERATION_DEPENDENT_ADD: (
                    _operator_request_contract.dependant_add_arguments, storage.add_dependant,
                    "operator_request_dependent_add"),
                _operator_request_contract.OPERATION_DEPENDENT_WITHDRAW: (
                    _operator_request_contract.dependant_withdraw_arguments, storage.withdraw_dependant,
                    "operator_request_dependent_withdraw"),
                _operator_request_contract.OPERATION_DEFER: (
                    _operator_request_contract.defer_arguments, storage.set_attention, "operator_request_defer"),
                _operator_request_contract.OPERATION_DEFER_CLEAR: (
                    _operator_request_contract.clear_deferral_arguments, storage.set_attention, "operator_request_defer_clear"),
                _operator_request_contract.OPERATION_PROGRESS: (
                    _operator_request_contract.progress_arguments, storage.progress,
                    "operator_request_progress"),
                _operator_request_contract.OPERATION_REPORT_PERFORMED: (
                    _operator_request_contract.report_performed_arguments, storage.report_performed,
                    "operator_request_report_performed"),
                _operator_request_contract.OPERATION_ATTEST: (
                    _operator_request_contract.attest_arguments, storage.attest, "operator_request_attest"),
                _operator_request_contract.OPERATION_DECLINE: (
                    _operator_request_contract.decline_arguments, storage.decline, "operator_request_decline"),
                _operator_request_contract.OPERATION_SUPERSEDE: (
                    _operator_request_contract.supersede_arguments, storage.supersede,
                    "operator_request_supersede"),
            }
            validate, write, tool = parsers[operation]
            args = validate(arguments)
            try:
                result, replayed = self.backend.idempotent_write(
                    self.store, workspace_id=workspace_id, principal_id=principal_id, tool=tool,
                    key=args["idempotency_key"], request_digest=_request_digest(tool, args),
                    effect=lambda cur: write(cur, self.store, principal_id, workspace_id, args),
                    with_replay=True,
                )
            except _pg.IdempotencyConflict as exc:
                raise _operator_request_contract.RequestRefused("idempotency-conflict", str(exc)) from exc
            return {**result, "replayed": bool(replayed or result.get("replayed"))}
        except _operator_request_contract.RequestRefused as exc:
            raise ApplicationRejection(exc.code, str(exc), exc.http_status, details=exc.details) from exc

    # -- work.lease.* -----------------------------------------------------
    # agentops#2520 (E2b): the exclusive durable lease behind the Vuoro MCP
    # edge's coordinate bucket (vuoro:work.claim -> work:claim).  The lease
    # holder is the caller's run and its whole binding, resolved first
    # exactly as the record bucket resolves it.  This authority evaluates the
    # lease at every call and settles outcome reports itself (TS-1: the edge
    # never schedules, expires or retries).

    def _lease_refused(self, exc: Any) -> ApplicationRejection:
        status = {"lease-not-found": 404, "work-not-found": 404}.get(exc.code, 409)
        return ApplicationRejection(exc.code, str(exc), status, details=exc.details)

    def _claim_binding(self, context: InvocationContext) -> dict[str, Any]:
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        return {
            "principal_id": principal_id,
            "workspace_id": workspace_id,
            "client_id": client_id,
            "grant_id": grant_id,
        }

    def _claim_acquire_v2(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        return self._claim_acquire(arguments, context, declares_agent=True)

    def _claim_heartbeat_v2(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        return self._claim_heartbeat(arguments, context, declares_agent=True)

    def _claim_complete_v3(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        return self._claim_complete(
            arguments, context, current_basis="checkpoint" in arguments, declares_agent=True,
        )

    def _claim_acquire(self, arguments: dict[str, Any], context: InvocationContext,
                       *, declares_agent: bool = False) -> dict[str, Any]:
        agent = _declared_agent(arguments.get("agent")) if declares_agent else None
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        run_id = _required_text(arguments.get("run_id"), "run_id")
        if "ttl_seconds" in arguments:
            # Removed from the v1 input while v1 had no consumer
            # (agentops#2540): the TTL is the authority's, not the caller's.
            raise ApplicationRejection(
                "invalid-arguments",
                "ttl_seconds is not an argument: the authority sets the lease TTL "
                "and advertises heartbeat_interval_seconds on the lease",
                422,
            )
        ttl_seconds = _lease_ttl()
        key = _idempotency_key(arguments.get("idempotency_key"))
        self._require_owned_run(run_id, context)
        binding = self._claim_binding(context)
        actor = context.identity.actor
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        ran: dict[str, bool] = {}

        def effect(cur: Any, _request_digest: str) -> dict[str, Any]:
            ran["effect"] = True
            try:
                claimed = self.backend.acquire_lease(
                    self.store, work_item_id=item_id, run_id=run_id, claim_key=key,
                    ttl_seconds=ttl_seconds, actor=actor, cur=cur, **binding,
                )
            except _pg.LeaseRefused as exc:
                raise self._lease_refused(exc) from exc
            if declares_agent:
                self.backend.record_lease_agent(
                    self.store, cur, lease=claimed["lease"], actor=actor,
                    operation="acquire", agent=agent,
                )
            return {"repo_id": self.repo_id, **claimed}

        # The digest covers the item, the run and the grant binding:
        # the same key for another item, run or grant is a conflict, never a
        # resume of a different claim.
        result = self._idempotent_write(
            context, "claim_work", arguments, effect,
            digest_exclude=frozenset({"agent"} if declares_agent else ()),
            digest_binding={"client_id": binding["client_id"], "grant_id": binding["grant_id"]},
        )
        if ran.get("effect"):
            return result
        # A replay of a committed claim: re-evaluate it now rather than
        # repeating a stored answer that may no longer be true (the
        # restarted-worker resume path).
        try:
            resumed = self.backend.resume_lease(
                self.store, work_item_id=item_id, run_id=run_id, claim_key=key,
                actor=actor, **binding,
            )
        except _pg.LeaseRefused as exc:
            raise self._lease_refused(exc) from exc
        return {"repo_id": self.repo_id, **resumed}

    def _claim_heartbeat(self, arguments: dict[str, Any], context: InvocationContext,
                         *, declares_agent: bool = False) -> dict[str, Any]:
        agent = _declared_agent(arguments.get("agent")) if declares_agent else None
        lease_id = _required_text(arguments.get("lease_id"), "lease_id")
        run_id = _required_text(arguments.get("run_id"), "run_id")
        self._require_owned_run(run_id, context)
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        def declared(cur: Any, lease: dict[str, Any]) -> None:
            self.backend.record_lease_agent(
                self.store, cur, lease=lease, actor=context.identity.actor,
                operation="heartbeat", agent=agent, only_if_changed=True,
            )

        try:
            lease = self.backend.heartbeat_lease(
                self.store, lease_id=lease_id, run_id=run_id, **self._claim_binding(context),
                **({"after": declared} if agent is not None else {}),
            )
        except _pg.LeaseRefused as exc:
            raise self._lease_refused(exc) from exc
        return {"repo_id": self.repo_id, "lease": lease}

    def _lease_currentness(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        from . import pg, work_currentness
        _effect_arguments(arguments,frozenset({'run_id','lease_id','checkpoint'}))
        if 'work:read' not in (getattr(context.identity,'authorities',()) or ()):
            raise ApplicationRejection('authority-required','Currentness observation requires work:read',403)
        run_id, lease_id = arguments.get('run_id'), arguments.get('lease_id')
        if (not isinstance(run_id,str) or re.fullmatch(r'run_[0-9A-HJKMNP-TV-Z]{26}',run_id) is None
                or not isinstance(lease_id,str) or re.fullmatch(r'lease_[0-9A-HJKMNP-TV-Z]{26}',lease_id) is None):
            raise ApplicationRejection('invalid-arguments','Give an owned run and lease',422)
        checkpoint=arguments.get('checkpoint')
        try:
            _continuation_basis.validate(checkpoint,self.repo_id,checkpoint.get('item_id') if isinstance(checkpoint,dict) else None)
        except ValueError as exc:
            raise ApplicationRejection('invalid-arguments',str(exc),422) from exc
        if not callable(getattr(self.backend,'lease_currentness',None)):
            raise ApplicationRejection('unsupported-backend','Currentness observations require PostgreSQL',501)
        if (getattr(self.store,'remote_schema_version',None) or 0) < work_currentness.SCHEMA_VERSION:
            raise ApplicationRejection('owner-capability-unavailable','Currentness delegation requires schema31',503)
        principal,workspace=_identity_binding(context)
        client,grant=_grant_binding(context)
        delegated=self._delegated_context(context,work_currentness.OPERATION,run_id)
        try:
            result=self.backend.lease_currentness(self.store,run_id=run_id,lease_id=lease_id,
                checkpoint=checkpoint,principal_id=principal,workspace_id=workspace,client_id=client,grant_id=grant,
                delegated=delegated,authorities=set(getattr(context.identity,'authorities',()) or ()))
        except pg.RunNotFound as exc:
            raise ApplicationRejection('run-not-found','No owned run was found',404) from exc
        except pg.LeaseRefused as exc:
            raise self._lease_refused(exc) from exc
        except work_currentness.CurrentnessRefused as exc:
            raise ApplicationRejection(exc.code,str(exc),exc.http_status) from exc
        return {'repo_id':self.repo_id,'currentness':result}

    def _claim_complete_current(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        if "checkpoint" not in arguments:
            raise ApplicationRejection("invalid-arguments", "checkpoint is required", 422)
        return self._claim_complete(arguments, context, current_basis=True)

    def _claim_complete(self, arguments: dict[str, Any], context: InvocationContext,
                        *, current_basis: bool = False,
                        declares_agent: bool = False) -> dict[str, Any]:
        agent = _declared_agent(arguments.get("agent")) if declares_agent else None
        lease_id = _required_text(arguments.get("lease_id"), "lease_id")
        run_id = _required_text(arguments.get("run_id"), "run_id")
        checkpoint = arguments.get("checkpoint") if current_basis else None
        if current_basis:
            try:
                _continuation_basis.validate(checkpoint, self.repo_id, checkpoint.get("item_id") if isinstance(checkpoint, dict) else None)
            except ValueError as exc:
                raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        elif "checkpoint" in arguments:
            raise ApplicationRejection("invalid-arguments", "checkpoint requires report-outcome-v2", 422)
        outcome = arguments.get("outcome")
        if outcome not in ("succeeded", "failed"):
            raise ApplicationRejection(
                "invalid-arguments", "outcome must be 'succeeded' or 'failed'", 422
            )
        _idempotency_key(arguments.get("idempotency_key"))
        outcome_disposition, reason_ref = _outcome_parking(outcome, arguments)
        summary = _outcome_summary(arguments.get("summary"))
        payload = _outcome_payload(arguments.get("payload"))
        checks = _outcome_checks(arguments.get("checks"))
        self._require_owned_run(run_id, context)
        binding = self._claim_binding(context)
        actor = context.identity.actor
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        def effect(cur: Any, request_digest: str) -> dict[str, Any]:
            try:
                report = self.backend.complete_lease(
                    self.store, lease_id=lease_id, run_id=run_id,
                    idempotency_key=arguments["idempotency_key"],
                    request_digest=request_digest, outcome=outcome, summary=summary,
                    payload=payload, checks=checks, actor=actor, cur=cur,
                    outcome_disposition=outcome_disposition, reason_ref=reason_ref,
                    **({"checkpoint": checkpoint} if current_basis else {}),
                    **binding,
                )
            except _pg.LeaseRefused as exc:
                raise self._lease_refused(exc) from exc
            if declares_agent:
                self.backend.record_lease_agent(
                    self.store, cur, lease=report, actor=actor, operation="report", agent=agent,
                )
            return {
                "repo_id": self.repo_id,
                "report": report,
                "settled": report["disposition"] == "settled",
                "settlement_effect": (
                    "parked" if report.get("parked") else _SETTLEMENT_EFFECTS[report["disposition"]]
                ),
            }

        # One ledger tool for report-outcome-v1 and its deprecated alias
        # complete-v1: the operator-facing name is report_outcome.
        result = self._idempotent_write(
            context, "report_outcome_current" if current_basis else "report_outcome",
            {**arguments, "summary": summary, "payload": payload, "checks": checks},
            effect,
            digest_exclude=frozenset({"agent"} if declares_agent else ()),
            digest_binding={"client_id": binding["client_id"], "grant_id": binding["grant_id"]},
        )
        report = result["report"]
        if report["disposition"] == "rejected":
            # Committed first, refused second: the report stays on the item
            # as evidence (a replay of this key refuses the same way).
            detail = report.get("detail") or report["reason_code"]
            if report["reason_code"] == "work-blocked":
                # The kept report only counts blockers in other repositories.
                detail += self._readable_blockers(report["item_id"])
            raise ApplicationRejection(
                report["reason_code"],
                f"{detail}; the outcome was retained as evidence "
                f"(report {report['report_id']}) and nothing was settled",
                422 if report["reason_code"] == "verification-unsatisfied" else 409,
                details=report.get("details"),
            )
        return result

    def _outcome_review_queue(
        self, arguments: dict[str, Any], context: InvocationContext,
    ) -> dict[str, Any]:
        principal_id, workspace_id = self._browser_review_binding(context)
        from . import pg as _pg

        cursor = arguments.get("after_item_id")
        return _pg.list_pending_outcome_reviews(
            self.store, workspace_id=workspace_id, principal_id=principal_id,
            after_item_id=0 if cursor is None else _positive_int(cursor, "after_item_id"),
        )

    def _outcome_review(
        self, arguments: dict[str, Any], context: InvocationContext,
    ) -> dict[str, Any]:
        principal_id, workspace_id = self._browser_review_binding(context)
        from . import pg as _pg

        try:
            return _pg.review_outcome_snapshot(
                self.store, item_id=_positive_int(arguments.get("item_id"), "item_id"),
                workspace_id=workspace_id, principal_id=principal_id,
            )
        except _pg.LeaseRefused as exc:
            raise ApplicationRejection(exc.code, str(exc), 404) from exc

    def _work_archive_export(
        self, arguments: dict[str, Any], context: InvocationContext,
    ) -> dict[str, Any]:
        _, workspace_id = self._browser_review_binding(context)
        from . import work_archive

        try:
            return work_archive.export_repository(self.store, workspace_id=workspace_id)
        except work_archive.ArchiveLimitExceeded as exc:
            raise ApplicationRejection("archive-limit-exceeded", str(exc), 413) from exc

    def _work_archive_restore(
        self, arguments: dict[str, Any], context: InvocationContext,
    ) -> dict[str, Any]:
        workspace_id = self._archive_restore_workspace(context)
        from psycopg import DataError, IntegrityError
        from . import work_archive_restore

        def restore(cur, _digest):
            return work_archive_restore.restore_repository(
                self.store, arguments.get("archive"), workspace_id=workspace_id,
                actor=context.identity.actor,
            )

        try:
            return self._idempotent_write(context, "restore_work_archive", arguments, restore)
        except work_archive_restore.RestoreConflict as exc:
            raise ApplicationRejection("archive-restore-conflict", str(exc), 409) from exc
        except ValueError as exc:
            raise ApplicationRejection("archive-restore-invalid", str(exc), 422) from exc
        except (DataError, IntegrityError) as exc:
            raise ApplicationRejection(
                "archive-restore-invalid", "A source record violates the destination data contract", 422,
            ) from exc

    def _work_archive_restored_source(
        self, arguments: dict[str, Any], context: InvocationContext,
    ) -> dict[str, Any]:
        workspace_id = self._archive_restore_workspace(context)
        from . import work_archive_restore

        return {"history": work_archive_restore.read_restored_source(self.store, workspace_id=workspace_id)}

    def _archive_restore_workspace(self, context: InvocationContext) -> str:
        _, workspace_id = self._browser_review_binding(context)
        if (getattr(self.store, "remote_schema_version", None) or 0) < 35:
            raise ApplicationRejection(
                "owner-capability-unavailable", "Work archive restore requires schema 35", 503,
            )
        return workspace_id

    def _browser_review_binding(self, context: InvocationContext) -> tuple[str, str]:
        identity = context.identity
        if (
            getattr(identity, "browser_work_review", False) is not True
            or "work:review.accept" not in identity.authorities
        ):
            raise ApplicationRejection(
                "review-identity-required", "A browser reviewer is required", 403,
            )
        if (getattr(self.store, "remote_schema_version", None) or 0) < 29:
            raise ApplicationRejection(
                "owner-capability-unavailable", "Outcome review requires schema 29", 503,
            )
        return _identity_binding(context)

    def _outcome_accept(
        self, arguments: dict[str, Any], context: InvocationContext,
    ) -> dict[str, Any]:
        identity = context.identity
        principal_id, workspace_id = self._browser_review_binding(context)
        key = _idempotency_key(arguments.get("idempotency_key"))
        if context.idempotency_key != key:
            raise ApplicationRejection(
                "invalid-arguments", "Invocation and review idempotency keys must match", 422,
            )
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        report_id = _required_text(arguments.get("report_id"), "report_id")
        payload_digest = _required_text(arguments.get("payload_digest"), "payload_digest")
        release_digest = _required_text(arguments.get("release_digest"), "release_digest")
        rationale = _required_text(arguments.get("rationale"), "rationale")

        from . import pg as _pg

        try:
            return self._idempotent_write(
                context, "work.outcome.accept-v1", arguments,
                lambda cur, _digest: _pg.accept_reviewed_outcome(
                    cur, self.store, item_id=item_id, workspace_id=workspace_id,
                    principal_id=principal_id, actor=identity.actor, report_id=report_id,
                    payload_digest=payload_digest, release_digest=release_digest, rationale=rationale,
                ),
            )
        except _pg.LeaseRefused as exc:
            status = {"report-not-found": 404, "independent-review-required": 403}.get(exc.code, 409)
            raise ApplicationRejection(exc.code, str(exc), status) from exc

    def _outcome_verify(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        """Another principal's verdict on one exact report of a worker."""
        if _independent.AUTHORITY not in (getattr(context.identity, "authorities", ()) or ()):
            raise ApplicationRejection(
                "authority-required", f"a verdict requires {_independent.AUTHORITY}", 403,
            )
        if (getattr(self.store, "remote_schema_version", None) or 0) < 29:
            raise ApplicationRejection(
                "owner-capability-unavailable", "Independent checks require schema 29", 503,
            )
        fields = {"item_id", "report_id", "payload_digest", "release_digest", "run_id", "checks",
                  "rationale", "idempotency_key"}
        if set(arguments) != fields:
            raise ApplicationRejection(
                "invalid-arguments", "a verdict takes exactly: " + ", ".join(sorted(fields)), 422,
            )
        key = _idempotency_key(arguments["idempotency_key"])
        if context.idempotency_key != key:
            raise ApplicationRejection(
                "invalid-arguments", "Invocation and verdict idempotency keys must match", 422,
            )
        cited = arguments["checks"]
        if not isinstance(cited, list) or not cited or not all(
            isinstance(check, Mapping) and isinstance(check.get("evidence_item_id", ""), str)
            and len(check.get("evidence_item_id", "")) <= 200 for check in cited
        ):
            raise ApplicationRejection("invalid-arguments", "a verdict needs at least one check", 422)
        plain = _outcome_checks([
            {field: value for field, value in check.items() if field != "evidence_item_id"} for check in cited
        ])
        evidence = {check["name"]: check["evidence_item_id"] for check in cited if "evidence_item_id" in check}
        checks = [
            {**check, **({"evidence_item_id": evidence[check["name"]]} if check["name"] in evidence else {})}
            for check in plain
        ]
        call = {
            "item_id": _positive_int(arguments["item_id"], "item_id"), "checks": checks,
            **{field: _required_text(arguments[field], field)
               for field in ("report_id", "payload_digest", "release_digest", "run_id", "rationale")},
        }
        self._require_owned_run(call["run_id"], context)
        principal_id, workspace_id = _identity_binding(context)
        from . import pg as _pg

        try:
            return self._idempotent_write(
                context, _independent.OPERATION, arguments,
                lambda cur, _digest: _independent.verify(
                    cur, self.store, principal_id=principal_id, workspace_id=workspace_id,
                    actor=context.identity.actor, **call,
                ),
            )
        except _pg.LeaseRefused as exc:
            status = {
                "report-not-found": 404, "independent-verifier-required": 403,
                "verification-unsatisfied": 422, "evidence-missing": 422,
            }.get(exc.code, 409)
            raise ApplicationRejection(exc.code, str(exc), status) from exc

    def _claim_read(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        if self.backend.get_work_item(self.store, item_id) is None:
            raise ApplicationRejection("work-not-found", f"item #{item_id} not found", 404)
        return {"repo_id": self.repo_id, "item_id": item_id, **self.backend.claim_state(self.store, item_id)}

    def _parking_context(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        if getattr(context, "idempotency_key", None) is not None:
            raise ApplicationRejection("invalid-arguments", "parking context forbids an idempotency key", 422)
        if set(arguments) - {"item_id", "lease_id"} or "item_id" not in arguments:
            raise ApplicationRejection("invalid-arguments", "parking context requires item_id and optional lease_id", 422)
        if "work:read" not in (getattr(context.identity, "authorities", ()) or ()):
            raise ApplicationRejection("authority-required", "parking context requires work:read", 403)
        item_id = _positive_int(arguments["item_id"], "item_id")
        lease_id = arguments.get("lease_id")
        if "lease_id" in arguments and (not isinstance(lease_id, str) or not re.fullmatch(r"lease_[0-9A-HJKMNP-TV-Z]{26}", lease_id)):
            raise ApplicationRejection("invalid-arguments", "invalid lease_id", 422)
        if self.backend.get_work_item(self.store, item_id) is None:
            raise ApplicationRejection("work-not-found", f"item #{item_id} not found", 404)
        try:
            value = self.backend.parking_context(self.store, item_id, lease_id)
        except self.backend.LeaseRefused as exc:
            raise ApplicationRejection(exc.code, str(exc), 404 if exc.code == "lease-not-found" else 409) from exc
        return {"repo_id": self.repo_id, "item_id": item_id, **value}

    # -- work.effect.* ----------------------------------------------------
    # agentops#2541 (M2-1): the sprintctl-owned effect-intent lifecycle.  The
    # proposer and acceptor are always the authenticated principal; the digest
    # is the authority's computation; accept, reject and mark-applied are
    # compare-and-set on the (revision, digest) the caller names.  The
    # capability check is in invoke (_require_effect_authority).

    def _effect_refused(self, exc: Any) -> ApplicationRejection:
        status = {"effect-not-found": 404, "work-not-found": 404, "effect-attempt-not-found": 404}.get(exc.code, 409)
        return ApplicationRejection(exc.code, str(exc), status)

    def _effect_attempt_open(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        return self._effect_attempt_call(_attempt.OPERATION_OPEN, arguments, context)

    def _effect_attempt_redeem(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        return self._effect_attempt_call(_attempt.OPERATION_REDEEM, arguments, context)

    def _effect_attempt_seal_unused(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        return self._effect_attempt_call(_attempt.OPERATION_SEAL_UNUSED, arguments, context)

    def _effect_attempt_report(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        return self._effect_attempt_call(_attempt.OPERATION_REPORT, arguments, context)

    def _effect_attempt_get(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        return self._effect_attempt_call(_attempt.OPERATION_GET, arguments, context)

    def _effect_state(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        from . import pg
        if getattr(context, "idempotency_key", None) is not None:
            raise ApplicationRejection("invalid-arguments", "effect reads prohibit an idempotency key", 422)
        try:
            intent_id = _attempt.validate_arguments(_attempt.OPERATION_STATE, arguments)["intent_id"]
        except ValueError as exc:
            raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        _principal, workspace = _identity_binding(context)
        if not isinstance(self.store, pg.PgStore):
            raise ApplicationRejection("unsupported-backend", "effect states require the PostgreSQL owner", 501)
        try:
            effects = pg.effect_states_snapshot(self.store, intent_id, workspace_id=workspace)
        except pg.EffectRefused as exc:
            raise self._effect_refused(exc) from exc
        return {"repo_id": self.repo_id, "intent_id": intent_id, "effects": effects}

    def _effect_attempt_call(self, operation: str, arguments: dict[str, Any],
                             context: InvocationContext) -> dict[str, Any]:
        from . import effect_attempt_pg as storage
        from . import pg
        if getattr(context, "idempotency_key", None) is not None:
            raise ApplicationRejection("invalid-arguments", "attempt calls prohibit an outer envelope idempotency key", 422)
        try:
            arguments = _attempt.validate_arguments(operation, arguments)
        except ValueError as exc:
            raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        principal, workspace = _identity_binding(context)
        client, grant = _grant_binding(context)
        binding = {"principal_id": principal, "workspace_id": workspace, "client_id": client, "grant_id": grant}
        if operation == _attempt.OPERATION_GET:
            try:
                with pg.repeatable_read_snapshot(self.store) as snapshot:
                    with snapshot.conn.cursor() as cur:
                        cur.execute("SET LOCAL statement_timeout='5s'")
                        return {"repo_id": self.repo_id, **storage.get_in_transaction(
                            cur, snapshot, arguments["attempt_id"], binding)}
            except pg.EffectRefused as exc:
                raise self._effect_refused(exc) from exc

        request_digest = _request_digest(operation, {**arguments, **binding})

        def effect(cur: Any) -> dict[str, Any]:
            try:
                if operation == _attempt.OPERATION_OPEN:
                    result = storage.open_in_transaction(cur, self.store, arguments, binding, request_digest)
                elif operation == _attempt.OPERATION_REPORT:
                    result = storage.report_in_transaction(cur, self.store, arguments, binding)
                else:
                    result = storage.consume_in_transaction(cur, self.store, arguments, binding,
                                                            redeem=operation == _attempt.OPERATION_REDEEM)
            except pg.EffectRefused as exc:
                raise self._effect_refused(exc) from exc
            except ValueError as exc:
                raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
            return {"repo_id": self.repo_id, **result}

        try:
            result, replayed = self.backend.idempotent_write(
                self.store, workspace_id=workspace, principal_id=principal, tool=operation,
                key=arguments["idempotency_key"], request_digest=request_digest,
                effect=effect, with_replay=True,
            )
        except pg.IdempotencyConflict as exc:
            raise ApplicationRejection(exc.code, str(exc), 409) from exc
        # A recorded refusal is committed first; a retry of its key gets it again.
        if "refusal" in result:
            raise ApplicationRejection(result["refusal"]["code"], result["refusal"]["message"], 409)
        # The committed ledger contains only immutable historical facts.
        # Delivery permission is computed here, after commit, on every reply.
        response = {**result, "delivery": "replay" if replayed else "fresh"}
        if operation == _attempt.OPERATION_REDEEM:
            response["dispatch_permitted"] = not replayed
        return response

    def _effect_intent_result(self, intent: dict[str, Any]) -> dict[str, Any]:
        return {"repo_id": self.repo_id, "intent": intent}

    def _effect_propose(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        return self._effect_propose_impl(arguments, context, bound=False)

    def _effect_propose_bound(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        return self._effect_propose_impl(arguments, context, bound=True)

    def _effect_propose_impl(
        self, arguments: dict[str, Any], context: InvocationContext, *, bound: bool,
    ) -> dict[str, Any]:
        allowed = _EFFECT_PROPOSE_ARGUMENTS | {"causal_basis"} if bound else _EFFECT_PROPOSE_ARGUMENTS
        _effect_arguments(arguments, allowed)
        causal_basis = None
        if bound:
            from .effect_causal import validate_basis
            try:
                causal_basis = validate_basis(arguments.get("causal_basis"))
            except ValueError as exc:
                raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        run_id = _required_text(arguments.get("run_id"), "run_id")
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        repository = _effect_text(arguments.get("repository"), "repository", _effect.MAX_REPOSITORY)
        base_commit = arguments.get("base_commit")
        if not isinstance(base_commit, str) or not _EFFECT_COMMIT_RE.fullmatch(base_commit):
            raise ApplicationRejection(
                "invalid-arguments",
                "base_commit must be a 40 or 64 character lowercase hexadecimal commit id",
                422,
            )
        title = _effect_text(arguments.get("title"), "title", _effect.MAX_TITLE)
        rationale = _effect_text(arguments.get("rationale"), "rationale", _effect.MAX_RATIONALE)
        unified_diff = _effect_text(
            arguments.get("unified_diff"), "unified_diff", _effect.MAX_UNIFIED_DIFF
        )
        _idempotency_key(arguments.get("idempotency_key"))
        # The run is the caller's own, resolved first as the record bucket
        # resolves it: one code for an unknown run and for someone else's.
        owned_run = self._require_owned_run(run_id, context)
        principal_id, workspace_id = _identity_binding(context)
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        run_binding = {"repo_id": self.repo_id, **{name: owned_run[name] for name in (
            "run_id", "principal_id", "workspace_id", "client_id", "grant_id"
        )}}

        def effect(cur: Any, request_digest: str) -> dict[str, Any]:
            admission = None
            try:
                if bound:
                    admission = _pg.effect_causal_admission_in_transaction(
                        cur, self.store, work_item_id=item_id, run_binding=run_binding,
                        causal_basis=causal_basis,
                    )
                intent = self.backend.propose_effect_intent(
                    self.store, run_id=run_id, work_item_id=item_id,
                    principal_id=principal_id, workspace_id=workspace_id,
                    idempotency_key=arguments["idempotency_key"],
                    request_digest=request_digest, repository=repository,
                    base_commit=base_commit, title=title, rationale=rationale,
                    unified_diff=unified_diff, cur=cur,
                )
            except _pg.EffectRefused as exc:
                raise self._effect_refused(exc) from exc
            result = self._effect_intent_result(intent)
            if bound:
                result["admission"] = admission
            return result

        # One shared ledger namespace serializes legacy/bound key collisions
        # before item locks. The fixed domain plus full arguments prevents a
        # bound request from adopting an unguarded legacy proposal.
        binding = {"proposal_operation": _effect.OPERATION_BOUND_PROPOSE,
                   "client_id": run_binding["client_id"],
                   "grant_id": run_binding["grant_id"]} if bound else None
        result = self._idempotent_write(
            context, "propose_effect", arguments, effect, digest_binding=binding,
        )
        # A replay answers with the intent as it is now, not as it was when
        # first proposed: a retry after a lost response must not report an
        # accepted intent as still waiting.
        current = self.backend.get_effect_intent(self.store, result["intent"]["intent_id"])
        response = self._effect_intent_result(current if current is not None else result["intent"])
        if bound:
            response["admission"] = result["admission"]
        return response

    def _effect_get(self, arguments: dict[str, Any], _context: InvocationContext) -> dict[str, Any]:
        _effect_arguments(arguments, frozenset({"intent_id"}))
        intent_id = _effect_intent_id(arguments)
        intent = self.backend.get_effect_intent(self.store, intent_id)
        if intent is None:
            raise ApplicationRejection(
                "effect-not-found", f"effect intent {intent_id!r} not found", 404
            )
        return self._effect_intent_result(intent)

    def _read_effect_basis_v2(self, arguments, context):
        return self._read_effect_basis(arguments, context, version=2)

    def _read_effect_basis(self, arguments, context, *, version=1):
        from . import effect_basis
        from .effect_intent_export import ExportRefused

        _effect_arguments(arguments, frozenset({"intent_id", "intent_revision"}))
        intent_id = _effect_text(arguments.get("intent_id"), "intent_id", 200)
        revision = arguments.get("intent_revision")
        if type(revision) is not int or not 1 <= revision <= effect_basis.MAX_SAFE_INTEGER:
            raise ApplicationRejection("invalid-arguments", "an exact positive intent revision is required", 422)
        if "work:read" not in (getattr(context.identity, "authorities", ()) or ()):
            raise ApplicationRejection("authority-required", "effect basis requires work:read", 403)
        _principal, workspace_id = _identity_binding(context)
        if not callable(getattr(self.backend, "repeatable_read_snapshot", None)) or not callable(
            getattr(self.backend, "effect_proposal_release_basis", None)
        ):
            raise ApplicationRejection("unsupported-backend", "effect basis requires the PostgreSQL owner", 501)
        try:
            return effect_basis.read_basis(self.backend, self.store, intent_id, revision, workspace_id,
                                           version=version)
        except ExportRefused as exc:
            raise ApplicationRejection(exc.code, "the bounded effect basis is unavailable", 409) from None

    def _export_effect_proposal_v3(self, arguments, context):
        return self._export_effect_proposal(arguments, context, version=3)

    def _export_effect_proposal_v4(self, arguments, context):
        return self._export_effect_proposal(arguments, context, version=4)

    def _export_effect_proposal(
        self, arguments: dict[str, Any], context: InvocationContext, *, version: int = 2
    ) -> dict[str, Any]:
        from . import effect_intent_export as export

        _effect_arguments(arguments, frozenset({"intent_id", "intent_revision"}))
        intent_id = _effect_intent_id(arguments)
        revision = arguments.get("intent_revision")
        if type(revision) is not int or not 1 <= revision <= export.MAX_SAFE_INTEGER:
            raise ApplicationRejection("invalid-arguments", "an exact positive intent revision is required", 422)
        if "work:read" not in (getattr(context.identity, "authorities", ()) or ()):
            raise ApplicationRejection("authority-required", "proposal export requires work:read", 403)
        _principal, workspace_id = _identity_binding(context)
        if not callable(getattr(self.backend, "repeatable_read_snapshot", None)) or not callable(
            getattr(self.backend, "effect_proposal_release_basis", None)
        ):
            raise ApplicationRejection("unsupported-backend", "proposal exports require the PostgreSQL owner", 501)
        try:
            return export.export_proposal(self.backend, self.store, intent_id, revision, workspace_id, version=version)
        except export.ExportRefused as exc:
            raise ApplicationRejection(exc.code, "the bounded proposal export is unavailable", 409) from None

    def _read_effect_acceptance_snapshot(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """Read bounded acceptance facts at one PostgreSQL snapshot point."""
        allowed = frozenset({"intent_id", "revision", "canonical_intent_digest",
                             "artifact_sha256", "verification_ref"})
        _effect_arguments(arguments, allowed)
        intent_id = _effect_intent_id(arguments)
        revision = arguments.get("revision")
        digest = arguments.get("canonical_intent_digest")
        artifact_sha256 = arguments.get("artifact_sha256")
        if (type(revision) is not int or revision < 1
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or not isinstance(artifact_sha256, str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", artifact_sha256)):
            raise ApplicationRejection("invalid-arguments", "give an exact effect revision and artifact digest", 422)
        authorities = set(getattr(context.identity, "authorities", ()) or ())
        if "work:read" not in authorities:
            raise ApplicationRejection("authority-required", "acceptance snapshot requires work:read", 403)
        verification_ref = arguments.get("verification_ref")
        if verification_ref is not None:
            if (type(verification_ref) is not dict or set(verification_ref) != {"run_id", "item_id"}
                    or not isinstance(verification_ref["run_id"], str)
                    or not 1 <= len(verification_ref["run_id"]) <= 128
                    or not verification_ref["run_id"].isprintable()
                    or not isinstance(verification_ref["item_id"], str)
                    or not 1 <= len(verification_ref["item_id"]) <= 128):
                raise ApplicationRejection("invalid-arguments", "verification_ref must name one run and evidence item", 422)
        snapshot = getattr(self.backend, "repeatable_read_snapshot", None)
        if not callable(snapshot) or not callable(getattr(self.backend, "get_effect_verification_receipt", None)):
            raise ApplicationRejection(
                "unsupported-backend", "acceptance snapshots require the PostgreSQL owner", 501
            )
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        deferred_rejections: list[tuple[str, str, int, Any]] = []
        with snapshot(self.store) as owner_store, _capture_application_rejection(deferred_rejections):
            intent = self.backend.get_effect_intent(owner_store, intent_id)
            if intent is None:
                raise ApplicationRejection("effect-not-found", "no authorized owner effect was found", 404)
            exact = (intent["revision"] == revision
                     and intent["canonical_intent_digest"] == digest
                     and _effect.canonical_intent_digest(intent) == intent["canonical_intent_digest"])
            artifact = _effect_verification.artifact_digest(intent["unified_diff"])
            item_result = self.backend.get_work_item_with_edit_revision(owner_store, int(intent["item_id"]))
            if item_result is None:
                raise ApplicationRejection("item-not-found", "no authorized owner item was found", 404)
            item, edit_revision = item_result
            release = self.backend.current_release(owner_store, int(intent["item_id"]))
            fact_reader = getattr(self.backend, "owner_read_facts", None)
            if not callable(fact_reader):
                raise ApplicationRejection("unsupported-backend", "bounded owner reads require PostgreSQL", 501)
            owner_facts_page = fact_reader(owner_store, int(intent["item_id"]), limit=64)
            decisions = owner_facts_page["decisions"]
            decision_count = owner_facts_page["decision_count"]
            decision_digest = (_owner_read_digest([{
                "id": row["id"], "kind": row["kind"],
                "release_digest": row.get("release_digest"),
                "evidence_digests": row.get("evidence_digests", []),
            } for row in decisions]) if owner_facts_page["decisions_complete"] else None)
            reference_facts = [{"id": row["id"], "ref_type": row["ref_type"],
                                "url": row["url"], "label": row.get("label", "")}
                               for row in owner_facts_page["references"]]
            reference_digest_facts = owner_facts_page["reference_digest_facts"]
            reference_digest = (_owner_read_digest([{
                "id": row["id"], "ref_type": row["ref_type"],
                "url": row["url"], "label": row.get("label", ""),
            } for row in reference_digest_facts])
                if owner_facts_page["references_complete"] else None)
            expected_revisions = None
            obligations: list[str] = []
            if release is not None:
                contract = _releases.read_acceptance_contract(release["acceptance_contract"])
                expected_revisions = contract.get("effect_check_revisions")
                obligations = list(contract.get("evidence_obligations") or [])
            receipt_status = "not-supplied"
            receipt_comparison = "unknown"
            revision_comparison = "unknown"
            evidence_digest = None
            if verification_ref is not None:
                if "work:evidence" not in authorities:
                    receipt_status = "unknown-no-evidence-authority"
                else:
                    receipt = self.backend.get_effect_verification_receipt(
                        owner_store, verification_ref, principal_id=principal_id,
                        workspace_id=workspace_id, client_id=client_id, grant_id=grant_id,
                    )
                    receipt_status = "not-found" if receipt is None else "owner-record-observed"
                    if receipt is not None:
                        evidence_digest = receipt.get("digest")
                        if release is not None and intent.get("release_digest") == release["release_digest"]:
                            try:
                                _effect_verification.validate_receipt(
                                    receipt, intent, release["release_digest"], expected_revisions
                                )
                            except _effect_verification.CheckRevisionMismatch:
                                receipt_comparison = "mismatch"
                                if expected_revisions is not None:
                                    revision_comparison = "mismatch"
                            except ValueError:
                                receipt_comparison = "mismatch"
                            else:
                                receipt_comparison = "matches"
                                if expected_revisions is not None:
                                    revision_comparison = "matches"
                        else:
                            receipt_comparison = "mismatch"
            decision_facts = [{
                "id": row["id"], "kind": row["kind"],
                "release_digest": row.get("release_digest"),
                "evidence_digests": row.get("evidence_digests", []),
            } for row in decisions]
            current_item = {"item_id": int(intent["item_id"]), "status": item["status"],
                             "work_edit_revision": edit_revision,
                             "status_revision": self.backend.item_status_revision(item)}
            current_release = None if release is None else {
                "release_digest": release["release_digest"],
                "item_revision": release["item_revision"],
                "effect_verification_required": bool(
                    contract.get("effect_verification_required", False) or expected_revisions
                ),
                "effect_check_revisions": expected_revisions,
                "revision_currentness": "unknown" if expected_revisions is None else revision_comparison,
            }
            owner_facts = {
                "repo_id": self.repo_id, "intent_id": intent_id,
                "intent_revision": intent["revision"],
                "canonical_intent_digest": intent["canonical_intent_digest"],
                "artifact_sha256": artifact,
                "current_item": current_item,
                "current_release": current_release,
                "current_decision_digest": decision_digest,
                "current_reference_set_digest": reference_digest,
                "decision_count": decision_count,
                "decision_max_id": owner_facts_page["decision_max_id"],
                "reference_count": owner_facts_page["reference_count"],
                "reference_max_id": owner_facts_page["reference_max_id"],
            }
            return {"repo_id": self.repo_id, "snapshot": {
                "schema": "sprintctl-effect-acceptance-snapshot/v1",
                "snapshot_digest": _owner_read_digest(owner_facts),
                "authorizes_acceptance": False,
                "requested_basis_matches": exact,
                "artifact_digest_matches": artifact == artifact_sha256,
                "intent": {"intent_id": intent_id, "revision": intent["revision"],
                           "canonical_intent_digest": intent["canonical_intent_digest"],
                           "state": intent["state"], "item_id": int(intent["item_id"]),
                           "release_digest": intent.get("release_digest"),
                           "artifact_sha256": artifact},
                "current_item": current_item,
                "current_release": current_release,
                "decision_facts": decision_facts[-20:],
                "decision_count": decision_count,
                "decision_digest": decision_digest,
                "decision_facts_complete": decision_count <= 20,
                "reference_count": owner_facts_page["reference_count"],
                "reference_set_digest": reference_digest,
                "reference_facts_complete": owner_facts_page["references_complete"],
                "evidence_obligations": [{
                    "label": label[:200], "label_truncated": len(label) > 200,
                    "label_sha256": _owner_text_digest(label), "mapping": "unknown",
                } for label in obligations[:64]],
                "evidence_obligation_count": len(obligations),
                "evidence_obligations_complete": len(obligations) <= 64,
                "receipt": {"status": receipt_status,
                            "comparison": receipt_comparison,
                            "evidence_digest": evidence_digest,
                            "check_revision_comparison": revision_comparison},
                "lease_settlement": "unknown",
            }}
        if deferred_rejections:
            raise ApplicationRejection(*deferred_rejections[0])

    def _read_run_continuation_delta(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """Compare a caller checkpoint with bounded current owner facts."""
        allowed = frozenset({"run_id", "item_id", "checkpoint", "limit", "cursor",
                             "after_note_id", "after_chain_seq"})
        _effect_arguments(arguments, allowed)
        run_id = arguments.get("run_id")
        item_id = arguments.get("item_id")
        limit = arguments.get("limit", 32)
        if (not isinstance(run_id, str) or re.fullmatch(r"run_[0-9A-HJKMNP-TV-Z]{26}", run_id) is None
                or type(item_id) is not int or item_id < 1
                or type(limit) is not int or not 1 <= limit <= 64):
            raise ApplicationRejection("invalid-arguments", "give an owned run, explicit item id and limit 1 to 64", 422)
        after_note_id = arguments.get("after_note_id")
        after_chain_seq = arguments.get("after_chain_seq")
        for name, value in (("after_note_id", after_note_id), ("after_chain_seq", after_chain_seq)):
            if value is not None and (type(value) is not int or value < 0):
                raise ApplicationRejection("invalid-arguments", f"{name} must be a non-negative integer", 422)
        checkpoint = arguments.get("checkpoint")
        if checkpoint is not None:
            try:
                _continuation_basis.validate(checkpoint, self.repo_id, item_id)
            except ValueError as exc:
                raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        checkpoint_digest = _owner_read_digest(checkpoint)
        cursor = arguments.get("cursor")
        if cursor is not None:
            if (type(cursor) is not dict
                    or set(cursor) != {"expected_snapshot_digest", "checkpoint_digest", "last_reference_id"}
                    or not isinstance(cursor.get("expected_snapshot_digest"), str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", cursor["expected_snapshot_digest"])
                    or not isinstance(cursor.get("checkpoint_digest"), str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", cursor["checkpoint_digest"])
                    or type(cursor.get("last_reference_id")) is not int
                    or cursor["last_reference_id"] < 1
                    or cursor["checkpoint_digest"] != checkpoint_digest):
                raise ApplicationRejection("invalid-arguments", "cursor is malformed or bound to another checkpoint", 422)
        snapshot = getattr(self.backend, "repeatable_read_snapshot", None)
        if not callable(snapshot) or not callable(getattr(self.backend, "predecessor_context", None)):
            raise ApplicationRejection("unsupported-backend", "continuation delta requires PostgreSQL owner state", 501)
        principal_id, workspace_id = _identity_binding(context)
        client_id, grant_id = _grant_binding(context)
        from . import pg as _pg
        deferred_rejections: list[tuple[str, str, int, Any]] = []
        with snapshot(self.store) as owner_store, _capture_application_rejection(deferred_rejections):
            try:
                owned_run = self.backend.resolve_run(
                    owner_store, run_id, principal_id=principal_id, workspace_id=workspace_id,
                    client_id=client_id, grant_id=grant_id,
                )
            except Exception as exc:
                from . import pg as _pg
                if isinstance(exc, _pg.RunNotFound):
                    raise ApplicationRejection("run-not-found", "no run belongs to the current caller", 404) from exc
                raise
            item_result = self.backend.get_work_item_with_edit_revision(owner_store, item_id)
            if item_result is None:
                raise ApplicationRejection("item-not-found", "no authorized owner item was found", 404)
            item, edit_revision = item_result
            status_revision = self.backend.item_status_revision(item)
            release = self.backend.current_release(owner_store, item_id)
            fact_reader = getattr(self.backend, "owner_read_facts", None)
            if not callable(fact_reader):
                raise ApplicationRejection("unsupported-backend", "bounded owner reads require PostgreSQL", 501)
            last_reference_id = cursor["last_reference_id"] if cursor is not None else 0
            owner_facts_page = fact_reader(
                owner_store, item_id, limit=limit, after_reference_id=last_reference_id
            )
            decisions = owner_facts_page["decisions"]
            decision_count = owner_facts_page["decision_count"]
            decision_facts = _continuation_basis.decision_facts(owner_facts_page)
            reference_facts = [{"id": row["id"], "ref_type": row["ref_type"],
                                "url": row["url"], "label": row.get("label", "")}
                               for row in owner_facts_page["references"]]
            current = _continuation_basis.project(
                self.repo_id, item_id, edit_revision, status_revision, release, owner_facts_page
            )
            release_digest = current["current_release_digest"]
            checkpoint_reader = getattr(self.backend, "current_unacked_source_checkpoint", None)
            if not callable(checkpoint_reader):
                raise ApplicationRejection("unsupported-backend", "source checkpoint reads require PostgreSQL", 501)
            source_checkpoint = checkpoint_reader(owner_store, item_id)
            if source_checkpoint is not None:
                raw_checkpoint_release = source_checkpoint.get("release_digest")
                source_checkpoint["release_digest"] = (
                    raw_checkpoint_release if isinstance(raw_checkpoint_release, str)
                    and re.fullmatch(r"[0-9a-f]{64}", raw_checkpoint_release) else None
                )
            title = item.get("title") if isinstance(item.get("title"), str) else ""
            description = item.get("description") if isinstance(item.get("description"), str) else ""
            snapshot_facts = {**current, "status": item["status"], "run_id": owned_run["run_id"],
                              "title": title,
                              "description_sha256": _owner_text_digest(item.get("description") or ""),
                              "source_checkpoint": source_checkpoint,
                              "predecessor_run_id": owned_run.get("predecessor_run_id"),
                              "decision_count": decision_count,
                              "decision_max_id": owner_facts_page["decision_max_id"],
                              "reference_count": owner_facts_page["reference_count"],
                              "reference_max_id": owner_facts_page["reference_max_id"]}
            snapshot_digest = _owner_read_digest(snapshot_facts)
            if cursor is not None and cursor["expected_snapshot_digest"] != snapshot_digest:
                raise ApplicationRejection("stale-cursor", "owner facts changed between reference pages", 409)
            comparison = {key: "unknown" if checkpoint is None or current[key] is None else
                          "unchanged" if checkpoint[key] == current[key] else "changed"
                          for key in ("work_edit_revision", "status_revision", "current_release_digest",
                                      "current_decision_digest", "current_reference_set_digest")}
            selected = owner_facts_page["references"]
            has_more = owner_facts_page["reference_page_has_more"]
            next_cursor = None
            if has_more and selected:
                next_cursor = {"expected_snapshot_digest": snapshot_digest,
                               "checkpoint_digest": checkpoint_digest,
                               "last_reference_id": int(selected[-1]["id"])}
            try:
                predecessor = self.backend.predecessor_context(
                    owner_store, run_id, limit=limit, after_note_id=after_note_id,
                    after_chain_seq=after_chain_seq, _repeatable_snapshot=False,
                )
            except _pg.PredecessorContextEntryExceedsByteBudget as exc:
                raise ApplicationRejection(exc.code, str(exc), 413) from exc
            predecessor_notes = [{"note_id": row["note_id"], "created_at": row["created_at"]}
                                 for row in predecessor["session_notes"]]
            predecessor_evidence = [{"item_id": row["item_id"], "chain_seq": row["chain_seq"],
                                     "digest": row["digest"], "kind": row["kind"]}
                                    for row in predecessor["evidence"]]
            return {"repo_id": self.repo_id, "delta": {
                "schema": "sprintctl-work-continuation-delta/v1",
                "snapshot_digest": snapshot_digest,
                "authorizes_action": False,
                "authorization_scope": {"repo_id": self.repo_id, "run_id": owned_run["run_id"],
                                        "run_owned": True},
                "work": {"item_id": item_id, "status": item["status"],
                         "work_edit_revision": edit_revision, "status_revision": status_revision,
                         "title": title[:200], "title_truncated": len(title) > 200,
                         "description_excerpt": description[:500],
                         "description_truncated": len(description) > 500,
                         "description_sha256": _owner_text_digest(description)},
                "current": current,
                "comparison": comparison,
                "reference_page": [{
                    "reference_id": int(row["id"]), "ref_type": row["ref_type"],
                    "url": row["url"][:2048], "url_truncated": len(row["url"]) > 2048,
                    "url_is_complete": len(row["url"]) <= 2048,
                    "url_sha256": _owner_text_digest(row["url"]),
                    "label": row.get("label", "")[:200],
                    "label_truncated": len(row.get("label", "")) > 200,
                    "label_sha256": _owner_text_digest(row.get("label", "")),
                } for row in selected],
                "reference_page_complete": not has_more,
                "next_reference_cursor": next_cursor,
                "reference_git_correspondence": "unknown",
                "reference_digest_domain": "owner-reference-records/v1",
                "source_bytes": "unknown",
                "external_missing_content": "unknown",
                "source_checkpoint": source_checkpoint,
                "decision_page": decision_facts[-limit:],
                "decision_count": decision_count,
                "decision_page_complete": decision_count <= limit,
                "latest_decision": None if owner_facts_page["latest_decision"] is None else {
                    "id": owner_facts_page["latest_decision"]["id"],
                    "kind": owner_facts_page["latest_decision"]["kind"],
                    "release_digest": owner_facts_page["latest_decision"].get("release_digest"),
                    "evidence_digests": owner_facts_page["latest_decision"].get("evidence_digests", []),
                },
                "latest_decision_id": (None if owner_facts_page["latest_decision"] is None
                                        else owner_facts_page["latest_decision"]["id"]),
                "current_release": None if release is None else {
                    "release_digest": release_digest, "item_revision": release["item_revision"]},
                "predecessor_run_id": predecessor["predecessor_run_id"],
                "predecessor_notes": predecessor_notes,
                "predecessor_evidence": predecessor_evidence,
                "next_after_note_id": predecessor["next_after_note_id"],
                "next_after_chain_seq": predecessor["next_after_chain_seq"],
            }}
        if deferred_rejections:
            raise ApplicationRejection(*deferred_rejections[0])

    def _effect_preview(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        _effect_arguments(arguments, frozenset({"intent_id", "disclose_paths"}))
        disclose = arguments.get("disclose_paths", False)
        if not isinstance(disclose, bool):
            raise ApplicationRejection("invalid-arguments", "disclose_paths must be boolean", 422)
        # The same repository-scoped read and GET authority as the existing
        # full-content read. Public transports must retain their own run gate.
        intent = self._effect_get({"intent_id": _effect_intent_id(arguments)}, context)["intent"]
        candidates = None
        complete = False
        authorities = getattr(context.identity, "authorities", ()) or ()
        if _effect.AUTHORITY_LIST_PROPOSED in authorities:
            candidates = self.backend.list_proposed_effect_intents(
                self.store, item_id=intent["item_id"], limit=_effect.LIST_DEFAULT_LIMIT,
            )
            # A full page cannot establish that there are no more candidates.
            complete = len(candidates) < _effect.LIST_DEFAULT_LIMIT
        try:
            preview = _preview.preview_intent(intent, disclose_paths=disclose,
                                              duplicate_candidates=candidates,
                                              candidates_complete=complete)
        except _preview.PreviewBindingError as exc:
            raise ApplicationRejection("effect-digest-mismatch", str(exc), 409) from None
        return {"repo_id": self.repo_id, "preview": preview}

    def _effect_list_proposed(
        self, arguments: dict[str, Any], _context: InvocationContext, *, state: str = "proposed"
    ) -> dict[str, Any]:
        _effect_arguments(arguments, frozenset({"item_id", "limit"}))
        item_id = _optional_positive_int(arguments.get("item_id"), "item_id")
        limit = _positive_int(
            arguments.get("limit", _effect.LIST_DEFAULT_LIMIT), "limit"
        )
        if limit > _effect.LIST_MAX_LIMIT:
            raise ApplicationRejection(
                "invalid-arguments", f"limit must be at most {_effect.LIST_MAX_LIMIT}", 422
            )
        return {
            "repo_id": self.repo_id,
            "intents": self.backend.list_proposed_effect_intents(
                self.store, item_id=item_id, limit=limit, state=state
            ),
        }

    def _effect_list_accepted(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        return self._effect_list_proposed(arguments, context, state="accepted")

    def _effect_accept(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        _effect_arguments(arguments, frozenset({"intent_id", "revision", "canonical_intent_digest", "verification_ref"}))
        intent_id, revision, digest = _effect_binding(arguments)
        acceptor, _workspace = _identity_binding(context)
        verification_ref = arguments.get("verification_ref")
        if verification_ref is not None:
            if (not isinstance(verification_ref, dict) or set(verification_ref) != {"run_id", "item_id"}
                    or any(not isinstance(v, str) or not v for v in verification_ref.values())):
                raise ApplicationRejection("invalid-arguments", "verification_ref must name one native run/item", 422)
        client, grant = _grant_binding(context)
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        try:
            intent = self.backend.accept_effect_intent(
                self.store, intent_id, revision=revision, canonical_intent_digest=digest,
                acceptor_principal=acceptor, verification_ref=verification_ref,
                verification_identity=(acceptor, _workspace, client, grant),
            )
        except _pg.EffectRefused as exc:
            raise self._effect_refused(exc) from exc
        return self._effect_intent_result(intent)

    def _effect_reject(self, arguments: dict[str, Any], context: InvocationContext) -> dict[str, Any]:
        _effect_arguments(
            arguments, frozenset({"intent_id", "revision", "canonical_intent_digest", "reason"})
        )
        intent_id, revision, digest = _effect_binding(arguments)
        reason = _effect_text(arguments.get("reason"), "reason", _effect.MAX_REASON)
        rejector, _workspace = _identity_binding(context)
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        try:
            intent = self.backend.reject_effect_intent(
                self.store, intent_id, revision=revision, canonical_intent_digest=digest,
                rejector_principal=rejector, reason=reason,
            )
        except _pg.EffectRefused as exc:
            raise self._effect_refused(exc) from exc
        return self._effect_intent_result(intent)

    def _effect_mark_applied(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        _effect_arguments(
            arguments,
            frozenset({"intent_id", "revision", "canonical_intent_digest", "commit_sha", "pr_url"}),
        )
        intent_id, revision, digest = _effect_binding(arguments)
        commit_sha = arguments.get("commit_sha")
        if not isinstance(commit_sha, str) or not _EFFECT_COMMIT_RE.fullmatch(commit_sha):
            raise ApplicationRejection(
                "invalid-arguments",
                "commit_sha must be a 40 or 64 character lowercase hexadecimal commit id",
                422,
            )
        pr_url = arguments.get("pr_url")
        if (
            not isinstance(pr_url, str) or len(pr_url) > _effect.MAX_PR_URL
            or not _EFFECT_PR_URL_RE.fullmatch(pr_url) or not _json_text_ok(pr_url)
        ):
            raise ApplicationRejection(
                "invalid-arguments", "pr_url must be an http(s) URL", 422
            )
        applier, _workspace = _identity_binding(context)
        from . import pg as _pg  # Lazy: standalone SQLite needs no psycopg.

        try:
            intent = self.backend.mark_effect_intent_applied(
                self.store, intent_id, revision=revision, canonical_intent_digest=digest,
                applier_principal=applier, commit_sha=commit_sha, pr_url=pr_url,
            )
        except _pg.EffectRefused as exc:
            raise self._effect_refused(exc) from exc
        return self._effect_intent_result(intent)


    def _read_next_work_explain(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """Return the complete, server-assembled next-work explain contract.

        This is intentionally one authority operation.  A served CLI must not
        reproduce this aggregate by opening a local store or by making a
        sequence of independently-versioned read calls.
        """
        sprint = self._resolve_sprint(arguments.get("sprint_id"))
        return self.explain_next_work(sprint, identity=context.identity)

    def explain_next_work(self, sprint: dict[str, Any], *, identity: Any) -> dict[str, Any]:
        return _next_work_explain_contract(
            self.backend, self.store, sprint, repo_id=self.repo_id,
            now=datetime.now(timezone.utc),
            authorities=getattr(identity, "authorities", None),
        )

    def next_work(
        self, sprint_id: Any = None, *, prefer_backlog: bool = False, identity: Any = None
    ) -> dict[str, Any]:
        sprint = self._resolve_sprint(sprint_id, prefer_backlog=prefer_backlog)
        authorities = getattr(identity, "authorities", None)
        ready = _dispatchcore.assess(
            self.backend, self.store, self.backend.get_ready_items(self.store, sprint["id"]),
            authorities=authorities,
        )
        graph_ready = bool(ready)
        shown = ("id", "title", "unresolved_remote_blockers", *_dispatchcore.ASSESSMENT_FIELDS)
        remote = [
            {key: row[key] for key in shown}
            for row in _dispatchcore.assess(
                self.backend, self.store,
                [
                    row for row in _dependency_waiting_items(self.backend, self.store, sprint["id"])
                    if "unresolved_remote_blockers" in row
                ],
                authorities=authorities,
            )
        ]
        return {
            **({"waiting_on_other_repositories": remote} if remote else {}),
            "repo_id": self.repo_id,
            "sprint": sprint,
            "ready_items": ready,
            # Graph suggestions lack the intent, operation, authority and
            # evidence context needed to establish dispatch admissibility.
            # A known empty graph still establishes no ready candidate.
            "graph_ready": graph_ready,
            "dispatch_admissible": "unknown" if graph_ready else "inadmissible",
            "dispatch_reason": "dispatch-context-required" if graph_ready else "no-ready-items",
        }

    def _read_records(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        after, limit = _pagination(arguments)
        records = self.list_records(after, limit)
        # A ledger page may legitimately omit historic rows while the served
        # authority still retains sequence-admission cursors.  Expose those
        # cursors as read-only recovery evidence; never infer or mutate them
        # from a client-side outbox.
        stream_high_water: dict[str, int] = {}
        try:
            from . import pg

            if hasattr(self.store, "conn") and hasattr(self.store, "repo_id"):
                stream_high_water = pg.list_ingest_stream_high_water(self.store)
        except (AttributeError, TypeError):
            # Local/test application compositions have no PostgreSQL ingest
            # stream table.  Their existing records-only contract remains
            # valid with an empty cursor map.
            pass
        return {
            "repo_id": self.repo_id,
            "records": [
                {
                    "ingest_offset": int(value.ingest_offset),
                    "record": record_to_dict(value.record),
                }
                for value in records
            ],
            "stream_high_water": stream_high_water,
        }

    def _read_decisions(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        after, limit = _pagination(arguments)
        return {
            "repo_id": self.repo_id,
            "decisions": [
                _json_value(value) for value in self.list_decisions(after, limit)
            ],
        }


    def _lifecycle_arbitrate(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        result = self._arbitrate_one(arguments, context, LIFECYCLE_COMMAND_TYPES)
        if result.get("reason_code") == "unresolved-dependencies":
            # The stored refusal only counts blockers in other repositories.
            # Name the ones this caller may read in this answer alone.
            item_id = self.backend.item_id_of(
                self.store, arguments["record"]["payload"]["refs"]["aggregate_uuid"]
            )
            result["reason_detail"] += self._readable_blockers(item_id)
        return result

    def _readable_blockers(self, item_id: int | None) -> str:
        refs = [] if item_id is None else self.backend.visible_blocker_refs(self.store, item_id)
        return f": {', '.join(refs[:_blockers.NAMED_BLOCKERS])}" if refs else ""

    def _arbitrate_one(
        self,
        arguments: dict[str, Any],
        context: InvocationContext,
        allowed_types: frozenset[str],
    ) -> dict[str, Any]:
        record = record_from_dict(_required_mapping(arguments.get("record"), "record"))
        record = self._validate_record(record, context, allowed_types)
        if context.basis_revision != record.basis_revision:
            raise ApplicationRejection(
                "basis-revision-mismatch",
                "invocation basis revision must equal the command basis revision",
                422,
            )
        if context.idempotency_key != record.event_id:
            raise ApplicationRejection(
                "idempotency-key-mismatch",
                "idempotency key must equal the immutable command event_id",
                422,
            )
        return _json_value(
            self.arbitrate_command(record, context.identity.actor)
        )

    def _evidence_ingest(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        records = self._records(arguments, context, OBSERVATION_TYPES)
        self._require_batch_key(records, context)
        results = self.ingest_records(records)
        return {
            "repo_id": self.repo_id,
            "results": [_ingest_result(value) for value in results],
        }

    def _item_note(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """Record a structured note event on a work item (``item note``).

        Unlike ``work.evidence.ingest``, this is a direct, synchronous write
        (mirrors the local CLI's ``create_event`` call) rather than a durable
        outbox-producer record -- ``item note`` has no local outbox/retry
        semantics either, so this does not invent any for the served path.
        The recording actor is always the authenticated identity, never a
        client-supplied argument.
        """

        item_id = _positive_int(arguments.get("item_id"), "item_id")
        note_type = _optional_text(arguments.get("note_type"), "note_type")
        summary = _optional_text(arguments.get("summary"), "summary")
        if not note_type or not summary:
            raise ApplicationRejection(
                "invalid-arguments", "note_type and summary are required", 422
            )
        _refuse_decision_like_event_type(note_type)
        _refuse_task_event_type(note_type)
        item = self.backend.get_work_item(self.store, item_id)
        if item is None:
            raise ApplicationRejection(
                "item-not-found", f"Item #{item_id} not found", 404
            )
        payload: dict[str, Any] = {"summary": summary}
        detail = _optional_text(arguments.get("detail"), "detail")
        if detail:
            payload["detail"] = detail
        tags = arguments.get("tags")
        if tags:
            if not isinstance(tags, list) or not all(
                isinstance(tag, str) and tag for tag in tags
            ):
                raise ApplicationRejection(
                    "invalid-arguments", "tags must be an array of non-empty strings", 422
                )
            payload["tags"] = list(tags)
        evidence_item_id = _optional_positive_int(
            arguments.get("evidence_item_id"), "evidence_item_id"
        )
        if evidence_item_id is not None:
            payload["evidence_item_id"] = evidence_item_id
        evidence_event_id = _optional_positive_int(
            arguments.get("evidence_event_id"), "evidence_event_id"
        )
        if evidence_event_id is not None:
            payload["evidence_event_id"] = evidence_event_id
        for field in (
            "git_branch", "git_sha", "git_worktree",
            # S6 ledger-checkpoint fields (agentops #2450,
            # docs/plans/2450-s6-ledger-checkpoint.md): optional payload keys
            # meaningful for ``lane.checkpoint`` notes; absent on notes that
            # predate this, which is a safe "unknown"/"not yet acked" default.
            "release_digest", "worktree_host", "predecessor_session", "acked_by",
        ):
            value = _optional_text(arguments.get(field), field)
            if value:
                payload[field] = value
        try:
            event_id = self.backend.create_event(
                self.store,
                item["sprint_id"],
                actor=context.identity.actor,
                event_type=note_type,
                source_type="actor",
                work_item_id=item_id,
                payload=payload,
            )
        except ValueError as exc:
            raise ApplicationRejection("note-rejected", str(exc)) from exc
        return {
            "event_id": event_id,
            "item_id": item_id,
            "note_type": note_type,
            "summary": summary,
        }

    def _require_item(self, item_id: int) -> dict[str, Any]:
        item = self.backend.get_work_item(self.store, item_id)
        if item is None:
            raise ApplicationRejection(
                "item-not-found", f"Item #{item_id} not found", 404
            )
        return item

    def _decision_record(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        """Record a work decision (TS-5) as the authenticated identity.

        The decision actor is always the authenticated identity; the contract
        has no actor argument.  The request idempotency key makes a retry
        return the decision the first attempt recorded.
        """
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        superseded_by = _optional_positive_int(
            arguments.get("superseded_by_item_id"), "superseded_by_item_id"
        )
        self._require_item(item_id)
        idempotency_key = getattr(context, "idempotency_key", None)
        if not idempotency_key:
            raise ApplicationRejection(
                "idempotency-key-required",
                "work.decision.record requires an idempotency key",
                428,
            )
        try:
            decision, replayed = self.backend.record_decision_keyed(
                self.store,
                item_id,
                arguments.get("kind"),
                actor=context.identity.actor,
                rationale=arguments.get("rationale", ""),
                evidence_digests=arguments.get("evidence_digests", []),
                release_digest=arguments.get("release_digest"),
                superseded_by_item_id=superseded_by,
                idempotency_key=idempotency_key,
            )
        except _decisions.IdempotencyConflict as exc:
            raise ApplicationRejection("idempotency-conflict", str(exc), 409) from exc
        except _releases.ReleaseMismatch as exc:
            raise ApplicationRejection("release-mismatch", str(exc), 409) from exc
        except db.InvalidTransition as exc:
            current = self.backend.get_work_item(self.store, item_id) or {}
            if (
                current.get("status") == "done"
                and current.get("terminal_decision_id") is None
                and current.get("legacy")
            ):
                # A legacy done item takes one re-mark: a terminal decision
                # with a rationale and evidence.  Anything else is refused.
                raise ApplicationRejection("legacy-done-item", str(exc), 409) from exc
            code = "item-terminal" if current.get("status") == "done" else "invalid-transition"
            raise ApplicationRejection(code, str(exc), 409) from exc
        except ValueError as exc:
            raise ApplicationRejection("decision-rejected", str(exc), 422) from exc
        item = self._require_item(item_id)
        return {
            "repo_id": self.repo_id,
            "item_id": item_id,
            "decision": decision,
            "status": item["status"],
            "resolution": item.get("resolution"),
            "terminal_decision_id": item.get("terminal_decision_id"),
            "replayed": replayed,
        }

    def _read_item_decisions(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        item_id = _positive_int(arguments.get("item_id"), "item_id")
        item = self._require_item(item_id)
        return {
            "repo_id": self.repo_id,
            "item_id": item_id,
            "status": item["status"],
            "resolution": item.get("resolution"),
            "terminal_decision_id": item.get("terminal_decision_id"),
            "decisions": self.backend.list_decisions(self.store, item_id),
        }

    def _read_release(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        digest = arguments.get("release_digest")
        item_id = _optional_positive_int(arguments.get("item_id"), "item_id")
        if (digest is None) == (item_id is None):
            raise ApplicationRejection(
                "invalid-arguments",
                "give exactly one of release_digest or item_id",
                422,
            )
        if digest is not None:
            try:
                release = self.backend.get_release(self.store, digest)
            except ValueError as exc:
                raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
            if release is None:
                raise ApplicationRejection(
                    "release-not-found", f"release {digest} not found", 404
                )
        else:
            self._require_item(item_id)
            release = self.backend.current_release(self.store, item_id)
            if release is None:
                raise ApplicationRejection(
                    "release-not-found",
                    f"Item #{item_id} has no current release",
                    404,
                )
        warnings = _releases.release_warnings(release)
        return {
            "repo_id": self.repo_id,
            "release": {**release, "warnings": warnings} if warnings else release,
            "commits": self.backend.list_release_commits(
                self.store, release["release_digest"]
            ),
        }

    def _read_unbound(
        self, arguments: dict[str, Any], _context: InvocationContext
    ) -> dict[str, Any]:
        """Items not bound to a decision, in three categories (S3).

        ``legacy_done``, ``decided_unreleased`` and ``released_undecided``
        (see :mod:`sprintctl.unbound`), each with its total count and up to
        ``limit`` items, plus done items counted by resolution with
        ``legacy_done`` kept apart from decided done.
        """
        sprint_id = _optional_positive_int(arguments.get("sprint_id"), "sprint_id")
        if sprint_id is not None and self.backend.get_sprint(self.store, sprint_id) is None:
            raise ApplicationRejection("sprint-not-found", f"Sprint #{sprint_id} not found", 404)
        try:
            unbound = self.backend.list_unbound(
                self.store,
                sprint_id=sprint_id,
                category=arguments.get("category"),
                limit=arguments.get("limit"),
            )
        except ValueError as exc:
            raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
        return {"repo_id": self.repo_id, **unbound}

    def _batch_apply(
        self, arguments: dict[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        # A command whose producer actor does not match this invocation must
        # reach authority arbitration so the authority can consume its origin
        # sequence with a durable rejection.  Ordinary one-command operations
        # remain fail-closed before the backend.
        records = self._records(
            arguments,
            context,
            SUPPORTED_BATCH_TYPES,
            allow_authority_actor_mismatch=True,
        )
        self._require_batch_key(records, context)
        return self.apply_records(records, context)

    def apply_records(
        self, records: Sequence[outbox.OutboxRecord], context: InvocationContext
    ) -> dict[str, Any]:
        """Apply records in producer order; identical retries reuse durable results."""

        results: list[dict[str, Any]] = []
        observations: list[outbox.OutboxRecord] = []

        def flush_observations() -> None:
            if not observations:
                return
            results.extend(
                _ingest_result(value) for value in self.ingest_records(observations)
            )
            observations.clear()

        for record in records:
            if record.record_class == contracts.RecordClass.OBSERVATION.value:
                observations.append(record)
                continue
            flush_observations()
            decision = self.arbitrate_command(record, context.identity.actor)
            results.append(
                {
                    "kind": "decision",
                    "event_id": record.event_id,
                    **_json_value(decision),
                }
            )
        flush_observations()
        return {"repo_id": self.repo_id, "results": results}

    def _records(
        self,
        arguments: dict[str, Any],
        context: InvocationContext,
        allowed_types: frozenset[str],
        *,
        allow_authority_actor_mismatch: bool = False,
    ) -> list[outbox.OutboxRecord]:
        raw = arguments.get("records")
        if not isinstance(raw, list) or not raw:
            raise ApplicationRejection(
                "invalid-record-batch", "records must be a non-empty array", 422
            )
        records = [
            record_from_dict(_required_mapping(value, "record")) for value in raw
        ]
        return [
            self._validate_record(
                record,
                context,
                allowed_types,
                allow_authority_actor_mismatch=allow_authority_actor_mismatch,
            )
            for record in records
        ]

    def _validate_record(
        self,
        record: outbox.OutboxRecord,
        context: InvocationContext,
        allowed_types: frozenset[str],
        *,
        allow_authority_actor_mismatch: bool = False,
    ) -> outbox.OutboxRecord:
        if record.event_type not in allowed_types:
            raise ApplicationRejection(
                "record-type-not-allowed",
                f"record type {record.event_type!r} is not allowed by this operation",
                422,
            )
        expected_class = contracts.record_class_for_type(record.event_type).value
        if record.record_class != expected_class:
            raise ApplicationRejection(
                "record-class-mismatch",
                f"record type {record.event_type!r} must use class {expected_class!r}",
                422,
            )
        encoded_payload = json.dumps(
            record.payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        if (
            hashlib.sha256(encoded_payload.encode("utf-8")).hexdigest()
            != record.payload_sha256
        ):
            raise ApplicationRejection(
                "payload-digest-mismatch",
                "record payload digest does not match its canonical payload",
                422,
            )
        permit_actor_mismatch = (
            allow_authority_actor_mismatch
            and record.record_class == contracts.RecordClass.AUTHORITY_COMMAND.value
        )
        if record.actor != context.identity.actor and not permit_actor_mismatch:
            raise ApplicationRejection(
                "actor-mismatch",
                "record actor must match the authenticated identity",
                403,
            )
        if record.record_class == contracts.RecordClass.AUTHORITY_COMMAND.value:
            try:
                envelope = contracts.record_from_dict(record.payload)
            except (TypeError, ValueError) as exc:
                raise ApplicationRejection(
                    "invalid-command-envelope",
                    "record payload is not a valid authority-command envelope",
                    422,
                ) from exc
            if not isinstance(envelope, contracts.AuthorityCommand):
                raise ApplicationRejection(
                    "invalid-command-envelope",
                    "record payload must be an authority-command envelope",
                    422,
                )
            if envelope.to_dict() != record.payload:
                raise ApplicationRejection(
                    "noncanonical-command-envelope",
                    "authority-command envelope must use its canonical form",
                    422,
                )
            if envelope.actor != context.identity.actor and not permit_actor_mismatch:
                raise ApplicationRejection(
                    "actor-mismatch",
                    "outer record, command actor, and authenticated identity must match",
                    403,
                )
            if (
                envelope.event_id != record.event_id
                or envelope.record_type != record.event_type
                or envelope.basis_revision != record.basis_revision
                or envelope.correlation_id != record.correlation_id
                or envelope.causation_id != record.causation_id
                or envelope.authored_at != record.occurred_at
            ):
                raise ApplicationRejection(
                    "noncanonical-command-envelope",
                    "authority-command envelope differs from its outer record",
                    422,
                )
        if (
            record.record_class == contracts.RecordClass.AUTHORITY_COMMAND.value
            and context.basis_revision is not None
            and context.basis_revision != record.basis_revision
        ):
            raise ApplicationRejection(
                "basis-revision-mismatch",
                "invocation basis revision must equal each command basis revision",
                422,
            )
        return record

    def _require_batch_key(
        self, records: Sequence[outbox.OutboxRecord], context: InvocationContext
    ) -> None:
        if context.idempotency_key != batch_idempotency_key(records):
            raise ApplicationRejection(
                "idempotency-key-mismatch",
                "idempotency key must equal the canonical batch digest",
                422,
            )
