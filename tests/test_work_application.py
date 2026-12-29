from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from datetime import datetime, timedelta
import json
import re
from types import SimpleNamespace

import jsonschema
import pytest

from sprintctl import application, authority, contracts, db, outbox
from sprintctl import reservation as reservation_model
from sprintctl.application import (
    ApplicationRejection,
    ProjectMemberApplication,
    ProjectWorkApplication,
    WorkApplication,
    batch_idempotency_key,
    project_batch_idempotency_key,
    record_to_dict,
)
from sprintctl.cli import cli
from sprintctl.vuoro_adapter import (
    LEGACY_REMOTE_COMMAND_PARITY,
    SCHEMA_DIALECT,
    WORK_OPERATION_CONTRACTS,
)
from tests.test_maintenance_capability import AT, CAPABILITY_ID, envelope


def _context(
    *,
    actor: str = "served-test",
    basis_revision: str | None = None,
    idempotency_key: str | None = None,
    repo_ids: frozenset[str] | None = None,
    request_id: str = "request-1",
):
    identity = SimpleNamespace(
        actor=actor,
        environment="vuoro-dev",
        authorities=frozenset(),
    )
    if repo_ids is not None:
        identity.authorizes_repo = lambda repo_id: repo_id in repo_ids
    return SimpleNamespace(
        identity=identity,
        request_id=request_id,
        basis_revision=basis_revision,
        catalog_revision="catalog-1",
        idempotency_requirement="required" if idempotency_key else "not-allowed",
        idempotency_key=idempotency_key,
    )


def _record(
    event_type: str,
    *,
    sequence: int,
    record_class: str,
    actor: str = "served-test",
    basis_revision: str | None = None,
) -> outbox.OutboxRecord:
    event_id = f"00000000-0000-4000-8000-{sequence:012d}"
    if record_class == contracts.RecordClass.AUTHORITY_COMMAND.value:
        assert event_type == "item.transition"
        command = contracts.AuthorityCommand(
            event_id=event_id,
            record_type=event_type,
            schema_version="1",
            actor=actor,
            authored_at="2026-07-21T12:00:00Z",
            refs={
                "repo_id": "10000000-0000-4000-8000-000000000001",
                "aggregate_type": "item",
                "aggregate_uuid": "20000000-0000-4000-8000-000000000001",
            },
            payload={"to_status": "active"},
            basis_revision=basis_revision,
        )
        payload = command.to_dict()
    else:
        payload = {"event_id": event_id, "record_type": event_type}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return outbox.OutboxRecord(
        origin_stream_id="00000000-0000-4000-8000-000000000001",
        origin_seq=sequence,
        event_id=event_id,
        schema_version=1,
        record_class=record_class,
        event_type=event_type,
        actor=actor,
        runtime_session_id="session-1",
        occurred_at="2026-07-21T12:00:00Z",
        basis_revision=basis_revision,
        correlation_id=None,
        causation_id=None,
        payload=payload,
        payload_sha256=hashlib.sha256(encoded.encode()).hexdigest(),
        created_at="2026-07-21T12:00:00Z",
    )


def _claim_record(
    *,
    sequence: int,
    command_actor: str,
    claim_agent: str,
    outer_actor: str | None = None,
) -> outbox.OutboxRecord:
    event_id = f"00000000-0000-4000-8000-{sequence:012d}"
    command = contracts.AuthorityCommand(
        event_id=event_id,
        record_type="claim.acquire",
        schema_version="1",
        actor=command_actor,
        authored_at="2026-07-21T12:00:00Z",
        refs={
            "repo_id": "10000000-0000-4000-8000-000000000001",
            "aggregate_type": "item",
            "aggregate_uuid": "20000000-0000-4000-8000-000000000001",
        },
        payload={
            "agent": claim_agent,
            "claim_type": "execute",
            "exclusive": True,
            "ttl_seconds": 300,
            "credential_ref": "sha256:" + "1" * 64,
            "metadata": {},
        },
        basis_revision="item:1:pending",
    )
    payload = command.to_dict()
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return outbox.OutboxRecord(
        origin_stream_id="00000000-0000-4000-8000-000000000001",
        origin_seq=sequence,
        event_id=event_id,
        schema_version=1,
        record_class=contracts.RecordClass.AUTHORITY_COMMAND.value,
        event_type="claim.acquire",
        actor=outer_actor or command_actor,
        runtime_session_id="session-1",
        occurred_at="2026-07-21T12:00:00Z",
        basis_revision="item:1:pending",
        correlation_id=None,
        causation_id=None,
        payload=payload,
        payload_sha256=hashlib.sha256(encoded.encode()).hexdigest(),
        created_at="2026-07-21T12:00:00Z",
    )


class _AdminShutdown(RuntimeError):
    sqlstate = "57P01"


class _RuntimeConnection:
    """Enough of a psycopg connection for recovery and the readiness probe."""

    def __init__(self, name: str, *, probe_error: Exception | None = None):
        self.name = name
        self.closed = False
        self.broken = False
        self.probe_error = probe_error
        self.probes: list[str] = []
        self.info = SimpleNamespace(transaction_status=0)  # TransactionStatus.IDLE

    def close(self) -> None:
        self.closed = True

    @contextmanager
    def transaction(self, *, force_rollback=False):
        assert force_rollback is True
        yield

    def execute(self, sql):
        if self.probe_error is not None:
            raise self.probe_error
        self.probes.append(sql)
        return SimpleNamespace(fetchone=lambda: (1,))


class _RuntimeBackend:
    def __init__(self, stale_connection: _RuntimeConnection):
        self.stale_connection = stale_connection
        self.read_calls: list[_RuntimeConnection] = []
        self.write_calls: list[_RuntimeConnection] = []

    def list_sprints(self, store):
        self.read_calls.append(store.conn)
        if store.conn is self.stale_connection:
            raise _AdminShutdown("administrative shutdown")
        return [{"id": 1, "kind": "active_sprint"}]

    def create_sprint(self, store, *_args, **_kwargs):
        self.write_calls.append(store.conn)
        if store.conn is self.stale_connection:
            raise _AdminShutdown("administrative shutdown")
        return 2

    def get_sprint(self, _store, sprint_id):
        return {"id": sprint_id, "kind": "active_sprint"}


def _runtime_application(backend: _RuntimeBackend, factory):
    from sprintctl.pg import PgStore

    stale = backend.stale_connection
    store = PgStore(conn=stale, repo_id="runtime-test", connection_factory=factory)
    return WorkApplication(
        repo_id="runtime-test",
        store=store,
        backend=backend,
        ingest_records=lambda _records: [],
        arbitrate_command=lambda _record, _credentials, _actor=None: None,
        list_records=lambda _after, _limit: [],
        list_decisions=lambda _after, _limit: [],
    )


def test_admin_shutdown_reconnects_a_read_once_and_reuses_the_fresh_connection():
    stale = _RuntimeConnection("stale")
    fresh = _RuntimeConnection("fresh")
    backend = _RuntimeBackend(stale)
    factory_calls = []
    app = _runtime_application(backend, lambda: factory_calls.append(True) or fresh)

    result = app.invoke("work.read.sprints", {}, _context())

    assert result == {"repo_id": "runtime-test", "sprints": [{"id": 1, "kind": "active_sprint"}]}
    assert factory_calls == [True]
    assert backend.read_calls == [stale, fresh]
    assert app.store.conn is fresh
    assert stale.closed is True


def test_connection_loss_never_replays_a_mutation_and_does_not_latch_the_runtime():
    """The command's outcome is unknown, so it is not replayed; the dead
    connection is dropped and the very next request of any kind reconnects."""
    stale = _RuntimeConnection("stale")
    fresh = _RuntimeConnection("fresh")
    backend = _RuntimeBackend(stale)
    factory_calls = []
    app = _runtime_application(
        backend,
        lambda: factory_calls.append(True) or fresh,
    )

    with pytest.raises(ApplicationRejection) as rejected:
        app.invoke("work.sprint.create", {"name": "No replay"}, _context())

    assert rejected.value.code == "postgres-runtime-unavailable"
    assert rejected.value.http_status == 503
    assert "outcome is unknown" in rejected.value.message
    assert "same idempotency key" in rejected.value.message
    assert backend.write_calls == [stale]
    assert factory_calls == []
    assert stale.closed is True
    assert app.store.conn is None

    # A non-replayable mutation is itself enough to recover: the connection is
    # replaced before dispatch, when nothing has been sent yet.
    created = app.invoke("work.sprint.create", {"name": "Resent"}, _context())

    assert created["sprint"]["id"] == 2
    assert backend.write_calls == [stale, fresh]
    assert factory_calls == [True]
    assert app.served_runtime_ready() is True
    assert fresh.probes == ["SET LOCAL statement_timeout = 2000", "SELECT 1"]


def test_readiness_reconnects_a_lost_connection_without_waiting_for_a_request():
    stale = _RuntimeConnection("stale")
    fresh = _RuntimeConnection("fresh")
    backend = _RuntimeBackend(stale)
    app = _runtime_application(backend, lambda: fresh)

    with pytest.raises(ApplicationRejection):
        app.invoke("work.sprint.create", {"name": "No replay"}, _context())
    assert app.store.conn is None

    assert app.served_runtime_ready() is True
    assert app.store.conn is fresh
    assert backend.read_calls == [] and backend.write_calls == [stale]


def test_readiness_replaces_a_connection_the_probe_finds_lost():
    """An idle connection looks alive until used; one lost probe reconnects."""
    lost = OSError("server closed the connection unexpectedly")
    lost.sqlstate = "08006"
    stale = _RuntimeConnection("stale", probe_error=lost)
    fresh = _RuntimeConnection("fresh")
    app = _runtime_application(_RuntimeBackend(stale), lambda: fresh)

    assert app.served_runtime_ready() is True
    assert stale.closed is True
    assert app.store.conn is fresh


def test_readiness_is_false_while_the_server_is_unreachable_and_never_raises():
    stale = _RuntimeConnection("stale")
    fresh = _RuntimeConnection("fresh")
    backend = _RuntimeBackend(stale)
    factory_results = [
        RuntimeError("connection refused"),
        RuntimeError("connection refused"),
        fresh,
    ]

    def factory():
        result = factory_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    app = _runtime_application(backend, factory)

    with pytest.raises(ApplicationRejection) as rejected:
        app.invoke("work.read.sprints", {}, _context())

    # The read was eligible, but the reconnect for its retry failed.
    assert rejected.value.code == "postgres-runtime-unavailable"
    assert rejected.value.http_status == 503
    assert backend.read_calls == [stale]
    assert stale.closed is True
    assert app.store.conn is None
    assert app.served_runtime_ready() is False

    recovered = app.invoke("work.read.sprints", {}, _context())

    assert recovered["sprints"] == [{"id": 1, "kind": "active_sprint"}]
    assert backend.read_calls == [stale, fresh]
    assert app.store.conn is fresh
    assert app.served_runtime_ready() is True


def test_readiness_is_false_when_the_probe_fails_for_another_reason():
    stale = _RuntimeConnection("stale", probe_error=RuntimeError("statement timeout"))
    app = _runtime_application(_RuntimeBackend(stale), lambda: pytest.fail("no reconnect"))

    assert app.served_runtime_ready() is False
    assert app.store.conn is stale and stale.closed is False


def test_readiness_does_not_probe_inside_an_open_transaction():
    stale = _RuntimeConnection("stale")
    stale.info.transaction_status = 2  # TransactionStatus.INTRANS
    app = _runtime_application(_RuntimeBackend(stale), lambda: pytest.fail("no reconnect"))

    assert app.served_runtime_ready() is True
    assert stale.probes == []


class _SQLStateError(Exception):
    def __init__(self, sqlstate):
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    "sqlstate", ["57P01", "57P02", "57P03", "57P05", "08000", "08003", "08006"]
)
def test_connection_loss_sqlstates_are_classified_as_loss(sqlstate):
    from sprintctl.work_application import _is_postgres_connection_loss

    assert _is_postgres_connection_loss(_SQLStateError(sqlstate), _RuntimeConnection("open"))


@pytest.mark.parametrize("sqlstate", [None, "57014", "40001", "23505", "22021", "42P01"])
def test_other_sqlstates_keep_their_mapping(sqlstate):
    from sprintctl.work_application import _is_postgres_connection_loss

    assert not _is_postgres_connection_loss(_SQLStateError(sqlstate), _RuntimeConnection("open"))


def test_an_operational_error_is_loss_only_when_it_left_the_connection_dead():
    psycopg = pytest.importorskip("psycopg")
    from sprintctl.work_application import _is_postgres_connection_loss

    error = psycopg.OperationalError("consuming input failed")
    assert error.sqlstate is None
    connection = _RuntimeConnection("open")
    assert not _is_postgres_connection_loss(error, connection)
    connection.broken = True
    assert _is_postgres_connection_loss(error, connection)
    assert _is_postgres_connection_loss(error, SimpleNamespace(closed=True))
    assert not _is_postgres_connection_loss(RuntimeError("x"), SimpleNamespace(closed=True))


def test_retry_eligibility_excludes_reservations_and_ledger_operations():
    keyed = _context(idempotency_key="key-1")
    for operation in (
        "work.reservation.reserve",
        "work.reservation.touch",
        "work.reservation.reassign",
        "work.reservation.release",
        "work.run.register-v1",
        "work.evidence.append-v1",
        "work.session-note.write-v1",
        "work.lease.acquire-v1",
        "work.lease.report-outcome-v1",
        "work.lease.complete-v1",
        "work.effect.propose-v1",
        "work.effect.accept-v1",
        "work.effect.reject-v1",
        "work.effect.mark-applied-v1",
    ):
        assert not WorkApplication._can_retry_after_admin_shutdown(operation, keyed), operation
    for operation in (
        "work.public.list-v1",
        "work.public.item-v1",
        "work.run.resolve-v1",
        "work.evidence.tail-v1",
        "work.lease.read-v1",
        "work.effect.get-v1",
        "work.effect.list-proposed-v1",
        "work.validate.item-status-mutation",
    ):
        assert WorkApplication._can_retry_after_admin_shutdown(operation, _context()), operation


def test_admin_shutdown_retry_requires_an_explicit_idempotency_key_for_writes():
    assert WorkApplication._can_retry_after_admin_shutdown(
        "work.lifecycle.arbitrate", _context(idempotency_key="event-1")
    )
    assert not WorkApplication._can_retry_after_admin_shutdown(
        "work.lifecycle.arbitrate", _context()
    )
    assert not WorkApplication._can_retry_after_admin_shutdown(
        "work.item.edit", _context(idempotency_key="revision-1")
    )


@dataclass
class _IngestResult:
    record: outbox.OutboxRecord
    ingest_offset: int
    duplicate: bool


@dataclass
class _Decision:
    record: outbox.OutboxRecord
    duplicate: bool
    outcome: str = "accepted"

    def to_dict(self):
        return {
            "request_event_id": self.record.event_id,
            "decision_event_id": "10000000-0000-4000-8000-000000000001",
            "decision_ingest_offset": 10 + self.record.origin_seq,
            "decision_type": (
                "item.transitioned"
                if self.outcome == "accepted"
                else "command.rejected"
            ),
            "outcome": self.outcome,
            "reason_code": None if self.outcome == "accepted" else "stale-basis",
            "reason_detail": None,
            "effect": {"status": "active"} if self.outcome == "accepted" else {},
            "duplicate": self.duplicate,
        }


def _application(
    *,
    repo_id="test-repo",
    store=None,
    backend=None,
    calls=None,
) -> WorkApplication:
    calls = calls if calls is not None else []
    ingested: dict[str, int] = {}
    decided: set[str] = set()

    def ingest(records):
        calls.append((repo_id, "ingest", [record.event_id for record in records]))
        results = []
        for record in records:
            duplicate = record.event_id in ingested
            offset = ingested.setdefault(record.event_id, len(ingested) + 1)
            results.append(_IngestResult(record, offset, duplicate))
        return results

    def arbitrate(record, authenticated_actor=None):
        calls.append((repo_id, "arbitrate", record.event_id, authenticated_actor))
        duplicate = record.event_id in decided
        decided.add(record.event_id)
        return _Decision(record, duplicate)

    return WorkApplication(
        repo_id=repo_id,
        store=store,
        backend=backend or SimpleNamespace(),
        ingest_records=ingest,
        arbitrate_command=arbitrate,
        list_records=lambda after, limit: [],
        list_decisions=lambda after, limit: [],
    )


def test_catalog_covers_served_work_surfaces_and_legacy_inventory():
    names = [contract.name for contract in WORK_OPERATION_CONTRACTS]
    assert len(names) == len(set(names))
    assert {
        "work.identity.current",
        "work.read.context",
        "work.read.context-candidates",
        "work.maintain.check",
        "work.read.handoff",
        "work.read.next-work",
        "work.read.next-work-explain",
        "work.read.events",
        "work.read.sprint",
        "work.read.sprint-detail",
        "work.event.add",
        "work.handoff.record",
        "work.item.create",
        "work.item.edit",
        "work.reservation.reserve",
        "work.reservation.touch",
        "work.reservation.reassign",
        "work.reservation.release",
        "work.lifecycle.arbitrate",
        "work.evidence.ingest",
        "work.batch.apply",
        "work.project.context",
        "work.project.sprints",
        "work.project.next-work",
        "work.project.batch",
        "work.read.maintenance-capability",
        "work.maintenance.prepare",
        "work.maintenance.transition",
        "work.maintenance.recovery-record",
        "work.maintenance.resource.prepare",
    } <= set(names)
    assert {row["operation"] for row in LEGACY_REMOTE_COMMAND_PARITY} <= set(names)
    for contract in WORK_OPERATION_CONTRACTS:
        assert contract.name.startswith("work.")
        assert contract.input_schema["$schema"] == SCHEMA_DIALECT
        assert contract.result_schema["$schema"] == SCHEMA_DIALECT
        assert contract.input_schema["additionalProperties"] is False
    required_idempotency = {
        contract.name
        for contract in WORK_OPERATION_CONTRACTS
        if contract.idempotency == "required"
    }
    assert required_idempotency == {
        "work.archive.restore-v1",
        "work.outcome.accept-v1", "work.outcome.verify-v1",
        "work.item.create-v1",
        "work.item.create-v2",
        "work.item.update-v1",
        "work.item.comment-v1",
        "work.lifecycle.arbitrate",
        "work.decision.record",
        "work.evidence.ingest",
        "work.batch.apply",
        "work.project.batch",
        "work.project.dep.add-v1",
        "work.project.dep.remove-v1",
        "work.maintenance.prepare",
        "work.maintenance.transition",
        "work.maintenance.recovery-record",
            "work.maintenance.resource.prepare",
            "work.run.delegate-v1",
            "work.run.delegation-revoke-v1",
            "work.reservation.reserve",
            "work.reservation.reserve-v1",
            "work.reservation.touch",
            "work.reservation.reassign",
            "work.reservation.release",
        "work.run.register-correlated-v1",
        }


def test_preexisting_maintenance_descriptors_remain_byte_identical():
    expected = {
        "work.read.maintenance-capability": "9810bf641ed177dd815a2768f665b7594a097b51f1418182bd998f41ddc61a3c",
        "work.maintenance.prepare": "918e7ab7c7add60816a9ffa5d3e326918f186360a67f2e84266cdc1d72fe3f81",
    }
    for contract in WORK_OPERATION_CONTRACTS:
        if contract.name not in expected:
            continue
        value = {
            key: getattr(contract, key)
            for key in (
                "name", "input_schema", "result_schema", "required_authority",
                "execution_semantics", "idempotency", "required_client_schema_features",
            )
        }
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        assert hashlib.sha256(encoded).hexdigest() == expected[contract.name]


def test_work_identity_current_returns_authenticated_actor(conn):
    app = _application(store=conn, backend=db)

    result = app.invoke("work.identity.current", {}, _context(actor="served-actor"))

    assert result == {"repo_id": "test-repo", "actor": "served-actor", "authorities": []}


def test_served_handoff_uses_shared_bundle_and_authenticated_append_only_record(conn, active_sprint):
    """The server builds the local contract; each successful client emission records once."""
    app = _application(store=conn, backend=db)
    context = _context(actor="authenticated-agent")

    bundle = app.invoke(
        "work.read.handoff",
        {"sprint_id": active_sprint["id"], "events_limit": 50,
         "git_context": {"branch": "agent/handoff", "sha": "abc", "worktree": "/client", "dirty_files": ["x.py"]}},
        context,
    )

    assert bundle["bundle_type"] == "handoff"
    assert bundle["git_context"]["worktree"] == "/client"
    first = app.invoke("work.handoff.record", {"sprint_id": active_sprint["id"], "bundle": bundle}, context)
    second = app.invoke("work.handoff.record", {"sprint_id": active_sprint["id"], "bundle": bundle}, context)

    assert first["actor"] == "authenticated-agent"
    assert first["event_id"] != second["event_id"]
    events = [event for event in db.list_events(conn, active_sprint["id"]) if event["event_type"] == "handoff-generated"]
    assert [event["actor"] for event in events] == ["authenticated-agent", "authenticated-agent"]
    reservation_reserve = next(
        contract
        for contract in WORK_OPERATION_CONTRACTS
        if contract.name == "work.reservation.reserve"
    )
    assert reservation_reserve.idempotency == "required"


def test_work_read_context_returns_the_exact_frozen_v1_contract(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    db.create_work_item(conn, active_sprint["id"], track, "Ready")
    app = _application(store=conn, backend=db)
    result = app.invoke("work.read.context", {"sprint_id": active_sprint["id"]}, _context())
    assert list(result) == [
        "contract_version", "sprint", "summary", "active_reservations",
        "active_unreserved_items", "conflicts", "ready_items", "blocked_items",
        "stale_items", "recent_decisions", "next_action",
    ]
    assert result["contract_version"] == "1"
    assert result["sprint"]["id"] == active_sprint["id"]
    assert result["summary"]["ready"] == 1
    # This identity has no authority to start work.
    assert result["next_action"]["kind"] == "no-action"
    assert "missing-authority" in result["next_action"]["reason"]


def test_work_read_context_preserves_rejection_through_snapshot(conn):
    class SnapshotBackend:
        @contextmanager
        def repeatable_read_snapshot(self, store):
            yield store

        def __getattr__(self, name):
            return getattr(db, name)

    app = _application(store=conn, backend=SnapshotBackend())
    with pytest.raises(ApplicationRejection) as rejected:
        app.invoke("work.read.context", {}, _context())
    assert rejected.value.code == "sprint-not-found"
    assert rejected.value.http_status == 404
    assert str(rejected.value) == "no active sprint found"


def test_work_read_context_candidates_returns_reservation_admissible_explicit_target(
    conn, active_sprint
):
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    target = db.create_work_item(conn, active_sprint["id"], track, "Exact target")
    db.create_work_item(conn, active_sprint["id"], track, "Advisory candidate")
    app = _application(store=conn, backend=db)

    result = app.invoke(
        "work.read.context-candidates",
        {"sprint_id": active_sprint["id"], "item_id": target, "target_paths": [], "query": None, "limit": 5},
        _context(),
    )

    assert result["sprint"]["id"] == active_sprint["id"]
    assert result["explicit_target"] == {"item_id": target, "found": True}
    candidate = next(row for row in result["candidates"] if row["item_id"] == target)
    assert candidate["rank"] == 1
    assert candidate["reservation_admissible"] is True
    assert result["projection"]["fallback_reason"] == "served-authority"


def test_served_maintain_check_uses_the_owning_readonly_diagnostic(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Unclaimed active")
    db.set_work_item_status(conn, item_id, "active")
    app = _application(store=conn, backend=db)

    result = app.invoke("work.maintain.check", {"sprint_id": active_sprint["id"]}, _context())

    assert result["repo_id"] == "test-repo"
    assert result["sprint"]["id"] == active_sprint["id"]
    assert result["threshold_hours"] > 0
    assert result["pending_threshold_hours"] is None
    assert "active-item-without-reservation" in {
        finding["reason_code"] for finding in result["findings"]
    }


def test_served_maintain_check_without_an_active_sprint_is_clean(conn):
    app = _application(store=conn, backend=db)
    assert db.get_active_sprint(conn) is None

    result = app.invoke("work.maintain.check", {}, _context())

    assert result["repo_id"] == "test-repo"
    assert result["sprint"] is None
    assert result["stale_items"] == []
    assert result["findings"] == []
    assert result["track_health"] == {}
    assert result["risk"]["at_risk"] is False
    assert result["threshold_hours"] > 0
    contract = next(
        c for c in WORK_OPERATION_CONTRACTS if c.name == "work.maintain.check"
    )
    jsonschema.validate(result, contract.result_schema)


def test_served_maintain_check_still_rejects_an_unknown_explicit_sprint(conn):
    app = _application(store=conn, backend=db)

    with pytest.raises(ApplicationRejection) as rejection:
        app.invoke("work.maintain.check", {"sprint_id": 9999}, _context())

    assert rejection.value.code == "sprint-not-found"
    assert rejection.value.http_status == 404


def test_work_read_events_contract_shape():
    """sprintctl#1247: ``work.read.events`` follows the ``work.read.records``/
    ``work.read.decisions`` read-contract template, but with ``sprint_id``
    required and an optional server-side ``work_item_id`` filter (matching
    ``work.read.item``'s pattern), not the plain pagination-only shape those
    two share."""

    contract = next(
        c for c in WORK_OPERATION_CONTRACTS if c.name == "work.read.events"
    )
    assert contract.required_authority == "work:read"
    assert contract.execution_semantics == "read"
    assert contract.idempotency == "not-allowed"
    assert contract.input_schema["required"] == ["sprint_id"]
    assert set(contract.input_schema["properties"]) == {
        "sprint_id",
        "work_item_id",
        "after_offset",
        "limit",
    }
    assert contract.input_schema["additionalProperties"] is False
    assert contract.result_schema["required"] == ["repo_id", "events"]
    assert contract.result_schema["properties"]["events"] == {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {"created_at": {"type": "string", "minLength": 1}},
            "required": ["created_at"],
            "additionalProperties": True,
        },
    }


def test_work_item_edit_contract_requires_revision_and_is_repo_scoped_write():
    contract = next(
        c for c in WORK_OPERATION_CONTRACTS if c.name == "work.item.edit"
    )
    assert contract.required_authority == "work:lifecycle"
    assert contract.execution_semantics == "write"
    assert contract.idempotency == "not-allowed"
    assert contract.input_schema["required"] == [
        "item_id",
        "description",
        "expected_revision",
    ]
    assert set(contract.input_schema["properties"]) == {
        "item_id",
        "description",
        "expected_revision",
        # Optional and never authorizing: it only lets the reservation ledger
        # attribute a successful edit to the caller's own session.
        "session_id",
    }


def test_work_item_priority_contract_allows_null_and_is_repo_scoped_write():
    contract = next(
        c for c in WORK_OPERATION_CONTRACTS if c.name == "work.item.priority"
    )
    assert contract.required_authority == "work:lifecycle"
    assert contract.execution_semantics == "write"
    assert contract.idempotency == "not-allowed"
    assert contract.input_schema["required"] == ["item_id", "priority"]
    assert set(contract.input_schema["properties"]) == {"item_id", "priority"}
    assert contract.input_schema["properties"]["priority"]["type"] == ["integer", "null"]


def test_maintenance_catalog_is_closed_and_least_authority():
    contracts_by_name = {contract.name: contract for contract in WORK_OPERATION_CONTRACTS}
    assert {
        "work.read.maintenance-capability",
        "work.maintenance.prepare",
        "work.maintenance.transition",
        "work.maintenance.recovery-record",
    } <= set(contracts_by_name)
    assert contracts_by_name["work.read.maintenance-capability"].required_authority == "work:maintenance"
    assert contracts_by_name["work.read.maintenance-capability"].idempotency == "not-allowed"
    assert contracts_by_name["work.maintenance.prepare"].execution_semantics == "admin"
    assert contracts_by_name["work.maintenance.prepare"].idempotency == "required"
    transition = contracts_by_name["work.maintenance.transition"]
    assert transition.input_schema["properties"]["action"]["enum"] == [
        "attest", "activate", "observe", "reconcile", "abort", "revoke"
    ]
    recovery = contracts_by_name["work.maintenance.recovery-record"]
    assert recovery.required_authority == "work:maintenance-audit"
    assert recovery.result_schema["properties"]["authority"] == {"const": "none"}
    for name in (
        "work.read.maintenance-capability",
        "work.maintenance.prepare",
        "work.maintenance.transition",
        "work.maintenance.recovery-record",
    ):
        assert contracts_by_name[name].input_schema["additionalProperties"] is False


def test_maintenance_application_delegates_lifecycle_and_recovery_audit_only(
    conn, monkeypatch
):
    monkeypatch.setattr(WorkApplication, "_maintenance_now", staticmethod(lambda: AT))
    app = _application(store=conn, backend=db)
    prepare_id = "11111111-1111-4111-8111-111111111111"
    prepare_context = _context(
        actor="operator", request_id=prepare_id, idempotency_key=prepare_id
    )
    frozen_envelope = envelope()
    prepared = app.invoke(
        "work.maintenance.prepare",
        {"capability_id": CAPABILITY_ID, "envelope": frozen_envelope},
        prepare_context,
    )
    assert prepared["state"] == "prepared"
    assert prepared["duplicate"] is False
    # The receipt's decision instant is stored, not added to a closed contract.
    published = next(c for c in WORK_OPERATION_CONTRACTS if c.name == "work.maintenance.prepare")
    assert set(prepared) == set(published.result_schema["properties"])
    assert conn.execute("SELECT decided_at FROM maintenance_capability_receipt").fetchone()[0]

    # A later authority-clock observation does not change semantic replay.
    monkeypatch.setattr(
        WorkApplication,
        "_maintenance_now",
        staticmethod(lambda: "2026-08-02T20:01:00Z"),
    )
    replay = app.invoke(
        "work.maintenance.prepare",
        {"capability_id": CAPABILITY_ID, "envelope": frozen_envelope},
        prepare_context,
    )
    assert replay["duplicate"] is True
    assert replay["revision"] == prepared["revision"]

    status = app.invoke(
        "work.read.maintenance-capability",
        {"capability_id": CAPABILITY_ID},
        _context(actor="operator"),
    )
    assert status["capability"]["state"] == "prepared"
    assert "envelope_json" not in status["capability"]

    stale_id = "44444444-4444-4444-8444-444444444444"
    with pytest.raises(ApplicationRejection) as stale:
        app.invoke(
            "work.maintenance.transition",
            {
                "capability_id": CAPABILITY_ID,
                "action": "attest",
                "expected_revision": "mcap:stale:prepared:1",
                "effect_ref": "sha256:" + "0" * 64,
            },
            _context(actor="operator", request_id=stale_id, idempotency_key=stale_id),
        )
    assert stale.value.code == "maintenance-revision-conflict"
    assert stale.value.http_status == 409
    assert app.invoke(
        "work.read.maintenance-capability",
        {"capability_id": CAPABILITY_ID},
        _context(actor="operator"),
    )["capability"]["state"] == "prepared"

    recovery_id = "22222222-2222-4222-8222-222222222222"
    recovery = app.invoke(
        "work.maintenance.recovery-record",
        {
            "capability_id": CAPABILITY_ID,
            "kind": "requested-command",
            "payload_ref": "artifact:sha256:" + "7" * 64,
        },
        _context(actor="observer", request_id=recovery_id, idempotency_key=recovery_id),
    )
    assert recovery["authority"] == "none"
    assert app.invoke(
        "work.read.maintenance-capability",
        {"capability_id": CAPABILITY_ID},
        _context(actor="operator"),
    )["capability"]["state"] == "prepared"


def test_maintenance_application_rejects_actor_and_idempotency_substitution(
    conn, monkeypatch
):
    monkeypatch.setattr(WorkApplication, "_maintenance_now", staticmethod(lambda: AT))
    app = _application(store=conn, backend=db)
    request_id = "33333333-3333-4333-8333-333333333333"
    with pytest.raises(ApplicationRejection) as actor_rejected:
        app.invoke(
            "work.maintenance.prepare",
            {"capability_id": CAPABILITY_ID, "envelope": envelope()},
            _context(actor="not-operator", request_id=request_id, idempotency_key=request_id),
        )
    assert actor_rejected.value.code == "maintenance-actor-mismatch"
    assert conn.execute("SELECT count(*) FROM maintenance_capability").fetchone()[0] == 0

    with pytest.raises(ApplicationRejection) as replay_rejected:
        app.invoke(
            "work.maintenance.prepare",
            {"capability_id": CAPABILITY_ID, "envelope": envelope()},
            _context(actor="operator", request_id=request_id, idempotency_key="different"),
        )
    assert replay_rejected.value.code == "idempotency-mismatch"
    assert conn.execute("SELECT count(*) FROM maintenance_capability").fetchone()[0] == 0


def test_served_item_links_and_claim_reads_use_backend_contracts(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    blocker = db.create_work_item(conn, active_sprint["id"], track, "Blocker")
    waiting = db.create_work_item(conn, active_sprint["id"], track, "Waiting")
    app = _application(store=conn, backend=db)

    ref = app.invoke("work.item.ref.add", {"item_id": blocker, "ref_type": "doc", "url": "docs/plan.md", "label": "plan"}, _context())
    dep = app.invoke("work.item.dep.add", {"item_id": blocker, "blocked_item_id": waiting}, _context())
    item = app.invoke("work.read.item", {"item_id": blocker}, _context())
    assert item["refs"][0]["id"] == ref["ref_id"]
    assert item["deps"]["blocks"][0]["id"] == dep["dep_id"]
    assert app.invoke("work.read.items", {"sprint_id": active_sprint["id"], "track_name": None, "status": None}, _context())["items"]
    app.invoke("work.item.ref.remove", {"item_id": blocker, "ref_id": ref["ref_id"]}, _context())
    app.invoke("work.item.dep.remove", {"item_id": blocker, "dep_id": dep["dep_id"]}, _context())


def test_served_reservation_show_is_credential_free(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Inspect")
    reservation = db.reserve(conn, item_id, actor="agent", session_id="session-a")
    result = _application(store=conn, backend=db).invoke("work.read.reservation", {"reservation_id": reservation["id"]}, _context())
    assert result["reservation"]["id"] == reservation["id"]
    assert "claim_token" not in result["reservation"]


def test_read_events_returns_sprint_events_in_order(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Item")
    e1 = db.create_event(
        conn, active_sprint["id"], "agent", event_type="decision",
        work_item_id=item_id, payload={"summary": "first"},
    )
    e2 = db.create_event(
        conn, active_sprint["id"], "agent", event_type="pattern-noted",
        payload={"summary": "second"},
    )

    app = _application(store=conn, backend=db)
    result = app.invoke("work.read.events", {"sprint_id": active_sprint["id"]}, _context())

    assert result["repo_id"] == "test-repo"
    assert [e["id"] for e in result["events"]] == [e1, e2]


def test_read_events_filters_by_work_item_id_server_side(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Item")
    other_id = db.create_work_item(conn, active_sprint["id"], track, "Other")
    matching = db.create_event(
        conn, active_sprint["id"], "agent", event_type="decision",
        work_item_id=item_id, payload={"summary": "matches"},
    )
    db.create_event(
        conn, active_sprint["id"], "agent", event_type="decision",
        work_item_id=other_id, payload={"summary": "does not match"},
    )

    app = _application(store=conn, backend=db)
    result = app.invoke(
        "work.read.events",
        {"sprint_id": active_sprint["id"], "work_item_id": item_id},
        _context(),
    )

    assert [e["id"] for e in result["events"]] == [matching]


def test_read_events_applies_after_offset_and_limit(conn, active_sprint):
    ids = [
        db.create_event(
            conn, active_sprint["id"], "agent", event_type="pattern-noted",
            payload={"summary": f"event-{i}"},
        )
        for i in range(5)
    ]

    app = _application(store=conn, backend=db)
    result = app.invoke(
        "work.read.events",
        {"sprint_id": active_sprint["id"], "after_offset": 1, "limit": 2},
        _context(),
    )

    assert [e["id"] for e in result["events"]] == ids[1:3]


_ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")


def test_read_events_every_event_has_iso_created_at_satisfying_contract(
    conn, active_sprint
):
    """M4: the served ``work.read.events`` result promises ``created_at`` on
    every event. SQLite stores it as ``YYYY-MM-DDTHH:MM:SSZ`` text; the result
    must pass the published result schema, which the Vuoro service and client
    both validate with Draft 2020-12 (nested ``items`` included)."""
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Item")
    db.create_event(
        conn, active_sprint["id"], "agent", event_type="decision",
        work_item_id=item_id, payload={"summary": "first"},
    )
    db.create_event(
        conn, active_sprint["id"], "agent", event_type="pattern-noted",
        payload={"summary": "second"},
    )

    app = _application(store=conn, backend=db)
    result = app.invoke("work.read.events", {"sprint_id": active_sprint["id"]}, _context())

    assert len(result["events"]) >= 2
    for event in result["events"]:
        assert isinstance(event["created_at"], str)
        assert _ISO_UTC.match(event["created_at"]), event["created_at"]
        datetime.fromisoformat(event["created_at"].replace("Z", "+00:00"))

    contract = next(
        c for c in WORK_OPERATION_CONTRACTS if c.name == "work.read.events"
    )
    validator = jsonschema.Draft202012Validator(contract.result_schema)
    validator.validate(result)
    missing = {**result, "events": [
        {k: v for k, v in result["events"][0].items() if k != "created_at"}
    ]}
    with pytest.raises(jsonschema.ValidationError, match="created_at"):
        validator.validate(missing)


def test_read_events_rejects_missing_sprint_before_backend(conn):
    app = _application(store=conn, backend=db)
    with pytest.raises(ApplicationRejection) as excinfo:
        app.invoke("work.read.events", {"sprint_id": 999999}, _context())
    assert excinfo.value.http_status == 404
    assert excinfo.value.code == "sprint-not-found"


def test_read_sprint_resolves_explicit_or_active_sprint(conn, active_sprint):
    app = _application(store=conn, backend=db)
    explicit = app.invoke("work.read.sprint", {"sprint_id": active_sprint["id"]}, _context())
    implicit = app.invoke("work.read.sprint", {"sprint_id": None}, _context())
    assert explicit["sprint"]["id"] == active_sprint["id"]
    assert implicit["sprint"]["id"] == active_sprint["id"]


def test_read_sprint_detail_builds_the_local_json_contract_server_side(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "served-detail")
    db.create_work_item(conn, active_sprint["id"], track, "Ready")
    app = _application(store=conn, backend=db)

    result = app.invoke(
        "work.read.sprint-detail", {"sprint_id": active_sprint["id"]}, _context()
    )

    assert result["repo_id"] == "test-repo"
    payload = result["sprint"]
    assert payload["id"] == active_sprint["id"]
    assert payload["detail"]["stale_count"] >= 0
    assert payload["detail"]["track_health"]["served-detail"]["total"] == 1
    assert payload["detail"]["takeup"] == {"active_count": 0, "active": []}


def test_event_add_uses_authenticated_actor(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Target")
    app = _application(store=conn, backend=db)
    result = app.invoke(
        "work.event.add",
        {"sprint_id": active_sprint["id"], "event_type": "decision", "work_item_id": item_id,
         "source_type": "daemon", "payload": {"summary": "served"}},
        _context(actor="authenticated-actor"),
    )
    assert result["actor"] == "authenticated-actor"
    event = next(event for event in db.list_events(conn, active_sprint["id"]) if event["id"] == result["event_id"])
    assert event["actor"] == "authenticated-actor"
    assert event["source_type"] == "daemon"


def test_item_create_resolves_track_server_side(conn, active_sprint):
    app = _application(store=conn, backend=db)
    result = app.invoke(
        "work.item.create",
        {"sprint_id": active_sprint["id"], "track_name": "served", "title": "Created",
         "description": "Implementation scope", "priority": 2},
        _context(actor="authenticated-actor"),
    )
    assert result["track_name"] == "served"
    assert result["item"]["title"] == "Created"
    assert result["item"]["priority"] == 2
    assert db.list_tracks(conn, active_sprint["id"])[0]["name"] == "served"


def test_sprint_create_is_scoped_to_the_authenticated_repository(conn):
    app = _application(store=conn, backend=db)
    result = app.invoke(
        "work.sprint.create",
        {"name": "Dispatch", "goal": "Supervised dispatch", "status": "active"},
        _context(actor="authorized-operator"),
    )
    assert result["repo_id"] == "test-repo"
    assert result["sprint"]["name"] == "Dispatch"
    assert result["sprint"]["status"] == "active"


def test_click_next_work_and_application_handler_share_backend_semantics(
    conn, runner, active_sprint
):
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    ready_id = db.create_work_item(
        conn, active_sprint["id"], track, "Ready", priority=1
    )
    blocker_id = db.create_work_item(conn, active_sprint["id"], track, "Blocker")
    waiting_id = db.create_work_item(conn, active_sprint["id"], track, "Waiting")
    db.add_dep(conn, blocker_id, waiting_id)
    backlog_id = db.create_sprint(conn, "Backlog", status="planned", kind="backlog")
    backlog_track = db.get_or_create_track(conn, backlog_id, "served")
    db.create_work_item(conn, backlog_id, backlog_track, "Not direct next-work")

    app = _application(store=conn, backend=db)
    context = _context()
    context.identity.authorities = frozenset({"work:claim", "work:lifecycle"})
    payload = app.invoke("work.read.next-work", {}, context)
    result = runner.invoke(cli, ["next-work", "--json"])

    assert result.exit_code == 0
    cli_ready = json.loads(result.output)
    assert payload["ready_items"] == cli_ready
    assert [item["id"] for item in cli_ready] == [ready_id, blocker_id]

    project = ProjectWorkApplication(
        "vuoro",
        (ProjectMemberApplication("test-repo", app),),
        canonical_binding={
            "project_id": "vuoro",
            "backlog_repos": ["test-repo"],
        },
    )
    project_payload = project.invoke(
        "work.project.next-work",
        {},
        _context(repo_ids=frozenset({"test-repo"})),
    )
    assert [item["title"] for item in project_payload["ready_items"]] == [
        "Not direct next-work"
    ]
    assert project_payload["graph_ready"] is True
    assert project_payload["dispatch_admissible"] == "unknown"
    assert project_payload["dispatch_reason"] == "dispatch-context-required"

    explained = project.invoke(
        "work.project.next-work-explain", {}, _context(repo_ids=frozenset({"test-repo"}))
    )
    assert explained["explanation"] == {
        "canonical_member_order": ["test-repo"],
        "authorization_checked_before_member_reads": True,
        "unavailable_members": [],
    }

    project_items = project.invoke(
        "work.project.items",
        {"status": "pending"},
        _context(repo_ids=frozenset({"test-repo"})),
    )
    assert {item["title"] for item in project_items["items"]} == {
        "Ready",
        "Blocker",
        "Waiting",
        "Not direct next-work",
    }


def test_next_work_explain_is_one_application_aggregate(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    ready_id = db.create_work_item(conn, active_sprint["id"], track, "Ready")
    blocker_id = db.create_work_item(conn, active_sprint["id"], track, "Blocker")
    waiting_id = db.create_work_item(conn, active_sprint["id"], track, "Waiting")
    db.add_dep(conn, blocker_id, waiting_id)

    payload = _application(store=conn, backend=db).invoke(
        "work.read.next-work-explain", {"sprint_id": active_sprint["id"]}, _context()
    )

    assert payload["contract_version"] == "2"
    assert [item["id"] for item in payload["ready_items"]] == [ready_id, blocker_id]
    assert payload["dependency_waiting_items"][0]["id"] == waiting_id
    assert payload["next_action"]["kind"] == "unblock-dependent-work"
    assert payload["recommended_command_bundle"]["bundle_version"] == "1"


def _checkpoint_note(conn, sprint_id, item_id, *, detail="checkpoint", **payload_extra):
    payload = {"summary": "checkpoint", "detail": detail, **payload_extra}
    return db.create_event(
        conn, sprint_id, "predecessor-session", "lane.checkpoint",
        work_item_id=item_id, payload=payload,
    )


def _backdate_event(conn, event_id, created_at):
    conn.execute("UPDATE event SET created_at = ? WHERE id = ?", (created_at, event_id))
    conn.commit()


class TestCheckpointedUnackedBucket:
    """Ack-join computation (agentops #2450 / #2474): docs/plans/2450-s6-ledger-checkpoint.md."""

    def test_unacked_checkpoint_is_included(self, conn, active_sprint):
        track = db.get_or_create_track(conn, active_sprint["id"], "served")
        item_id = db.create_work_item(conn, active_sprint["id"], track, "Interrupted")
        note_id = _checkpoint_note(conn, active_sprint["id"], item_id, detail="validated: x")

        payload = _application(store=conn, backend=db).invoke(
            "work.read.next-work-explain", {"sprint_id": active_sprint["id"]}, _context()
        )

        assert payload["summary"]["checkpointed_unacked"] == 1
        [entry] = payload["checkpointed_unacked"]
        assert entry["item_id"] == item_id
        assert entry["checkpoint_note_id"] == note_id
        assert entry["stale"] is False

    def test_acked_by_dispatch_citing_note_id_is_excluded(self, conn, active_sprint):
        track = db.get_or_create_track(conn, active_sprint["id"], "served")
        item_id = db.create_work_item(conn, active_sprint["id"], track, "Picked up")
        note_id = _checkpoint_note(conn, active_sprint["id"], item_id)
        db.create_event(
            conn, active_sprint["id"], "successor-session", "lane.dispatch",
            work_item_id=item_id,
            payload={"summary": "pickup", "detail": f"resuming checkpoint note #{note_id}"},
        )

        payload = _application(store=conn, backend=db).invoke(
            "work.read.next-work-explain", {"sprint_id": active_sprint["id"]}, _context()
        )

        assert payload["summary"]["checkpointed_unacked"] == 0
        assert payload["checkpointed_unacked"] == []

    def test_acked_by_explicit_ack_note_is_excluded(self, conn, active_sprint):
        track = db.get_or_create_track(conn, active_sprint["id"], "served")
        item_id = db.create_work_item(conn, active_sprint["id"], track, "Picked up")
        _checkpoint_note(conn, active_sprint["id"], item_id)
        db.create_event(
            conn, active_sprint["id"], "successor-session", "lane.checkpoint.ack",
            work_item_id=item_id, payload={"summary": "ack"},
        )

        payload = _application(store=conn, backend=db).invoke(
            "work.read.next-work-explain", {"sprint_id": active_sprint["id"]}, _context()
        )

        assert payload["summary"]["checkpointed_unacked"] == 0
        assert payload["checkpointed_unacked"] == []

    def test_stale_by_24h_checkpoint_still_reported_unacked_but_flagged_stale(self, conn, active_sprint):
        track = db.get_or_create_track(conn, active_sprint["id"], "served")
        item_id = db.create_work_item(conn, active_sprint["id"], track, "Stale")
        note_id = _checkpoint_note(conn, active_sprint["id"], item_id)
        _backdate_event(conn, note_id, "2020-01-01T00:00:00Z")

        payload = _application(store=conn, backend=db).invoke(
            "work.read.next-work-explain", {"sprint_id": active_sprint["id"]}, _context()
        )

        assert payload["summary"]["checkpointed_unacked"] == 1
        [entry] = payload["checkpointed_unacked"]
        assert entry["checkpoint_note_id"] == note_id
        assert entry["stale"] is True
        assert entry["age_hours"] > 24

    def test_ack_evidence_event_id_also_satisfies_the_join(self, conn, active_sprint):
        track = db.get_or_create_track(conn, active_sprint["id"], "served")
        item_id = db.create_work_item(conn, active_sprint["id"], track, "Picked up by field")
        note_id = _checkpoint_note(conn, active_sprint["id"], item_id)
        db.create_event(
            conn, active_sprint["id"], "successor-session", "lane.review",
            work_item_id=item_id,
            payload={"summary": "review", "evidence_event_id": note_id},
        )

        payload = _application(store=conn, backend=db).invoke(
            "work.read.next-work-explain", {"sprint_id": active_sprint["id"]}, _context()
        )

        assert payload["checkpointed_unacked"] == []

    def test_only_the_newest_checkpoint_per_item_is_considered(self, conn, active_sprint):
        track = db.get_or_create_track(conn, active_sprint["id"], "served")
        item_id = db.create_work_item(conn, active_sprint["id"], track, "Re-checkpointed")
        first_note_id = _checkpoint_note(conn, active_sprint["id"], item_id, detail="first")
        db.create_event(
            conn, active_sprint["id"], "successor-session", "lane.dispatch",
            work_item_id=item_id,
            payload={"summary": "pickup", "detail": f"resuming checkpoint note #{first_note_id}"},
        )
        second_note_id = _checkpoint_note(conn, active_sprint["id"], item_id, detail="second")

        payload = _application(store=conn, backend=db).invoke(
            "work.read.next-work-explain", {"sprint_id": active_sprint["id"]}, _context()
        )

        assert payload["summary"]["checkpointed_unacked"] == 1
        assert payload["checkpointed_unacked"][0]["checkpoint_note_id"] == second_note_id


def test_item_projection_and_status_precheck_are_owner_reads(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "context")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Context item")
    app = _application(store=conn, backend=db)

    read = app.invoke("work.read.item", {"item_id": item_id}, _context())
    projected = app.invoke(
        "work.read.item-projection", {"item_id": item_id}, _context()
    )
    revision = read["item"]["status_revision"]

    assert projected["projection"]["revision"] == revision
    assert app.invoke(
        "work.validate.item-status-mutation",
        {"item_id": item_id, "expected_revision": revision},
        _context(),
    )["allowed"] is True
    assert app.invoke(
        "work.validate.item-status-mutation",
        {"item_id": item_id, "expected_revision": None},
        _context(),
    )["allowed"] is False


def test_authority_handlers_enforce_actor_basis_and_idempotency_before_backend():
    calls = []
    app = _application(calls=calls)
    record = _record(
        "item.transition",
        sequence=1,
        record_class=contracts.RecordClass.AUTHORITY_COMMAND.value,
        basis_revision="item:1:pending",
    )
    arguments = {"record": record_to_dict(record)}

    with pytest.raises(ApplicationRejection) as wrong_actor:
        app.invoke(
            "work.lifecycle.arbitrate",
            arguments,
            _context(
                actor="someone-else",
                basis_revision=record.basis_revision,
                idempotency_key=record.event_id,
            ),
        )
    assert wrong_actor.value.code == "actor-mismatch"

    with pytest.raises(ApplicationRejection) as wrong_basis:
        app.invoke(
            "work.lifecycle.arbitrate",
            arguments,
            _context(idempotency_key=record.event_id, basis_revision="stale"),
        )
    assert wrong_basis.value.code == "basis-revision-mismatch"

    with pytest.raises(ApplicationRejection) as wrong_key:
        app.invoke(
            "work.lifecycle.arbitrate",
            arguments,
            _context(idempotency_key="other", basis_revision=record.basis_revision),
        )
    assert wrong_key.value.code == "idempotency-key-mismatch"
    assert calls == []

    accepted = app.invoke(
        "work.lifecycle.arbitrate",
        arguments,
        _context(idempotency_key=record.event_id, basis_revision=record.basis_revision),
    )
    retried = app.invoke(
        "work.lifecycle.arbitrate",
        arguments,
        _context(idempotency_key=record.event_id, basis_revision=record.basis_revision),
    )
    assert accepted["outcome"] == "accepted"
    assert accepted["duplicate"] is False
    assert retried == {**accepted, "duplicate": True}


def test_reservation_actor_binding_rejects_before_backend(conn, active_sprint):
    calls = []
    track = db.get_or_create_track(conn, active_sprint["id"], "reservation-actor")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Reserved")
    app = _application(store=conn, backend=db, calls=calls)

    with pytest.raises(ApplicationRejection) as rejected:
        app.invoke(
            "work.reservation.reserve",
            {"item_id": item_id, "actor": "different-agent", "session_id": "session-1"},
            _context(actor="served-test"),
        )

    assert rejected.value.code == "actor-mismatch"
    # agentops #2422: name both the given and the authenticated actor.
    assert "given 'different-agent'" in rejected.value.message
    assert "authenticated 'served-test'" in rejected.value.message
    assert calls == []


def test_reservation_release_binds_actor_to_the_authenticated_identity(conn, active_sprint):
    """A released reservation must not be attributable to an unauthenticated actor.

    `release_reservation` writes the supplied actor as the `reservation.released`
    event actor, so an unvalidated value lands in the durable work record as the
    party that released. Before this bound, any principal authorized for the
    repository could name any string and have it recorded -- verified in
    production on 2026-08-29 against scribectl item #2326, where
    `--actor not-my-identity` released a reservation held by `workstation-vuoro`
    and was recorded as event #2620.
    """
    track = db.get_or_create_track(conn, active_sprint["id"], "reservation-release-actor")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Released")
    app = _application(store=conn, backend=db)
    reserved = app.invoke(
        "work.reservation.reserve",
        {"item_id": item_id, "actor": "holder", "session_id": "session-1"},
        _context(actor="holder"),
    )
    reservation_id = reserved["reservation"]["id"]

    with pytest.raises(ApplicationRejection) as rejected:
        app.invoke(
            "work.reservation.release",
            {"reservation_id": reservation_id, "actor": "not-my-identity"},
            _context(actor="holder"),
        )
    assert rejected.value.code == "actor-mismatch"
    assert db.get_reservation(conn, reservation_id)["state"] == "active"

    # Omitting the actor attributes the release to the authenticated identity,
    # not to whoever originally reserved it.
    released = app.invoke(
        "work.reservation.release",
        {"reservation_id": reservation_id},
        _context(actor="holder"),
    )
    assert released["reservation"]["state"] == "released"


def test_click_free_reservation_reserve_matches_cli_state_flow(conn, runner, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "reservation-reserve")
    app_item = db.create_work_item(conn, active_sprint["id"], track, "Application")
    cli_item = db.create_work_item(conn, active_sprint["id"], track, "CLI")
    app = _application(store=conn, backend=db)
    shared = {
        "actor": "worker",
        "session_id": "thread-1",
        "correlation_ref": "actionq:job-1",
    }

    served = app.invoke(
        "work.reservation.reserve", {"item_id": app_item, **shared}, _context(actor="worker")
    )
    cli_result = runner.invoke(
        cli,
        [
            "reservation",
            "reserve",
            "--item-id",
            str(cli_item),
            "--actor",
            "worker",
            "--session-id",
            "thread-1",
            "--correlation-ref",
            "actionq:job-1",
            "--json",
        ],
    )

    assert cli_result.exit_code == 0, cli_result.output
    local = json.loads(cli_result.output)
    for result in (served, local):
        reservation = result["reservation"] if "reservation" in result else result
        assert reservation["actor"] == "worker"
        assert reservation["session_id"] == "thread-1"
        assert reservation["correlation_ref"] == "actionq:job-1"

def test_served_execution_reservation_freezes_explicit_protected_contract(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "protected-contract")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Protected proof")
    app = _application(store=conn, backend=db)
    item = app.invoke("work.read.item", {"item_id": item_id}, _context())["item"]
    args = dict(item_id=item_id, actor="served-test", session_id="contract-proof",
        expected_revision=item["edit_revision"],
        acceptance_contract={"review_required": True, "effect_verification_required": True})
    result = app.invoke("work.reservation.reserve", args, _context())
    release = app.invoke("work.read.release", {"item_id": item_id}, _context())["release"]
    assert release["release_digest"] == result["reservation"]["release_digest"]
    assert release["acceptance_contract"] == args["acceptance_contract"]
    schema = next(c.input_schema for c in WORK_OPERATION_CONTRACTS if c.name == "work.reservation.reserve")
    jsonschema.validate(args, schema)


@pytest.mark.parametrize("change", ["missing-basis", "observation", "invalid-contract", "null-contract", "stale-basis"])
def test_explicit_contract_refuses_invalid_or_unseen_basis_without_freezing_release(conn, active_sprint, change):
    track = db.get_or_create_track(conn, active_sprint["id"], "protected-contract-refusal")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Unchanged proof")
    app = _application(store=conn, backend=db)
    item = app.invoke("work.read.item", {"item_id": item_id}, _context())["item"]
    args = dict(item_id=item_id, actor="served-test", session_id="contract-refusal",
        expected_revision=item["edit_revision"],
        acceptance_contract={"effect_verification_required": True})
    if change == "missing-basis": del args["expected_revision"]
    if change == "observation": args["role"] = "observation"
    if change == "invalid-contract": args["acceptance_contract"]["effect_verification_required"] = "true"
    if change == "null-contract": args["acceptance_contract"] = None
    if change == "stale-basis": args["expected_revision"] = args["expected_revision"].replace("@description:v0", "@description:v1")
    with pytest.raises(ApplicationRejection):
        app.invoke("work.reservation.reserve", args, _context())
    assert db.list_reservations(conn, item_id) == []
    assert db.current_release(conn, item_id) is None
    assert app.invoke("work.read.item", {"item_id": item_id}, _context())["item"] == item


def test_second_reservation_coexists_and_is_reported_as_a_conflict(conn, active_sprint):
    """The default is coexistence: the ledger records both and says so.

    Refusing the second session would not stop it working -- it would only
    stop it being visible -- so a conflict is surfaced, not enforced.
    """
    track = db.get_or_create_track(conn, active_sprint["id"], "reservation-overlap")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Shared")
    app = _application(store=conn, backend=db)

    first = app.invoke(
        "work.reservation.reserve",
        {"item_id": item_id, "actor": "first-owner", "session_id": "session-1"},
        _context(actor="first-owner"),
    )
    second = app.invoke(
        "work.reservation.reserve",
        {"item_id": item_id, "actor": "second-owner", "session_id": "session-2"},
        _context(actor="second-owner"),
    )

    assert first["reservation"]["conflict"] is False
    assert second["reservation"]["conflict"] is True
    assert second["reservation"]["conflict_severity"] == "warning"
    assert [row["id"] for row in second["reservation"]["conflicting_reservations"]] == [
        first["reservation"]["id"]
    ]
    assert {row["state"] for row in db.list_reservations(conn, item_id, active_only=False)} == {"active"}


def test_verification_beside_execution_is_an_informational_overlap(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "reservation-roles")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Reviewed")
    app = _application(store=conn, backend=db)

    app.invoke(
        "work.reservation.reserve",
        {"item_id": item_id, "actor": "first-owner", "session_id": "session-1"},
        _context(actor="first-owner"),
    )
    reviewer = app.invoke(
        "work.reservation.reserve",
        {"item_id": item_id, "actor": "second-owner", "session_id": "session-2", "role": "verification"},
        _context(actor="second-owner"),
    )

    assert reviewer["reservation"]["conflict"] is True
    assert reviewer["reservation"]["conflict_severity"] == "informational"


def test_interrupt_existing_is_a_deliberate_takeover(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "reservation-takeover")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Reacquire")
    app = _application(store=conn, backend=db)

    first = app.invoke(
        "work.reservation.reserve",
        {"item_id": item_id, "actor": "first-owner", "session_id": "session-1"},
        _context(actor="first-owner"),
    )
    second = app.invoke(
        "work.reservation.reserve",
        {"item_id": item_id, "actor": "replacement-owner", "session_id": "session-2",
         "interrupt_existing": True},
        _context(actor="replacement-owner"),
    )
    history = db.list_reservations(conn, item_id, active_only=False)
    assert [reservation["state"] for reservation in history] == ["active", "interrupted"]
    assert second["reservation"]["id"] == history[0]["id"]
    assert second["reservation"]["conflict"] is False
    assert db.get_reservation(conn, first["reservation"]["id"])["interruption_reason"] == (
        "interrupted by replacement-owner (session-2)"
    )


def test_item_note_records_an_event_bound_to_the_authenticated_actor_not_arguments(
    conn, active_sprint
):
    track = db.get_or_create_track(conn, active_sprint["id"], "notes")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Note target")
    app = _application(store=conn, backend=db)

    result = app.invoke(
        "work.item.note",
        {
            "item_id": item_id,
            "note_type": "decision",
            "summary": "Chose the served path",
            "detail": "See #1220 evidence.",
            "tags": ["served", "note"],
        },
        _context(actor="authenticated-actor"),
    )

    assert result["item_id"] == item_id
    assert result["note_type"] == "decision"
    assert result["summary"] == "Chose the served path"
    events = db.list_events(conn, active_sprint["id"])
    recorded = next(e for e in events if e["id"] == result["event_id"])
    assert recorded["event_type"] == "decision"
    assert recorded["work_item_id"] == item_id
    assert recorded["actor"] == "authenticated-actor"
    payload = json.loads(recorded["payload"])
    assert payload["summary"] == "Chose the served path"
    assert payload["detail"] == "See #1220 evidence."
    assert payload["tags"] == ["served", "note"]


def test_item_note_rejects_a_missing_item_before_any_write(conn):
    app = _application(store=conn, backend=db)
    with pytest.raises(ApplicationRejection) as rejected:
        app.invoke(
            "work.item.note",
            {"item_id": 999999, "note_type": "decision", "summary": "no such item"},
            _context(actor="worker"),
        )
    assert rejected.value.code == "item-not-found"


def test_lane_checkpoint_note_carries_the_s6_ledger_payload_fields(conn, active_sprint):
    """agentops#2473: a lane.checkpoint note carries release_digest,
    worktree_host, predecessor_session, and acked_by as payload keys (see
    docs/plans/2450-s6-ledger-checkpoint.md's field table)."""

    track = db.get_or_create_track(conn, active_sprint["id"], "checkpoints")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Checkpoint target")
    app = _application(store=conn, backend=db)

    result = app.invoke(
        "work.item.note",
        {
            "item_id": item_id,
            "note_type": "lane.checkpoint",
            "summary": "Interrupted mid-slice",
            "detail": "validated: helper wired; rejected: none; next_action: add tests",
            "git_branch": "wt/2473-checkpoint-fields",
            "git_sha": "a" * 40,
            "git_worktree": "/projects/dev/_wt/sprintctl-2473-checkpoint-fields",
            "release_digest": "b" * 64,
            "worktree_host": "devbox:/projects/dev/_wt/sprintctl-2473-checkpoint-fields",
            "predecessor_session": "session-2473",
            "acked_by": None,
        },
        _context(actor="authenticated-actor"),
    )

    events = db.list_events(conn, active_sprint["id"])
    recorded = next(e for e in events if e["id"] == result["event_id"])
    payload = json.loads(recorded["payload"])
    assert payload["release_digest"] == "b" * 64
    assert payload["worktree_host"] == "devbox:/projects/dev/_wt/sprintctl-2473-checkpoint-fields"
    assert payload["predecessor_session"] == "session-2473"
    assert "acked_by" not in payload  # unset (None) stays absent, not null


def test_lane_checkpoint_note_without_the_new_fields_still_parses(conn, active_sprint):
    """Backwards compatibility: a lane.checkpoint note written before S6 (no
    release_digest/worktree_host/predecessor_session/acked_by keys) is still
    a valid note -- the new fields are optional/absent, not required."""

    track = db.get_or_create_track(conn, active_sprint["id"], "checkpoints")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Old-shape checkpoint")
    app = _application(store=conn, backend=db)

    result = app.invoke(
        "work.item.note",
        {
            "item_id": item_id,
            "note_type": "lane.checkpoint",
            "summary": "Old-shape checkpoint",
            "git_branch": "wt/old",
            "git_sha": "c" * 40,
            "git_worktree": "/projects/dev/_wt/old",
        },
        _context(actor="authenticated-actor"),
    )

    events = db.list_events(conn, active_sprint["id"])
    recorded = next(e for e in events if e["id"] == result["event_id"])
    payload = json.loads(recorded["payload"])
    assert payload["git_branch"] == "wt/old"
    for field in ("release_digest", "worktree_host", "predecessor_session", "acked_by"):
        assert payload.get(field) is None


def test_item_edit_is_cas_protected_and_appends_authenticated_audit(
    conn, active_sprint, monkeypatch
):
    track = db.get_or_create_track(conn, active_sprint["id"], "edit")
    item_id = db.create_work_item(
        conn, active_sprint["id"], track, "Editable", "Original scope"
    )
    blocker_id = db.create_work_item(
        conn, active_sprint["id"], track, "Edit blocker", "Blocker scope"
    )
    db.add_ref(conn, item_id, "doc", "docs/edit-contract.md", "edit-contract")
    db.add_dep(conn, blocker_id, item_id)
    reservation = db.reserve(
        conn, item_id, actor="reservation-owner", session_id="session-edit", role="inspect"
    )
    reservation_id = reservation["id"]
    persisted_reservation_before = dict(
        conn.execute("SELECT * FROM reservation WHERE id = ?", (reservation_id,)).fetchone()
    )
    persisted_events_before = db.list_events(conn, active_sprint["id"])
    app = _application(store=conn, backend=db)

    class FrozenDateTime(datetime):
        current: datetime

        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return cls.current.replace(tzinfo=None)
            return cls.current.astimezone(tz)

    last_activity = datetime.fromisoformat(
        persisted_reservation_before["last_activity_at"].replace("Z", "+00:00")
    )
    FrozenDateTime.current = last_activity + timedelta(milliseconds=500)
    monkeypatch.setattr(reservation_model, "datetime", FrozenDateTime)
    before = app.invoke("work.read.item", {"item_id": item_id}, _context())
    assert before["active_reservations"][0]["activity_age_seconds"] == 0
    revision = before["item"]["edit_revision"]
    prior_event_ids = [event["id"] for event in before["events"]]

    edited = app.invoke(
        "work.item.edit",
        {
            "item_id": item_id,
            "description": "Corrected scope",
            "expected_revision": revision,
        },
        _context(actor="authenticated-editor"),
    )

    assert edited["item"]["id"] == item_id
    assert edited["item_id"] == item_id
    assert edited["event_id"] > 0
    assert edited["actor"] == "authenticated-editor"
    assert edited["item"]["description"] == "Corrected scope"
    assert edited["previous_revision"] == revision
    assert edited["revision"] != revision
    # This value is computed from the current clock when a reservation is
    # displayed; advancing this test clock deterministically crosses one
    # second without changing any persisted row.
    FrozenDateTime.current = last_activity + timedelta(seconds=1, milliseconds=500)
    after = app.invoke("work.read.item", {"item_id": item_id}, _context())
    assert after["active_reservations"][0]["activity_age_seconds"] == 1

    def without_activity_age(reservations):
        return [
            {key: value for key, value in row.items() if key != "activity_age_seconds"}
            for row in reservations
        ]

    assert after["item"]["aggregate_uuid"] == before["item"]["aggregate_uuid"]
    assert after["item"]["edit_revision"] == edited["revision"]
    assert after["item"]["title"] == before["item"]["title"]
    assert after["item"]["status"] == before["item"]["status"]
    assert without_activity_age(after["active_reservations"]) == without_activity_age(
        before["active_reservations"]
    )
    assert after["active_reservations"][0]["stale"] is before["active_reservations"][0]["stale"]
    persisted_reservation_after = dict(
        conn.execute("SELECT * FROM reservation WHERE id = ?", (reservation_id,)).fetchone()
    )
    assert persisted_reservation_after == persisted_reservation_before
    persisted_events_after = db.list_events(conn, active_sprint["id"])
    persisted_events_after_by_id = {event["id"]: event for event in persisted_events_after}
    assert {
        event_id: persisted_events_after_by_id[event_id]
        for event_id in (event["id"] for event in persisted_events_before)
    } == {event["id"]: event for event in persisted_events_before}
    assert after["refs"] == before["refs"]
    assert after["deps"] == before["deps"]
    assert prior_event_ids == [
        event["id"] for event in after["events"] if event["id"] in prior_event_ids
    ]
    audit = next(event for event in persisted_events_after if event["id"] == edited["event_id"])
    assert audit["event_type"] == contracts.ITEM_EDITED_EVENT_TYPE
    assert audit["actor"] == "authenticated-editor"
    payload = json.loads(audit["payload"])
    assert payload["previous_revision"] == revision
    assert payload["revision"] == edited["revision"]
    assert set(payload) == {
        "summary",
        "field",
        "previous_description",
        "description",
        "previous_revision",
        "revision",
    }

    with pytest.raises(ApplicationRejection) as stale:
        app.invoke(
            "work.item.edit",
            {
                "item_id": item_id,
                "description": "Stale overwrite",
                "expected_revision": revision,
            },
            _context(actor="other-editor"),
        )
    assert stale.value.code == "item-edit-conflict"
    assert stale.value.http_status == 409
    assert db.get_work_item(conn, item_id)["description"] == "Corrected scope"
    assert db.list_events(conn, active_sprint["id"]) == persisted_events_after
    assert dict(
        conn.execute("SELECT * FROM reservation WHERE id = ?", (reservation_id,)).fetchone()
    ) == persisted_reservation_before

    with pytest.raises(ApplicationRejection) as noop:
        app.invoke(
            "work.item.edit",
            {
                "item_id": item_id,
                "description": "Corrected scope",
                "expected_revision": edited["revision"],
            },
            _context(actor="authenticated-editor"),
        )
    assert noop.value.code == "item-edit-rejected"
    assert db.list_events(conn, active_sprint["id"]) == persisted_events_after


def test_item_edit_distinguishes_missing_item_and_required_revision(
    conn, active_sprint
):
    app = _application(store=conn, backend=db)
    with pytest.raises(ApplicationRejection) as missing:
        app.invoke(
            "work.item.edit",
            {
                "item_id": 999999,
                "description": "Corrected scope",
                "expected_revision": (
                    "item:00000000-0000-4000-8000-000000000000"
                    "@description:v0@sha256:" + "0" * 64
                ),
            },
            _context(),
        )
    assert missing.value.code == "item-not-found"
    assert missing.value.http_status == 404

    track = db.get_or_create_track(conn, active_sprint["id"], "edit")
    item_id = db.create_work_item(
        conn, active_sprint["id"], track, "Editable", "Scope"
    )
    with pytest.raises(ApplicationRejection) as invalid:
        app.invoke(
            "work.item.edit",
            {"item_id": item_id, "description": "Corrected scope"},
            _context(),
        )
    assert invalid.value.code == "invalid-arguments"

    with pytest.raises(ApplicationRejection) as malformed:
        app.invoke(
            "work.item.edit",
            {
                "item_id": item_id,
                "description": "Corrected scope",
                "expected_revision": "not-a-revision",
            },
            _context(),
        )
    assert malformed.value.code == "invalid-arguments"
    assert malformed.value.http_status == 422


def test_item_priority_sets_and_clears(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "priority")
    item_id = db.create_work_item(
        conn, active_sprint["id"], track, "Prioritizable", "Scope"
    )
    app = _application(store=conn, backend=db)

    set_result = app.invoke(
        "work.item.priority", {"item_id": item_id, "priority": 5}, _context()
    )
    assert set_result["item"]["id"] == item_id
    assert set_result["item"]["priority"] == 5
    assert db.get_work_item(conn, item_id)["priority"] == 5

    cleared_result = app.invoke(
        "work.item.priority", {"item_id": item_id, "priority": None}, _context()
    )
    assert cleared_result["item"]["priority"] is None
    assert db.get_work_item(conn, item_id)["priority"] is None


def test_item_priority_rejects_out_of_range_value(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "priority")
    item_id = db.create_work_item(
        conn, active_sprint["id"], track, "Prioritizable", "Scope"
    )
    app = _application(store=conn, backend=db)

    with pytest.raises(ApplicationRejection) as invalid:
        app.invoke(
            "work.item.priority", {"item_id": item_id, "priority": 10}, _context()
        )
    assert invalid.value.code == "invalid-arguments"
    assert invalid.value.http_status == 422
    assert db.get_work_item(conn, item_id)["priority"] is None


def test_item_priority_missing_item_rejected(conn, active_sprint):
    app = _application(store=conn, backend=db)
    with pytest.raises(ApplicationRejection) as missing:
        app.invoke(
            "work.item.priority", {"item_id": 999999, "priority": 3}, _context()
        )
    assert missing.value.code == "item-not-found"
    assert missing.value.http_status == 404


def test_generic_event_add_cannot_forge_an_item_edit_audit(conn, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "edit")
    item_id = db.create_work_item(
        conn, active_sprint["id"], track, "Forgery target", "Original scope"
    )
    app = _application(store=conn, backend=db)

    with pytest.raises(ApplicationRejection) as forged:
        app.invoke(
            "work.event.add",
            {
                "sprint_id": active_sprint["id"],
                "work_item_id": item_id,
                "event_type": contracts.ITEM_EDITED_EVENT_TYPE,
                "source_type": "actor",
                "payload": {"summary": "forged"},
                "actor": "forged-client-actor",
            },
            _context(actor="authenticated-caller"),
        )

    assert forged.value.code == "event-rejected"
    assert "reserved; use the item edit operation" in forged.value.message
    assert db.list_events(conn, active_sprint["id"]) == []


def test_batch_is_content_bound_idempotent_and_preserves_producer_order():
    calls = []
    app = _application(calls=calls)
    records = [
        _record(
            "note.recorded",
            sequence=1,
            record_class=contracts.RecordClass.OBSERVATION.value,
        ),
        _record(
            "item.transition",
            sequence=2,
            record_class=contracts.RecordClass.AUTHORITY_COMMAND.value,
            basis_revision="item:1:pending",
        ),
        _record(
            "work.completed",
            sequence=3,
            record_class=contracts.RecordClass.OBSERVATION.value,
        ),
    ]
    arguments = {"records": [record_to_dict(record) for record in records]}
    context = _context(
        basis_revision="item:1:pending",
        idempotency_key=batch_idempotency_key(records),
    )

    first = app.invoke("work.batch.apply", arguments, context)
    second = app.invoke("work.batch.apply", arguments, context)

    expected_calls = [
        ("test-repo", "ingest", [records[0].event_id]),
        ("test-repo", "arbitrate", records[1].event_id, "served-test"),
        ("test-repo", "ingest", [records[2].event_id]),
    ]
    assert calls[:3] == expected_calls
    assert calls[3:] == expected_calls
    assert [row["event_id"] for row in first["results"]] == [
        record.event_id for record in records
    ]
    assert [row["duplicate"] for row in first["results"]] == [False, False, False]
    assert [row["duplicate"] for row in second["results"]] == [True, True, True]

    changed = records + [
        _record(
            "decision.recorded",
            sequence=4,
            record_class=contracts.RecordClass.OBSERVATION.value,
        )
    ]
    with pytest.raises(ApplicationRejection) as mismatch:
        app.invoke(
            "work.batch.apply",
            {"records": [record_to_dict(record) for record in changed]},
            context,
        )
    assert mismatch.value.code == "idempotency-key-mismatch"


def test_project_aggregates_use_canonical_binding_order_tags_and_partial_results(tmp_path):
    first_store = db.get_connection(tmp_path / "agentops.db")
    second_store = db.get_connection(tmp_path / "sprintctl.db")
    for store, name in ((first_store, "agentops"), (second_store, "sprintctl")):
        db.init_db(store)
        sprint_id = db.create_sprint(
            store, f"{name} backlog", "goal", None, None, "planned", kind="backlog"
        )
        track_id = db.get_or_create_track(store, sprint_id, "project")
        db.create_work_item(store, sprint_id, track_id, f"{name} ready")

    class SnapshotBackend:
        def __init__(self, unavailable=False):
            self.unavailable = unavailable
            self.snapshots = 0

        def repeatable_read_snapshot(self, store):
            from contextlib import nullcontext

            self.snapshots += 1
            if self.unavailable:
                raise RuntimeError("unavailable")
            return nullcontext(store)

        def __getattr__(self, name):
            return getattr(db, name)

    first_backend = SnapshotBackend()
    second_backend = SnapshotBackend(unavailable=True)
    project = ProjectWorkApplication(
        "vuoro",
        (
            ProjectMemberApplication("agentops", _application(store=first_store, backend=first_backend, repo_id="agentops")),
            ProjectMemberApplication("sprintctl", _application(store=second_store, backend=second_backend, repo_id="sprintctl")),
        ),
        canonical_binding={
            "project_id": "vuoro",
            "display_name": "Vuoro",
            "home_repo": "agentops",
            "backlog_repos": ["agentops", "sprintctl"],
        },
    )

    context = project.invoke(
        "work.project.context", {}, _context(repo_ids=frozenset({"agentops", "sprintctl"}))
    )
    assert context["project"]["display_name"] == "Vuoro"
    assert [row["origin_repo"] for row in context["repositories"]] == ["agentops", "sprintctl"]
    assert context["repositories"][1]["status"] == "unavailable"
    assert context["ready_items"][0]["origin_repo"] == "agentops"
    assert first_backend.snapshots == 1
    assert second_backend.snapshots == 1

    sprints = project.invoke(
        "work.project.sprints", {"include_backlog": True}, _context(repo_ids=frozenset({"agentops", "sprintctl"}))
    )
    assert [row["origin_repo"] for row in sprints["repositories"]] == ["agentops", "sprintctl"]
    assert [row["origin_repo"] for row in sprints["sprints"]] == ["agentops"]


def test_project_aggregates_fail_closed_without_canonical_binding():
    project = ProjectWorkApplication("vuoro", ())

    with pytest.raises(ApplicationRejection) as error:
        project.invoke("work.project.context", {}, _context())

    assert error.value.code == "canonical-project-binding-required"


def test_project_aggregates_reject_without_every_member_authorization():
    project = ProjectWorkApplication(
        "vuoro",
        (ProjectMemberApplication("agentops", _application(repo_id="agentops")),),
        canonical_binding={"project_id": "vuoro", "backlog_repos": ["agentops"]},
    )

    with pytest.raises(ApplicationRejection) as error:
        project.invoke(
            "work.project.sprints", {}, _context(repo_ids=frozenset())
        )

    assert error.value.code == "project-member-unauthorized"


def test_project_batch_requires_declared_order_and_retries_member_units():
    calls = []
    first = _application(repo_id="agentops", calls=calls)
    second = _application(repo_id="sprintctl", calls=calls)
    project = ProjectWorkApplication(
        "vuoro",
        (
            ProjectMemberApplication("agentops", first),
            ProjectMemberApplication("sprintctl", second),
        ),
    )
    first_record = _record(
        "note.recorded",
        sequence=1,
        record_class=contracts.RecordClass.OBSERVATION.value,
    )
    second_record = _record(
        "work.completed",
        sequence=2,
        record_class=contracts.RecordClass.OBSERVATION.value,
    )
    units = [("agentops", [first_record]), ("sprintctl", [second_record])]
    arguments = {
        "units": [
            {
                "origin_repo": origin_repo,
                "records": [record_to_dict(record) for record in records],
            }
            for origin_repo, records in units
        ]
    }
    context = _context(idempotency_key=project_batch_idempotency_key(units))

    result = project.invoke("work.project.batch", arguments, context)
    retried = project.invoke("work.project.batch", arguments, context)

    assert [row["origin_repo"] for row in result["results"]] == [
        "agentops",
        "sprintctl",
    ]
    assert [row["repo_id"] for row in result["results"]] == [
        "agentops",
        "sprintctl",
    ]
    assert [row["results"][0]["ingest_offset"] for row in result["results"]] == [
        1,
        1,
    ]
    assert [call[0] for call in calls] == [
        "agentops",
        "sprintctl",
        "agentops",
        "sprintctl",
    ]
    assert retried["results"][0]["results"][0]["duplicate"] is True

    reversed_arguments = {"units": list(reversed(arguments["units"]))}
    reversed_units = list(reversed(units))
    with pytest.raises(ApplicationRejection) as order:
        project.invoke(
            "work.project.batch",
            reversed_arguments,
            _context(idempotency_key=project_batch_idempotency_key(reversed_units)),
        )
    assert order.value.code == "project-order-mismatch"


def test_project_batch_validates_all_actor_bindings_before_any_member_mutation():
    calls = []
    first = _application(repo_id="agentops", calls=calls)
    second = _application(repo_id="sprintctl", calls=calls)
    project = ProjectWorkApplication(
        "vuoro",
        (
            ProjectMemberApplication("agentops", first),
            ProjectMemberApplication("sprintctl", second),
        ),
    )
    observation = _record(
        "note.recorded",
        sequence=20,
        record_class=contracts.RecordClass.OBSERVATION.value,
    )
    impersonated = _record(
        "item.transition",
        sequence=21,
        record_class=contracts.RecordClass.AUTHORITY_COMMAND.value,
        actor="nested-actor",
        basis_revision="item:1:pending",
    )
    units = [("agentops", [observation]), ("sprintctl", [impersonated])]
    arguments = {
        "units": [
            {
                "origin_repo": origin_repo,
                "records": [record_to_dict(record) for record in records],
            }
            for origin_repo, records in units
        ]
    }

    with pytest.raises(ApplicationRejection) as rejected:
        project.invoke(
            "work.project.batch",
            arguments,
            _context(idempotency_key=project_batch_idempotency_key(units)),
        )

    assert rejected.value.code == "actor-mismatch"
    assert calls == []



def test_reservation_read_catalog_contract_is_a_credential_free_read():
    contract = next(
        contract
        for contract in WORK_OPERATION_CONTRACTS
        if contract.name == "work.read.reservation"
    )
    assert contract.required_authority == "work:read"
    assert contract.execution_semantics == "read"
    assert contract.idempotency == "not-allowed"
    assert contract.input_schema["required"] == ["reservation_id"]


def test_reservation_read_returns_credential_free_snapshot(
    conn, active_sprint
):
    track = db.get_or_create_track(conn, active_sprint["id"], "served")
    item_id = db.create_work_item(conn, active_sprint["id"], track, "Reserved item")
    reservation = db.reserve(conn, item_id, actor="reservation-owner", session_id="session-a")

    app = _application(store=conn, backend=db)
    result = app.invoke(
        "work.read.reservation",
        {"reservation_id": reservation["id"]},
        _context(actor="context-reader"),
    )

    assert result["repo_id"] == "test-repo"
    assert result["reservation"]["work_item_id"] == item_id
    assert result["reservation"]["actor"] == "reservation-owner"
    assert "claim_token" not in json.dumps(result)


def test_reservation_read_missing_row_rejects_without_backend_mutation(conn):
    app = _application(store=conn, backend=db)

    with pytest.raises(ApplicationRejection) as rejected:
        app.invoke("work.read.reservation", {"reservation_id": 999}, _context())

    assert rejected.value.code == "reservation-not-found"
    assert rejected.value.http_status == 404


@pytest.mark.parametrize(
    "value",
    [
        "postgresql://sprintctl:hunter2-secret@db.internal:5432/sprintctl",
        "ghp_" + "A1b2C3d4" * 5,
        "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----",
    ],
)
def test_credential_shaped_values_are_refused_before_admission(conn, active_sprint, value):
    app = _application(store=conn, backend=db)

    with pytest.raises(ApplicationRejection) as refused:
        app.invoke(
            "work.event.add",
            {
                "sprint_id": active_sprint["id"],
                "event_type": "note",
                "source_type": "actor",
                "payload": {"text": f"deploy notes: {value}"},
            },
            _context(),
        )

    assert refused.value.code == "credential-shaped-value"
    assert refused.value.http_status == 422
    assert db.list_events(conn, active_sprint["id"]) == []


def test_placeholders_and_digests_are_not_credentials():
    for text in (
        "postgresql://<username>:<password>@vuoro-postgres-rw:5432/vuoro",
        "sha256:" + "a" * 64,
        "commit 0123456789abcdef0123456789abcdef01234567",
        "https://github.com/bayleafwalker/sprintctl/pull/58",
    ):
        assert contracts.credential_shape(text) is None


def test_q4_export_catalog_is_closed_readonly_and_requires_effect_read():
    from sprintctl import effect_intent
    contract = next(c for c in WORK_OPERATION_CONTRACTS
                    if c.name == effect_intent.OPERATION_EXPORT_PROPOSAL)
    assert contract.required_authority == effect_intent.AUTHORITY_GET
    assert contract.input_schema["additionalProperties"] is False
    assert set(contract.input_schema["properties"]) == {"intent_id", "intent_revision"}
    jsonschema.validate({"intent_id": "ei_" + "a" * 32, "intent_revision": 1}, contract.input_schema)
    for extra in ("repository", "workspace_id", "verification_ref", "origin"):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({"intent_id": "ei_" + "a" * 32,
                                 "intent_revision": 1, extra: "forged"}, contract.input_schema)


@pytest.mark.parametrize("operation", ["work.effect.export-proposal-v2", "work.effect.export-proposal-v4", "work.effect.basis-v1", "work.effect.basis-v2"])
def test_q4_export_sqlite_routing_refuses_authority_and_missing_pg(tmp_path, operation):
    from sprintctl import effect_intent
    conn = db.get_connection(tmp_path / "q4.sqlite")
    db.init_db(conn)
    app = WorkApplication(
        repo_id="repo-q4", store=conn, backend=db,
        ingest_records=lambda rows: [], arbitrate_command=lambda *a: None,
        list_records=lambda *a: [], list_decisions=lambda *a: [],
    )
    context = _context()
    context.identity.principal_id = "reader"
    context.identity.workspace_id = "workspace-q4"
    args = {"intent_id": "ei_" + "a" * 32, "intent_revision": 1}
    for authorities, expected in (
        (set(), "authority-required"),
        ({"work.effect.get"}, "authority-required"),
        ({"work.effect.get", "work:read"}, "unsupported-backend"),
    ):
        context.identity.authorities = frozenset(authorities)
        with pytest.raises(ApplicationRejection) as caught:
            app.invoke(operation, args, context)
        assert caught.value.code == expected
    conn.close()


@pytest.mark.parametrize("operation", ["work.effect.export-proposal-v2", "work.effect.export-proposal-v3", "work.effect.export-proposal-v4", "work.effect.basis-v1", "work.effect.basis-v2"])
def test_native_export_schemas_keep_closed_identical_requests_and_pg_only_routing(operation):
    contract = next(c for c in WORK_OPERATION_CONTRACTS if c.name == operation)
    assert contract.required_authority == "work.effect.get"
    assert contract.execution_semantics == "read" and contract.idempotency == "not-allowed"
    assert set(contract.input_schema["properties"]) == {"intent_id", "intent_revision"}
    assert contract.input_schema["additionalProperties"] is False


def test_effect_basis_request_is_exact_frozen_utf8_200_not_legacy_ascii_id():
    contract = next(c for c in WORK_OPERATION_CONTRACTS if c.name == "work.effect.basis-v1")
    assert contract.input_schema["properties"]["intent_id"] == {"type":"string", "minLength":1, "maxLength":200}
    jsonschema.validate({"intent_id":"é"*200, "intent_revision":1}, contract.input_schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"intent_id":"é"*201, "intent_revision":1}, contract.input_schema)


# Repository handlers audited as SELECT/pure computation; project reads use a
# different application and are intentionally outside this retry boundary.
_ADDITIONAL_READ_HANDLERS = {
    "work.run.invocation-receipt-get-v1": "_run_invocation_receipt_get",
    "work.run.continuation-delta-v1": "_read_run_continuation_delta",
    "work.effect.export-proposal-v2": "_export_effect_proposal",
    "work.effect.export-proposal-v3": "_export_effect_proposal_v3",
    "work.effect.export-proposal-v4": "_export_effect_proposal_v4",
    "work.effect.basis-v1": "_read_effect_basis",
    "work.effect.basis-v2": "_read_effect_basis_v2",
    "work.effect.acceptance-snapshot-v1": "_read_effect_acceptance_snapshot",
    "work.effect.preview-v1": "_effect_preview",
    "work.effect.list-accepted-v1": "_effect_list_accepted",
    "work.effect.attempt-get-v1": "_effect_attempt_get",
    "work.effect.state-v1": "_effect_state",
    "work.run.delegation-get-v1": "_run_delegation_get",
}


def test_repository_read_retry_classification_matches_the_owner_catalog():
    project_reads = {
        "work.project.context", "work.project.sprints", "work.project.items",
        "work.project.next-work", "work.project.next-work-explain", "work.project.dep.list-v1",
    }
    assert {c.name for c in WORK_OPERATION_CONTRACTS
            if c.name.startswith("work.project.") and c.execution_semantics == "read"} == project_reads
    for contract in WORK_OPERATION_CONTRACTS:
        if contract.name.startswith("work.project."):
            continue  # ProjectWorkApplication owns aggregate failure handling.
        assert WorkApplication._is_pure_read(contract.name) == (
            contract.execution_semantics == "read"), contract.name


def test_operator_request_refuses_before_storage_on_a_schema27_owner():
    stale = _RuntimeConnection("stale")
    app = _runtime_application(_RuntimeBackend(stale), lambda: _RuntimeConnection("unused"))
    app.store.remote_schema_version = 27
    app.backend.idempotent_write = lambda **_kwargs: pytest.fail("schema gate must run before storage")
    context = _context()
    context.identity.principal_id = "principal-1"
    context.identity.workspace_id = "workspace-1"
    context.identity.authorities = frozenset({"work:read"})

    with pytest.raises(ApplicationRejection) as rejected:
        app.invoke("work.request.get-v1", {"request_id": "req_01JBC3D4E5F6G7H8J9K0MNPQRS"}, context)

    assert (rejected.value.code, rejected.value.http_status) == ("owner-capability-unavailable", 503)


def test_human_attestation_requires_work_approve_without_reaching_storage():
    stale = _RuntimeConnection("stale")
    app = _runtime_application(_RuntimeBackend(stale), lambda: _RuntimeConnection("unused"))
    app.store.remote_schema_version = 28
    app.backend.idempotent_write = lambda **_kwargs: pytest.fail("attestation authority must be checked first")
    context = _context()
    context.identity.principal_id = "principal-1"
    context.identity.workspace_id = "workspace-1"
    context.identity.authorities = frozenset({"work:evidence"})

    with pytest.raises(ApplicationRejection) as rejected:
        app.invoke("work.request.attest-v1", {
            "request_id": "req_01JBC3D4E5F6G7H8J9K0MNPQRS", "expected_revision": 2,
            "statement": "The physical operation completed.",
            "performed_at": "2026-10-24T10:30:00Z", "idempotency_key": "attest-request-1",
        }, context)

    assert (rejected.value.code, rejected.value.http_status) == ("authority-required", 403)


@pytest.mark.parametrize("operation,handler_name", _ADDITIONAL_READ_HANDLERS.items())
@pytest.mark.parametrize("replacement_fails", [False, True])
def test_added_read_handlers_retry_once_and_never_report_unknown_write_outcome(
        monkeypatch, operation, handler_name, replacement_fails):
    stale = _RuntimeConnection("stale")
    fresh = _RuntimeConnection("fresh")
    app = _runtime_application(_RuntimeBackend(stale), lambda: fresh)
    app.store.remote_schema_version = 27
    calls = []

    def read(self, arguments, context):
        calls.append(self.store.conn)
        if self.store.conn is stale or replacement_fails:
            raise _AdminShutdown("administrative shutdown")
        return {"owner": "read-only-result"}

    monkeypatch.setattr(WorkApplication, handler_name, read)
    context = _context()
    contract = next(c for c in WORK_OPERATION_CONTRACTS if c.name == operation)
    context.identity.authorities = frozenset({contract.required_authority})
    if replacement_fails:
        with pytest.raises(ApplicationRejection) as rejected:
            app.invoke(operation, {}, context)
        assert rejected.value.http_status == 503
        assert "during this read; retry it" in rejected.value.message
        assert "idempotency" not in rejected.value.message
        assert app.store.conn is None
    else:
        assert app.invoke(operation, {}, context) == {"owner": "read-only-result"}
        assert app.store.conn is fresh
    assert calls == [stale, fresh]


def test_existing_write_retry_allowlist_remains_exact_and_requires_a_key():
    expected = {
        "work.lifecycle.arbitrate", "work.decision.record", "work.evidence.ingest",
        "work.batch.apply", "work.maintenance.prepare", "work.maintenance.transition",
        "work.maintenance.recovery-record", "work.maintenance.resource.prepare",
    }
    writes = {c.name for c in WORK_OPERATION_CONTRACTS
              if not c.name.startswith("work.project.") and c.execution_semantics != "read"}
    for operation in writes:
        assert WorkApplication._can_retry_after_admin_shutdown(
            operation, _context(idempotency_key="durable-key")) == (operation in expected), operation
        assert not WorkApplication._can_retry_after_admin_shutdown(operation, _context()), operation
