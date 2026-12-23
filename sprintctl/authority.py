"""Remote arbitration for durable sprintctl authority commands.

The retained SQLite/PostgreSQL command functions remain the default path.  This
module is the feature-flagged migration path: it admits one producer-authored
command, validates and applies its effect under PostgreSQL row locks, and
appends one immutable remote decision in the same transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Mapping
from uuid import NAMESPACE_URL, uuid4, uuid5

from . import contracts, decisions, outbox, pg, releases
from . import blockers as _blockers
from . import project_deps as _project_deps
from . import reservation as _reservation
from .db import (
    SPRINT_TRANSITIONS,
    VALID_TRANSITIONS,
    item_status_revision,
    sprint_status_revision,
)


AUTHORITY_COMMAND = contracts.RecordClass.AUTHORITY_COMMAND.value
REMOTE_DECISION = contracts.RecordClass.REMOTE_DECISION.value
_REMOTE_ACTOR = "sprintctl-remote-authority"
# PostgreSQL ``now()`` is transaction-scoped.  Authority workers can retain a
# read transaction between requests, so lease effects and liveness checks must
# use the database instant at the statement that admits the command.
_CLAIM_CLOCK_SQL = "statement_timestamp()"


class AuthorityCommandConflict(ValueError):
    """An immutable request identity was reused with different content."""


class AuthorityProtocolError(RuntimeError):
    """The durable journal is internally incomplete or contradictory."""


class _RejectedCommand(ValueError):
    def __init__(
        self,
        reason_code: str,
        detail: str,
        *,
        current_revision: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail
        self.current_revision = current_revision


@dataclass(frozen=True, slots=True)
class AuthorityDecision:
    request_event_id: str
    decision_event_id: str
    decision_ingest_offset: int
    decision_type: str
    outcome: str
    reason_code: str | None
    reason_detail: str | None
    effect: dict[str, Any]
    duplicate: bool = False

    @property
    def accepted(self) -> bool:
        return self.outcome == "accepted"

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_event_id": self.request_event_id,
            "decision_event_id": self.decision_event_id,
            "decision_ingest_offset": self.decision_ingest_offset,
            "decision_type": self.decision_type,
            "outcome": self.outcome,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "effect": json.loads(json.dumps(self.effect)),
            "duplicate": self.duplicate,
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iso(value: Any) -> str:
    normalized = pg._iso(value)
    if normalized is None:
        raise ValueError("revision timestamp is missing")
    return normalized


def item_revision(item: Mapping[str, Any]) -> str:
    # Status is the authority field for transition validity. Descriptions and
    # assignees may change without invalidating an otherwise current command;
    # dependency and claim state are revalidated separately under locks.
    return item_status_revision(dict(item))


def sprint_revision(sprint: Mapping[str, Any]) -> str:
    return sprint_status_revision(dict(sprint))




def _required_ref(envelope: contracts.AuthorityCommand, name: str) -> Any:
    value = envelope.refs.get(name)
    if value is None or value == "":
        raise _RejectedCommand("invalid-command", f"command ref {name!r} is required")
    return value


def _required_payload(envelope: contracts.AuthorityCommand, name: str) -> Any:
    value = envelope.payload.get(name)
    if value is None or value == "":
        raise _RejectedCommand("invalid-command", f"command payload {name!r} is required")
    return value


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise _RejectedCommand("invalid-command", f"{field} must be a positive integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise _RejectedCommand("invalid-command", f"{field} must be a positive integer") from exc
    if result < 1:
        raise _RejectedCommand("invalid-command", f"{field} must be a positive integer")
    return result


def _check_basis(envelope: contracts.AuthorityCommand, current: str) -> None:
    if envelope.basis_revision != current:
        raise _RejectedCommand(
            "stale-basis",
            "command basis_revision does not match current authority state",
            current_revision=current,
        )


def _command_envelope(record: outbox.OutboxRecord) -> contracts.AuthorityCommand:
    try:
        envelope = contracts.record_from_dict(record.payload)
    except (TypeError, ValueError) as exc:
        raise _RejectedCommand("invalid-command", f"invalid command envelope: {exc}") from exc
    if not isinstance(envelope, contracts.AuthorityCommand):
        raise _RejectedCommand("invalid-command", "ledger record is not an authority command")
    if envelope.event_id != record.event_id or envelope.record_type != record.event_type:
        raise _RejectedCommand("invalid-command", "command envelope identity differs from ledger record")
    return envelope


def _insert_prepared(
    cur: Any,
    store: pg.PgStore,
    prepared: pg._PreparedIngestRecord,
    ingest_offset: int,
) -> pg.IngestedRecord:
    record = prepared.record
    cur.execute(
        """
        INSERT INTO ingest_record (
            repo_id, ingest_offset, origin_stream_id, origin_seq, event_id, schema_version,
            record_class, event_type, actor, runtime_session_id, occurred_at,
            basis_revision, correlation_id, causation_id, payload, payload_sha256,
            record_sha256, producer_created_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (
            store.repo_id,
            ingest_offset,
            record.origin_stream_id,
            record.origin_seq,
            record.event_id,
            record.schema_version,
            record.record_class,
            record.event_type,
            record.actor,
            record.runtime_session_id,
            record.occurred_at,
            record.basis_revision,
            record.correlation_id,
            record.causation_id,
            prepared.payload_json,
            record.payload_sha256,
            prepared.record_sha256,
            record.created_at,
        ),
    )
    row = cur.fetchone()
    cur.execute(
        "UPDATE ingest_stream SET highest_origin_seq = %s "
        "WHERE repo_id = %s AND origin_stream_id = %s",
        (record.origin_seq, store.repo_id, record.origin_stream_id),
    )
    return pg._ingested_record_from_row(row)


def _admit_request(
    cur: Any,
    store: pg.PgStore,
    prepared: pg._PreparedIngestRecord,
    ingest_offset: int,
) -> tuple[pg.IngestedRecord, bool]:
    record = prepared.record
    high_water, bootstrapped = pg._lock_ingest_stream(cur, store, record.origin_stream_id)
    cur.execute(
        "SELECT * FROM ingest_record "
        "WHERE repo_id = %s AND origin_stream_id = %s AND origin_seq = %s",
        (store.repo_id, record.origin_stream_id, record.origin_seq),
    )
    existing = cur.fetchone()
    if existing is not None:
        if existing["record_sha256"] != prepared.record_sha256:
            raise AuthorityCommandConflict(
                "origin stream sequence already identifies a different record"
            )
        return pg._ingested_record_from_row(existing), True

    cur.execute(
        "SELECT * FROM ingest_record WHERE repo_id = %s AND event_id = %s",
        (store.repo_id, record.event_id),
    )
    same_event = cur.fetchone()
    if same_event is not None:
        if same_event["record_sha256"] != prepared.record_sha256:
            raise AuthorityCommandConflict("event_id already identifies a different record")
        return pg._ingested_record_from_row(same_event), True

    pg._admit_sequence(record.origin_stream_id, high_water, bootstrapped, record.origin_seq)
    return _insert_prepared(cur, store, prepared, ingest_offset), False


def _decision_type(command_type: str) -> str:
    return {
        "item.transition": "item.transitioned",
        "item.done": "item.transitioned",
        "sprint.activate": "sprint-activated",
        "sprint.close": "sprint-closed",
        "decision.record": "work-decision.recorded",
    }[command_type]


def _lock_item(cur: Any, store: pg.PgStore, aggregate_uuid: str) -> Mapping[str, Any]:
    cur.execute(
        "SELECT * FROM work_item WHERE repo_id = %s AND aggregate_uuid = %s FOR UPDATE",
        (store.repo_id, aggregate_uuid),
    )
    row = cur.fetchone()
    if row is None:
        raise _RejectedCommand("not-found", "work item aggregate not found")
    return row


def _lock_sprint(cur: Any, store: pg.PgStore, aggregate_uuid: str) -> Mapping[str, Any]:
    cur.execute(
        "SELECT * FROM sprint WHERE repo_id = %s AND aggregate_uuid = %s FOR UPDATE",
        (store.repo_id, aggregate_uuid),
    )
    row = cur.fetchone()
    if row is None:
        raise _RejectedCommand("not-found", "sprint aggregate not found")
    return row




def _release_actor_reservations_locked(
    cur: Any, store: pg.PgStore, item: Mapping[str, Any], *, actor: str
) -> list[int]:
    """Release the authenticated caller's active reservations on ``item``.

    The served item.transition/item.done payload carries no client session
    id (unlike the direct SQLite/PostgreSQL CAS path, which matches
    reservations by session -- see pg._release_caller_reservations_locked);
    the only caller identity this handler has is the authenticated actor, so
    this matches on actor instead. This is a deliberate divergence from the
    direct-backend semantics, not an oversight: a served caller has no way to
    present a session id the authority could trust.
    """
    item_id = int(item["id"])
    cur.execute(
        "SELECT * FROM reservation WHERE repo_id = %s AND work_item_id = %s "
        "AND actor = %s AND state = 'active'",
        (store.repo_id, item_id, actor),
    )
    rows = [dict(row) for row in cur.fetchall()]
    if not rows:
        return []
    now = _reservation.now_text()
    cur.execute(
        "UPDATE reservation SET state = 'released', released_at = %s, last_activity_at = %s "
        "WHERE repo_id = %s AND work_item_id = %s AND actor = %s AND state = 'active'",
        (now, now, store.repo_id, item_id, actor),
    )
    for row in rows:
        pg._insert_event(
            store, int(item["sprint_id"]), actor, "reservation.released",
            source_type="system", work_item_id=item_id,
            payload={"reservation_id": row["id"]},
        )
    return [row["id"] for row in rows]


def _handle_item(
    cur: Any,
    store: pg.PgStore,
    envelope: contracts.AuthorityCommand,
) -> dict[str, Any]:
    item = _lock_item(cur, store, str(_required_ref(envelope, "aggregate_uuid")))
    current_revision = item_revision(item)
    _check_basis(envelope, current_revision)
    to_status = "done" if envelope.record_type == "item.done" else str(
        _required_payload(envelope, "to_status")
    )
    current = item["status"]
    if to_status not in VALID_TRANSITIONS.get(current, set()):
        raise _RejectedCommand(
            "invalid-transition",
            f"cannot transition item {current} -> {to_status}",
            current_revision=current_revision,
        )
    if to_status == "active":
        cur.execute(
            """
            SELECT d.id, d.item_id, d.blocked_item_id, blocker.status AS blocker_status,
                   blocker.resolution AS blocker_resolution
            FROM dep d
            JOIN work_item blocker
              ON blocker.repo_id = d.repo_id AND blocker.id = d.item_id
            WHERE d.repo_id = %s AND d.blocked_item_id = %s
            ORDER BY d.item_id
            """,
            (store.repo_id, item["id"]),
        )
        edges = [*cur.fetchall(), *_project_deps.list_blockers(store, int(item["id"]))]
        unresolved = [row for row in edges if _blockers.is_unresolved(row)]
        if unresolved:
            raise _RejectedCommand(
                "unresolved-dependencies",
                f"item has unresolved blockers: {_blockers.blocker_ids(unresolved)}"
                f"{_blockers.abandoned_note(unresolved)}",
                current_revision=current_revision,
            )

    decision = None
    if to_status == "done":
        # ``item.done`` and ``item.transition`` to done are aliases for an
        # accept decision (TS-5), so outboxes written by older clients still
        # apply and still produce the decision that makes the item terminal.
        decision = pg._decide_locked(
            cur,
            store.repo_id,
            item,
            decisions.normalize_decision("accept", actor=envelope.actor),
        )
    else:
        cur.execute(
            "UPDATE work_item SET status = %s, updated_at = now() "
            "WHERE repo_id = %s AND id = %s",
            (to_status, store.repo_id, item["id"]),
        )
    released_reservation_ids: list[int] | None = None
    if to_status == "pending":
        # contracts._canonical_authority_payload already required and
        # validated ``reason`` against RELEASE_REASONS for this target, so it
        # is trusted here.
        reason = str(envelope.payload["reason"])
        released_reservation_ids = _release_actor_reservations_locked(
            cur, store, item, actor=envelope.actor
        )
        released_lease_ids = pg._end_item_lease_on_release(
            cur, store.repo_id, int(item["id"]), reason
        )
        pg._insert_event(
            store, int(item["sprint_id"]), envelope.actor, "item-released",
            source_type="system", work_item_id=int(item["id"]),
            payload={
                "reason": reason,
                "previous_status": current,
                "released_reservation_ids": released_reservation_ids,
                "released_lease_ids": released_lease_ids,
            },
        )
    effect = _item_effect(cur, store, item, current)
    if decision is not None:
        effect["decision_id"] = int(decision["id"])
        effect["decision_kind"] = decision["kind"]
    if released_reservation_ids is not None:
        effect["released_reservation_ids"] = released_reservation_ids
    return effect


def _item_effect(
    cur: Any,
    store: pg.PgStore,
    item: Mapping[str, Any],
    previous_status: str,
) -> dict[str, Any]:
    cur.execute(
        "SELECT * FROM work_item WHERE repo_id = %s AND id = %s",
        (store.repo_id, item["id"]),
    )
    updated = cur.fetchone()
    effect: dict[str, Any] = {
        "aggregate_type": "item",
        "aggregate_uuid": str(updated["aggregate_uuid"]),
        "item_id": int(updated["id"]),
        "previous_status": previous_status,
        "status": updated["status"],
        "revision": item_revision(updated),
    }
    if updated["resolution"] is not None:
        effect["resolution"] = updated["resolution"]
    return effect


def _handle_decision(
    cur: Any,
    store: pg.PgStore,
    envelope: contracts.AuthorityCommand,
) -> dict[str, Any]:
    """Arbitrate ``decision.record``: the first-class decision command."""
    if envelope.payload.get("superseded_by_aggregate_uuid") is not None:
        pg._lock_repo_for_claims(cur, store)  # before two items, as in record_decision_keyed
    item = _lock_item(cur, store, str(_required_ref(envelope, "aggregate_uuid")))
    current_revision = item_revision(item)
    _check_basis(envelope, current_revision)
    payload = envelope.payload
    superseded_by_item_id = None
    superseded_by_uuid = payload.get("superseded_by_aggregate_uuid")
    if superseded_by_uuid is not None:
        cur.execute(
            "SELECT id FROM work_item WHERE repo_id = %s AND aggregate_uuid = %s",
            (store.repo_id, superseded_by_uuid),
        )
        row = cur.fetchone()
        if row is None:
            raise _RejectedCommand(
                "not-found",
                "superseding work item aggregate not found",
                current_revision=current_revision,
            )
        superseded_by_item_id = int(row["id"])
    try:
        normalized = decisions.normalize_decision(
            payload.get("kind"),
            actor=envelope.actor,
            rationale=payload.get("rationale", ""),
            evidence_digests=payload.get("evidence_digests", []),
            release_digest=payload.get("release_digest"),
            superseded_by_item_id=superseded_by_item_id,
        )
    except ValueError as exc:
        raise _RejectedCommand(
            "invalid-command", str(exc), current_revision=current_revision
        ) from exc
    error = decisions.decision_error(item, normalized)
    if error is not None:
        raise _RejectedCommand(
            "invalid-transition", error, current_revision=current_revision
        )
    try:
        decision = pg._decide_locked(cur, store.repo_id, item, normalized)
    except releases.ReleaseMismatch as exc:
        raise _RejectedCommand(
            "invalid-command", str(exc), current_revision=current_revision
        ) from exc
    effect = _item_effect(cur, store, item, item["status"])
    effect["decision_id"] = int(decision["id"])
    effect["decision_kind"] = decision["kind"]
    if superseded_by_item_id is not None:
        effect["superseded_by_item_id"] = superseded_by_item_id
    return effect


def _handle_sprint(
    cur: Any,
    store: pg.PgStore,
    envelope: contracts.AuthorityCommand,
) -> dict[str, Any]:
    sprint = _lock_sprint(cur, store, str(_required_ref(envelope, "aggregate_uuid")))
    current_revision = sprint_revision(sprint)
    _check_basis(envelope, current_revision)
    target = "active" if envelope.record_type == "sprint.activate" else "closed"
    if target == "active" and sprint["kind"] == "archive":
        raise _RejectedCommand("invalid-transition", "cannot activate archived sprint", current_revision=current_revision)
    current = sprint["status"]
    if target not in SPRINT_TRANSITIONS.get(current, set()):
        raise _RejectedCommand(
            "invalid-transition",
            f"cannot transition sprint {current} -> {target}",
            current_revision=current_revision,
        )
    cur.execute(
        "UPDATE sprint SET status = %s WHERE repo_id = %s AND id = %s RETURNING *",
        (target, store.repo_id, sprint["id"]),
    )
    updated = cur.fetchone()
    effect: dict[str, Any] = {
        "aggregate_type": "sprint",
        "aggregate_uuid": str(updated["aggregate_uuid"]),
        "sprint_id": int(updated["id"]),
        "previous_status": current,
        "status": target,
        "revision": sprint_revision(updated),
    }
    if target == "closed":
        payload = json.dumps({"previous_status": current, "status": "closed"})
        cur.execute(
            """
            INSERT INTO event (
                repo_id, sprint_id, work_item_id, source_type, actor, event_type, payload
            ) VALUES (%s, %s, NULL, 'actor', %s, %s, %s)
            RETURNING id
            """,
            (
                store.repo_id,
                sprint["id"],
                envelope.actor,
                contracts.SPRINT_CLOSE_BOUNDARY_EVENT_TYPE,
                payload,
            ),
        )
        boundary_id = int(cur.fetchone()["id"])
        effect["boundary_event_id"] = boundary_id
        effect["boundary_revision"] = f"event:{boundary_id}"
    return effect




def _apply_command(
    cur: Any,
    store: pg.PgStore,
    envelope: contracts.AuthorityCommand,
) -> dict[str, Any]:
    # authority_repo_uuid is populated only by the legacy direct-PostgreSQL
    # "authority submit" CLI path, which reads a committed UUID from the
    # client's own sprintctl.dispatch.json and can therefore check it against
    # every command it sends. The served (Vuoro work-adapter) path has no
    # equivalent: there is no server-side repo-UUID registry to check
    # against, because tenant isolation there is already enforced earlier,
    # by identity (Identity.authorizes_repo gates every invocation on the
    # string repo_id before WorkApplication.invoke is ever called -- see
    # vuoro_service.composition). Treating an unset authority_repo_uuid as a
    # hard error made every served item/sprint/claim authority command fail
    # unconditionally (discovered via sprintctl #1220/#1221 gate-status
    # reconciliation, 2026-07-24) since composition.py never had a UUID to
    # set it to and never should. Only enforce the mismatch check when a
    # caller has actually committed a UUID to check against.
    if (
        store.authority_repo_uuid is not None
        and envelope.refs.get("repo_id") != store.authority_repo_uuid
    ):
        raise _RejectedCommand(
            "repository-mismatch",
            "command repository UUID does not match the remote authority tenant",
        )
    if envelope.record_type in {"item.transition", "item.done"}:
        return _handle_item(cur, store, envelope)
    if envelope.record_type in {"sprint.activate", "sprint.close"}:
        return _handle_sprint(cur, store, envelope)
    if envelope.record_type == "decision.record":
        return _handle_decision(cur, store, envelope)
    raise _RejectedCommand("unsupported-command", f"unsupported authority command {envelope.record_type}")

def _decision_record(
    cur: Any,
    store: pg.PgStore,
    request: outbox.OutboxRecord,
    envelope: contracts.AuthorityCommand | None,
    *,
    outcome: str,
    reason_code: str | None,
    reason_detail: str | None,
    effect: Mapping[str, Any],
    ingest_offset: int,
) -> tuple[pg.IngestedRecord, contracts.RemoteDecision]:
    if outcome == "accepted" and envelope is None:
        raise AuthorityProtocolError("an accepted command requires a valid command envelope")
    decision_type = (
        _decision_type(envelope.record_type)
        if outcome == "accepted" and envelope is not None
        else "command.rejected"
    )
    decision_id = str(uuid4())
    correlation_id = (
        envelope.correlation_id if envelope is not None else request.correlation_id
    ) or request.event_id
    refs = dict(envelope.refs) if envelope is not None else {}
    decision = contracts.RemoteDecision(
        event_id=decision_id,
        record_type=decision_type,
        schema_version="1",
        actor=_REMOTE_ACTOR,
        authored_at=_utc_now(),
        refs={**refs, "request_event_id": request.event_id},
        payload={
            "outcome": outcome,
            "reason_code": reason_code,
            "reason_detail": reason_detail,
            "effect": dict(effect),
        },
        basis_revision=(envelope.basis_revision if envelope is not None else request.basis_revision),
        correlation_id=correlation_id,
        causation_id=request.event_id,
    )
    stream_id = str(uuid5(NAMESPACE_URL, f"sprintctl-authority:{store.repo_id}"))
    high_water, _bootstrapped = pg._lock_ingest_stream(cur, store, stream_id)
    payload = decision.to_dict()
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    record = outbox.OutboxRecord(
        origin_stream_id=stream_id,
        origin_seq=high_water + 1,
        event_id=decision.event_id,
        schema_version=1,
        record_class=REMOTE_DECISION,
        event_type=decision.record_type,
        actor=decision.actor,
        runtime_session_id=None,
        occurred_at=decision.authored_at,
        basis_revision=decision.basis_revision,
        correlation_id=decision.correlation_id,
        causation_id=decision.causation_id,
        payload=payload,
        payload_sha256=hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
        created_at=decision.authored_at,
    )
    prepared = pg._prepare_ingest_record(
        record,
        allowed_classes=frozenset({REMOTE_DECISION}),
    )
    return _insert_prepared(cur, store, prepared, ingest_offset), decision


def _decision_from_row(row: Mapping[str, Any], *, duplicate: bool) -> AuthorityDecision:
    effect = row["effect"]
    if isinstance(effect, str):
        effect = json.loads(effect)
    return AuthorityDecision(
        request_event_id=row["request_event_id"],
        decision_event_id=row["decision_event_id"],
        decision_ingest_offset=int(row["decision_ingest_offset"]),
        decision_type=row["decision_type"],
        outcome=row["outcome"],
        reason_code=row["reason_code"],
        reason_detail=row["reason_detail"],
        effect=dict(effect),
        duplicate=duplicate,
    )


def arbitrate_command(
    store: pg.PgStore,
    record: outbox.OutboxRecord,
    *,
    authenticated_actor: str | None = None,
) -> AuthorityDecision:
    """Admit, arbitrate, and decide one command in one PostgreSQL transaction.

    Expected semantic rejection commits the immutable request and one rejected
    decision while rolling back the attempted effect.  Infrastructure errors
    roll back the request as well.  Identical retries return the first decision.
    """
    prepared = pg._prepare_ingest_record(
        record,
        allowed_classes=frozenset({AUTHORITY_COMMAND}),
    )
    try:
        with store.conn.cursor() as cur:
            cursor_start = pg._lock_ingest_repo_cursor(cur, store)
            request, duplicate = _admit_request(
                cur, store, prepared, cursor_start + 1
            )
            if duplicate:
                cur.execute(
                    "SELECT d.*, r.event_type AS decision_type "
                    "FROM authority_decision d "
                    "JOIN ingest_record r ON r.repo_id = d.repo_id "
                    "AND r.ingest_offset = d.decision_ingest_offset "
                    "WHERE d.repo_id = %s AND d.request_event_id = %s",
                    (store.repo_id, request.record.event_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise AuthorityProtocolError(
                        "durable authority request has no atomic remote decision"
                    )
                store.conn.commit()
                return _decision_from_row(row, duplicate=True)

            try:
                envelope = _command_envelope(request.record)
            except _RejectedCommand as rejection:
                envelope = None
                outcome = "rejected"
                reason_code = rejection.reason_code
                reason_detail = rejection.detail
                effect = {}
                if rejection.current_revision is not None:
                    effect["current_revision"] = rejection.current_revision
            else:
                if authenticated_actor is not None and (
                    request.record.actor != authenticated_actor
                    or envelope.actor != authenticated_actor
                ):
                    outcome = "rejected"
                    reason_code = "actor-mismatch"
                    reason_detail = "record actor must match the authenticated identity"
                    effect = {}
                else:
                    cur.execute("SAVEPOINT authority_effect")
                    try:
                        effect = _apply_command(cur, store, envelope)
                        outcome = "accepted"
                        reason_code = None
                        reason_detail = None
                    except _RejectedCommand as rejection:
                        cur.execute("ROLLBACK TO SAVEPOINT authority_effect")
                        outcome = "rejected"
                        reason_code = rejection.reason_code
                        reason_detail = rejection.detail
                        effect = {}
                        if rejection.current_revision is not None:
                            effect["current_revision"] = rejection.current_revision
                    except ValueError as rejection:
                        cur.execute("ROLLBACK TO SAVEPOINT authority_effect")
                        outcome = "rejected"
                        reason_code = "validation-failed"
                        reason_detail = str(rejection)
                        effect = {}
                    cur.execute("RELEASE SAVEPOINT authority_effect")

            decision_record, decision = _decision_record(
                cur,
                store,
                request.record,
                envelope,
                outcome=outcome,
                reason_code=reason_code,
                reason_detail=reason_detail,
                effect=effect,
                ingest_offset=cursor_start + 2,
            )
            pg._advance_ingest_repo_cursor(cur, store, cursor_start + 2)
            cur.execute(
                """
                INSERT INTO authority_decision (
                    repo_id, request_event_id, request_record_sha256,
                    decision_event_id, decision_ingest_offset, outcome,
                    reason_code, reason_detail, effect
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    store.repo_id,
                    request.record.event_id,
                    prepared.record_sha256,
                    decision.event_id,
                    decision_record.ingest_offset,
                    outcome,
                    reason_code,
                    reason_detail,
                    json.dumps(effect),
                ),
            )
        store.conn.commit()
        return AuthorityDecision(
            request_event_id=request.record.event_id,
            decision_event_id=decision.event_id,
            decision_ingest_offset=decision_record.ingest_offset,
            decision_type=decision.record_type,
            outcome=outcome,
            reason_code=reason_code,
            reason_detail=reason_detail,
            effect=dict(effect),
        )
    except Exception:
        store.conn.rollback()
        raise


def list_authority_decisions(
    store: pg.PgStore,
    *,
    after_offset: int = 0,
    limit: int | None = None,
) -> list[AuthorityDecision]:
    if isinstance(after_offset, bool) or not isinstance(after_offset, int) or after_offset < 0:
        raise ValueError("after_offset must be a non-negative integer")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueError("limit must be a positive integer")
    query = (
        "SELECT d.*, r.event_type AS decision_type FROM authority_decision d "
        "JOIN ingest_record r ON r.repo_id = d.repo_id "
        "AND r.ingest_offset = d.decision_ingest_offset "
        "WHERE d.repo_id = %s AND d.decision_ingest_offset > %s "
        "ORDER BY d.decision_ingest_offset"
    )
    params: list[Any] = [store.repo_id, after_offset]
    if limit is not None:
        query += " LIMIT %s"
        params.append(limit)
    with store.conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    return [_decision_from_row(row, duplicate=False) for row in rows]
