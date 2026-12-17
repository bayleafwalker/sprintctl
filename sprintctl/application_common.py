"""Click-independent served-work application handlers.

The legacy CLI and this module deliberately share the domain-owned backend,
record, and authority-command implementations.  This layer only translates a
transport invocation into those canonical operations and returns JSON-safe
results with stable rejection codes.

Shared-authority writes are expressed as immutable producer records.  Their
``event_id`` / stream position is the durable idempotency identity already
owned by :mod:`sprintctl.pg` and :mod:`sprintctl.authority`; this module does
not add a second request ledger or a second state machine.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import socket
from threading import RLock
from typing import Any, Protocol
from uuid import uuid4

from . import context_candidates, context_contract, contracts, db, handoff, maintain, outbox, sprint_detail
from .context_contract import _stale_after_hours
from .maintenance_capability import (
    MaintenanceCapabilityError,
    PostgresMaintenanceCapabilityStore,
    SQLiteMaintenanceCapabilityStore,
    StaleCapabilityRevision,
)
from .maintenance_resource import CursorExpired, MaintenanceResourceStore, ResourceNotFound


LIFECYCLE_COMMAND_TYPES = frozenset(
    {"item.transition", "item.done", "sprint.activate", "sprint.close"}
)
OBSERVATION_TYPES = frozenset(
    record_type
    for record_type, record_class in contracts.SPRINTCTL_RECORD_TYPE_CLASSES.items()
    if record_class is contracts.RecordClass.OBSERVATION
)
SUPPORTED_BATCH_TYPES = (
    LIFECYCLE_COMMAND_TYPES | OBSERVATION_TYPES
)

# A connection loss can arrive after PostgreSQL has accepted a command but
# before the service receives its result.  Only this explicit subset has a
# durable idempotency identity owned by the domain authority (a unique
# constraint that turns a second attempt into the first one's outcome), so
# only it is replayed on a fresh connection.  Ordinary writes such as item
# edits, notes, claim start, and reservations (which always INSERT) must never
# be replayed here.  The work_idempotency_ledger operations (run, evidence,
# session-note and lease ``*-v1``) are deliberately absent as well: their
# caller resends with the same idempotency key and the ledger makes that one
# effect, so the service never replays them on the caller's behalf.
#: work.run.predecessor-context-v1 pages (agentops#2525): at most this many
#: session notes and this many evidence items per read, each list paged by
#: its own cursor (after_note_id, after_chain_seq).
PREDECESSOR_CONTEXT_DEFAULT_LIMIT = 100
PREDECESSOR_CONTEXT_MAX_LIMIT = 200
PREDECESSOR_CONTEXT_MAX_RESPONSE_BYTES = 1_048_576
SESSION_NOTE_MAX_LENGTH = 16_384
_ADMIN_SHUTDOWN_IDEMPOTENT_OPERATIONS = frozenset(
    {
        "work.lifecycle.arbitrate",
        # Keyed: a replay returns the decision the first attempt recorded.
        "work.decision.record",
        "work.evidence.ingest",
        "work.batch.apply",
        "work.maintenance.prepare",
        "work.maintenance.transition",
        "work.maintenance.recovery-record",
        "work.maintenance.resource.prepare",
    }
)
# Pure reads outside the ``work.read.`` prefix; each handler only selects.
_ADMIN_SHUTDOWN_READ_OPERATIONS = frozenset(
    {
        "work.identity.current",
        "work.outcome.review-v1",
        "work.outcome.review-queue-v1",
        "work.archive.export-v1",
        "work.archive.restored-source-v1",
        "work.maintain.check",
        "work.maintenance.resource.get",
        "work.maintenance.resource.changes",
        "work.public.list-v1",
        "work.public.item-v1",
        "work.validate.item-status-mutation",
        "work.run.resolve-v1",
        "work.run.resolve-v2",
        "work.run.invocation-receipt-get-v1",
        "work.run.continuation-delta-v1",
        "work.run.delegation-get-v1",
        "work.approval.get-v1",
        "work.run.predecessor-context-v1",
        "work.request.steps-v1",
        "work.request.attention-v1",
        "work.request.get-v1",
        "work.request.list-v1",
        "work.request.events-v1",
        "work.request.continuation-v1",
        "work.evidence.tail-v1",
        "work.evidence.entry-v1",
        "work.lease.parking-context-v1",
        "work.evidence.evaluate-v1",
        "work.lease.read-v1",
        # Reads: a replay on a fresh connection only selects.
        "work.effect.get-v1",
        "work.effect.list-proposed-v1",
        "work.effect.list-accepted-v1",
        "work.effect.export-proposal-v2",
        "work.effect.export-proposal-v3",
        "work.effect.basis-v1",
        "work.effect.acceptance-snapshot-v1",
        "work.effect.preview-v1",
        "work.effect.attempt-get-v1",
        # Agent directory and inbox reads only select.
        "work.agent.list-v1",
        "work.agent.describe-v1",
        "work.message.read-v1",
        "work.message.status-v1",
    }
)
# SQLSTATEs that mean the session itself is gone: 57P0x (admin or crash
# shutdown, cannot connect now, database dropped, idle-session timeout) and
# class 08 (connection exception).
_POSTGRES_CONNECTION_LOSS_SQLSTATE_PREFIXES = ("57P0", "08")


class InvocationIdentity(Protocol):
    actor: str
    environment: str
    authorities: frozenset[str]
    # Optional typed owner context installed only by a verified delegated
    # identity resolver. The owner re-reads its row before allowing any use.
    delegation: Any | None


class InvocationContext(Protocol):
    identity: InvocationIdentity
    request_id: str
    basis_revision: str | None
    catalog_revision: str
    idempotency_requirement: str
    idempotency_key: str | None
    # Client-supplied repository scope for this one call (the server has
    # already authorized it against the identity before invoke() runs --
    # see vuoro_service.app._dispatch). None on every existing
    # protocol-v1-only test double that predates the envelope field.
    repo_id: str | None


@dataclass(slots=True)
class ApplicationRejection(Exception):
    """A stable caller-visible rejection, not an infrastructure failure.

    Exceptions must allow traceback assignment by generator context managers.
    """

    code: str
    message: str
    http_status: int = 409
    #: Structured, caller-visible context for the code, e.g. for
    #: ``claim-superseded`` ``{claim_id, current_generation,
    #: reported_generation}``.  None for most rejections.
    details: Mapping[str, Any] | None = None

    def __str__(self) -> str:
        return self.message


RecordIngestor = Callable[[list[outbox.OutboxRecord]], Sequence[Any]]
CommandArbiter = Callable[[outbox.OutboxRecord, str | None], Any]
RecordReader = Callable[[int, int | None], Sequence[Any]]
DecisionReader = Callable[[int, int | None], Sequence[Any]]


_OUTBOX_FIELDS = frozenset(
    {
        "origin_stream_id",
        "origin_seq",
        "event_id",
        "schema_version",
        "record_class",
        "event_type",
        "actor",
        "runtime_session_id",
        "occurred_at",
        "basis_revision",
        "correlation_id",
        "causation_id",
        "payload",
        "payload_sha256",
        "created_at",
    }
)


def record_from_dict(value: Mapping[str, Any]) -> outbox.OutboxRecord:
    """Parse the strict portable producer-record shape used by served work."""

    if not isinstance(value, Mapping):
        raise ApplicationRejection("invalid-record", "record must be an object", 422)
    unknown = sorted(set(value) - _OUTBOX_FIELDS)
    missing = sorted(_OUTBOX_FIELDS - set(value))
    if unknown:
        raise ApplicationRejection(
            "invalid-record", "record has unknown fields: " + ", ".join(unknown), 422
        )
    if missing:
        raise ApplicationRejection(
            "invalid-record", "record is missing fields: " + ", ".join(missing), 422
        )
    try:
        record = outbox.OutboxRecord(**dict(value))
    except TypeError as exc:
        raise ApplicationRejection(
            "invalid-record", "record shape is invalid", 422
        ) from exc
    if isinstance(record.origin_seq, bool) or not isinstance(record.origin_seq, int):
        raise ApplicationRejection(
            "invalid-record", "record origin_seq must be a positive integer", 422
        )
    if record.origin_seq < 1:
        raise ApplicationRejection(
            "invalid-record", "record origin_seq must be a positive integer", 422
        )
    if not isinstance(record.payload, dict):
        raise ApplicationRejection(
            "invalid-record", "record payload must be an object", 422
        )
    return record


def record_to_dict(record: outbox.OutboxRecord) -> dict[str, Any]:
    return {
        "origin_stream_id": record.origin_stream_id,
        "origin_seq": record.origin_seq,
        "event_id": record.event_id,
        "schema_version": record.schema_version,
        "record_class": record.record_class,
        "event_type": record.event_type,
        "actor": record.actor,
        "runtime_session_id": record.runtime_session_id,
        "occurred_at": record.occurred_at,
        "basis_revision": record.basis_revision,
        "correlation_id": record.correlation_id,
        "causation_id": record.causation_id,
        "payload": json.loads(json.dumps(record.payload)),
        "payload_sha256": record.payload_sha256,
        "created_at": record.created_at,
    }


def batch_idempotency_key(records: Sequence[outbox.OutboxRecord]) -> str:
    """Return the content-bound key required for a record batch invocation."""

    canonical = [record_to_dict(record) for record in records]
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def project_batch_idempotency_key(
    units: Sequence[tuple[str, Sequence[outbox.OutboxRecord]]],
) -> str:
    canonical = [
        {
            "origin_repo": origin_repo,
            "records": [record_to_dict(record) for record in records],
        }
        for origin_repo, records in units
    ]
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _json_value(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if hasattr(value, "record") and hasattr(value, "ingest_offset"):
        return {
            "record": record_to_dict(value.record),
            "ingest_offset": int(value.ingest_offset),
        }
    return json.loads(json.dumps(value))


def _ingest_result(value: Any) -> dict[str, Any]:
    record = value.record
    return {
        "kind": "record",
        "event_id": record.event_id,
        "event_type": record.event_type,
        "ingest_offset": int(value.ingest_offset),
        "duplicate": bool(value.duplicate),
    }


def _parse_utc_timestamp(value: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp, with or without fractional seconds.

    ``created_at`` values read back from the served PostgreSQL backend
    deliberately preserve fractional seconds (see ``rows.iso_timestamp``),
    so this must accept both "%Y-%m-%dT%H:%M:%SZ" and
    "%Y-%m-%dT%H:%M:%S.ffffffZ" and return an aware UTC datetime either way.
    """
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _dependency_waiting_items(backend: Any, store: Any, sprint_id: int) -> list[dict]:
    waiting: list[dict] = []
    for item in backend.list_work_items(store, sprint_id=sprint_id, status="pending"):
        unresolved = [
            blocker for blocker in backend.list_deps_blocking(store, item["id"])
            if blocker["blocker_status"] != "done"
        ]
        if unresolved:
            waiting.append({
                "id": item["id"], "title": item["title"], "track": item["track_name"],
                "assignee": item.get("assignee"), "unresolved_blockers": len(unresolved),
                "unresolved_blocker_ids": [row["item_id"] for row in unresolved],
                "unresolved_blocker_titles": [row["blocker_title"] for row in unresolved],
            })
    return waiting


def _derive_next_work_conflicts(
    active_reservations: list[dict], active_unreserved: list[dict], waiting: list[dict], now: datetime
) -> list[dict]:
    conflicts: list[dict] = []
    stale = [row for row in active_reservations if row.get("stale")]
    if stale:
        conflicts.append({"kind": "stale-reservation", "severity": "warning", "summary": f"{len(stale)} reservation(s) need review after {_stale_after_hours()} hours idle.", "reservation_ids": [row["id"] for row in stale], "item_ids": [row["work_item_id"] for row in stale]})
    if active_unreserved:
        conflicts.append({"kind": "unreserved-active-work", "severity": "warning", "summary": f"{len(active_unreserved)} active item(s) have no reservation.", "item_ids": [item["id"] for item in active_unreserved]})
    if waiting:
        conflicts.append({"kind": "dependency-blocked", "severity": "warning", "summary": f"{len(waiting)} pending item(s) are waiting on unresolved blockers.", "item_ids": [item["id"] for item in waiting], "blocker_ids": sorted({blocker for item in waiting for blocker in item["unresolved_blocker_ids"]})})
    return conflicts


def _next_work_action(active_reservations: list[dict], active_unreserved: list[dict], conflicts: list[dict], ready: list[dict], waiting: list[dict]) -> dict:
    if conflicts:
        first = conflicts[0]
        if first["kind"] == "stale-reservation":
            return {"kind": "review-stale-reservation", "summary": "Review or reassign the stale reservation.", "reservation_id": first["reservation_ids"][0], "item_id": first["item_ids"][0], "reason": first["summary"]}
        if first["kind"] == "unreserved-active-work":
            item = active_unreserved[0]
            return {"kind": "triage-unreserved-active-item", "summary": f"Triage active item #{item['id']} with no reservation.", "item_id": item["id"], "reason": first["summary"]}
        waiting_item = waiting[0]
        return {"kind": "unblock-dependent-work", "summary": f"Resolve blocker #{waiting_item['unresolved_blocker_ids'][0]} to unblock item #{waiting_item['id']}.", "item_id": waiting_item["id"], "blocker_item_id": waiting_item["unresolved_blocker_ids"][0], "reason": first["summary"]}
    if active_reservations:
        row = active_reservations[0]
        return {"kind": "inspect-active-reservation", "summary": f"Inspect reserved item #{row['work_item_id']} before starting new work.", "reservation_id": row["id"], "item_id": row["work_item_id"], "reason": "Active reserved work already exists in this sprint."}
    if ready:
        item = ready[0]
        return {"kind": "start-ready-item", "summary": f"Start ready item #{item['id']} because it is unblocked and no active reservations are open.", "item_id": item["id"], "reason": "Ready work is available now."}
    if waiting:
        item = waiting[0]
        return {"kind": "resolve-blocker", "summary": f"Resolve blocker #{item['unresolved_blocker_ids'][0]} to unblock item #{item['id']}.", "item_id": item["id"], "blocker_item_id": item["unresolved_blocker_ids"][0], "reason": "All pending work is currently waiting on dependencies."}
    return {"kind": "no-action", "summary": "No immediate action is suggested from current sprint state.", "reason": "There is no ready, active, blocked, or stale work to prioritize."}


def _scoped_ref(repo_id: str | None, identifier: int) -> str:
    return f"{repo_id}#{identifier}" if repo_id else str(identifier)


def _next_work_commands(sprint_id: int, action: dict, repo_id: str | None) -> list[str]:
    kind, item_id, reservation_id, blocker_id = (action.get(key) for key in ("kind", "item_id", "reservation_id", "blocker_item_id"))
    item_ref = lambda value: _scoped_ref(repo_id, value)
    if kind in {"unblock-dependent-work", "resolve-blocker"}:
        commands = ([f"sprintctl item show --id {item_ref(blocker_id)}"] if blocker_id is not None else []) + ([f"sprintctl item show --id {item_ref(item_id)}"] if item_id is not None else [])
        return [*commands, f"sprintctl next-work --sprint-id {_scoped_ref(repo_id, sprint_id)} --json --explain"]
    if kind == "inspect-active-reservation":
        return ([f"sprintctl item show --id {item_ref(item_id)}"] if item_id is not None else []) + ([] if reservation_id is None else [f"sprintctl reservation show --id {reservation_id} --json"])
    if kind in {"triage-unreserved-active-item", "start-ready-item"}:
        return [] if item_id is None else [f"sprintctl reservation reserve --item-id {item_ref(item_id)} --actor <name> --session-id <session-id> --json", f"sprintctl item show --id {item_ref(item_id)}"]
    if kind == "no-action":
        sprint_ref = _scoped_ref(repo_id, sprint_id)
        return [f"sprintctl usage --context --sprint-id {sprint_ref} --json", f"sprintctl next-work --sprint-id {sprint_ref} --json --explain"]
    return []


def _command_step_kind(command: str) -> str:
    for prefix, kind in (("sprintctl reservation reserve", "reservation-reserve"), ("sprintctl reservation show", "reservation-show"), ("sprintctl item show", "item-show"), ("sprintctl usage --context", "usage-context"), ("sprintctl next-work", "next-work")):
        if command.startswith(prefix): return kind
    return "other"


# S6 ledger checkpoint (agentops #2450,
# docs/plans/2450-s6-ledger-checkpoint.md, "Ack rule" / "Query" sections):
# an item's newest ``lane.checkpoint`` note is unacknowledged unless a later
# note (by created_at) either is itself a ``lane.checkpoint.ack``, or is a
# ``lane.review``/``lane.dispatch`` note that cites the checkpoint note's own
# event id -- either via the note's ``evidence_event_id`` payload field, or
# by that id appearing as a whole token in the note's ``detail``/``tags``.
CHECKPOINT_NOTE_TYPE = "lane.checkpoint"
CHECKPOINT_ACK_NOTE_TYPE = "lane.checkpoint.ack"
CHECKPOINT_CITING_NOTE_TYPES = frozenset({"lane.review", "lane.dispatch"})

# Design note "Staleness" section: >24h / sha-not-on-branch / branch-gone is
# a read-time signal computed from a live ``git fetch`` plus ``created_at``.
# This module has no git access and must not gain one for this item, so it
# surfaces only the age-based half: whether the newest unacked checkpoint is
# older than 24h. That is advisory (it does not remove the item from the
# bucket -- an unacked checkpoint still needs a pickup decision, stale or
# not), not the full staleness determination the design note describes.
CHECKPOINT_STALE_AFTER_HOURS = 24


def _cites_checkpoint_note(payload: Mapping[str, Any], checkpoint_note_id: int) -> bool:
    if payload.get("evidence_event_id") == checkpoint_note_id:
        return True
    needle = re.compile(rf"(?<!\d){re.escape(str(checkpoint_note_id))}(?!\d)")
    detail = payload.get("detail")
    if isinstance(detail, str) and needle.search(detail):
        return True
    tags = payload.get("tags")
    if isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, str) and needle.search(tag):
                return True
    return False


def _decode_note_payload(event: Mapping[str, Any]) -> dict:
    payload = event.get("payload") or "{}"
    if isinstance(payload, dict):
        return payload
    return json.loads(payload)


def _checkpointed_unacked_items(backend: Any, store: Any, sprint_id: int, now: datetime) -> list[dict]:
    """Per item, the newest unacknowledged ``lane.checkpoint`` note, if any.

    Scoped to ``sprint_id`` the same way ``_dependency_waiting_items`` scopes
    to a sprint: through the sprint-scoped event/item reads the backend
    already exposes, not a new query surface.
    """
    events = backend.list_events(store, sprint_id)
    by_item: dict[int, list[dict]] = {}
    for event in events:
        item_id = event.get("work_item_id")
        if item_id is None:
            continue
        created_at = _parse_utc_timestamp(event.get("created_at"))
        if created_at is None:
            continue
        by_item.setdefault(item_id, []).append({
            "id": event["id"], "event_type": event.get("event_type"),
            "created_at": created_at, "created_at_text": event.get("created_at"),
            "payload": _decode_note_payload(event),
        })

    item_lookup = {
        item["id"]: item for item in backend.list_work_items(store, sprint_id=sprint_id)
    }

    result: list[dict] = []
    for item_id, item_events in by_item.items():
        item = item_lookup.get(item_id)
        if item is None:
            continue
        checkpoints = [e for e in item_events if e["event_type"] == CHECKPOINT_NOTE_TYPE]
        if not checkpoints:
            continue
        checkpoint = max(checkpoints, key=lambda e: (e["created_at"], e["id"]))
        later = [
            e for e in item_events
            if (e["created_at"], e["id"]) > (checkpoint["created_at"], checkpoint["id"])
        ]
        acked = any(
            e["event_type"] == CHECKPOINT_ACK_NOTE_TYPE
            or (
                e["event_type"] in CHECKPOINT_CITING_NOTE_TYPES
                and _cites_checkpoint_note(e["payload"], checkpoint["id"])
            )
            for e in later
        )
        if acked:
            continue
        payload = checkpoint["payload"]
        age_hours = (now - checkpoint["created_at"]).total_seconds() / 3600
        result.append({
            "item_id": item_id, "title": item.get("title"), "track": item.get("track_name"),
            "checkpoint_note_id": checkpoint["id"], "created_at": checkpoint["created_at_text"],
            "age_hours": round(age_hours, 2), "stale": age_hours > CHECKPOINT_STALE_AFTER_HOURS,
            "summary": payload.get("summary"), "detail": payload.get("detail"),
            "branch": payload.get("git_branch"), "sha": payload.get("git_sha"),
            "worktree": payload.get("git_worktree"), "worktree_host": payload.get("worktree_host"),
            "release_digest": payload.get("release_digest"),
            "predecessor_session": payload.get("predecessor_session"),
            "reason_code": "checkpoint-unacked",
            "reason": "Newest lane.checkpoint note has no later ack, lane.review, or lane.dispatch citing it.",
        })
    result.sort(key=lambda entry: (entry["created_at"], entry["checkpoint_note_id"]))
    return result


def _next_work_explain_contract(backend: Any, store: Any, sprint: dict, *, repo_id: str | None, now: datetime) -> dict:
    ready = backend.get_ready_items(store, sprint["id"])
    waiting = _dependency_waiting_items(backend, store, sprint["id"])
    active_reservations = backend.list_reservations_by_sprint(store, sprint["id"], active_only=True)
    active_items = [{"id": item["id"], "title": item["title"], "track": item["track_name"]} for item in backend.list_work_items(store, sprint_id=sprint["id"], status="active")]
    reserved_ids = {row["work_item_id"] for row in active_reservations}
    active_unreserved = [item for item in active_items if item["id"] not in reserved_ids]
    conflicts = _derive_next_work_conflicts(active_reservations, active_unreserved, waiting, now)
    action = _next_work_action(active_reservations, active_unreserved, conflicts, ready, waiting)
    commands = _next_work_commands(sprint["id"], action, repo_id)
    refs = backend.list_refs_for_items(store, [item["id"] for item in ready])
    checkpointed_unacked = _checkpointed_unacked_items(backend, store, sprint["id"], now)
    return {"contract_version": "2", "sprint": {key: sprint[key] for key in ("id", "name", "status")}, "summary": {"pending_total": len(ready) + len(waiting), "ready": len(ready), "waiting_on_dependencies": len(waiting), "active_reservations": len(active_reservations), "active_unreserved": len(active_unreserved), "checkpointed_unacked": len(checkpointed_unacked)}, "ready_items": [{**item, "reason_code": "ready-unblocked", "reason": "No unresolved blocking dependencies.", "refs": refs.get(item["id"], [])} for item in ready], "dependency_waiting_items": [{**item, "reason_code": "waiting-on-dependencies", "reason": "One or more blocking dependencies are not done."} for item in waiting], "active_reservations": active_reservations, "active_unreserved_items": active_unreserved, "checkpointed_unacked": checkpointed_unacked, "conflicts": conflicts, "next_action": action, "recommended_commands": commands, "recommended_command_bundle": {"bundle_version": "1", "next_action_kind": action.get("kind"), "steps": [{"step": index, "kind": _command_step_kind(command), "command": command, "placeholders": re.findall(r"<[^>\n]+>", command), "requires_input": bool(re.findall(r"<[^>\n]+>", command)), "is_executable": not bool(re.findall(r"<[^>\n]+>", command))} for index, command in enumerate(commands, 1)]}}

def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ApplicationRejection(
            "invalid-arguments", f"{field} must be a positive integer", 422
        )
    return value


def _non_negative_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ApplicationRejection(
            "invalid-arguments", f"{field} must be a non-negative integer", 422
        )
    return value


def _pagination(arguments: Mapping[str, Any]) -> tuple[int, int | None]:
    after = _non_negative_int(arguments.get("after_offset", 0), "after_offset")
    raw_limit = arguments.get("limit")
    limit = None if raw_limit is None else _positive_int(raw_limit, "limit")
    return after, limit


def _optional_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ApplicationRejection(
            "invalid-arguments", f"{field} must be a non-empty string or null", 422
        )
    return value


def _required_text(value: Any, field: str) -> str:
    result = _optional_text(value, field)
    if result is None:
        raise ApplicationRejection(
            "invalid-arguments", f"{field} must be a non-empty string", 422
        )
    return result


def _optional_positive_int(value: Any, field: str) -> int | None:
    if value is None:
        return None
    return _positive_int(value, field)


def _required_mapping(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ApplicationRejection(
            "invalid-arguments", f"{field} must be an object", 422
        )
    return value


# Export shared names (including private compatibility helpers) to the
# service modules that compose on top of this layer.
__all__ = [name for name in globals() if not name.startswith("__")]
