"""Explain what stops a local authority stream and what recovery would leave behind.

The served ledger admits one stream strictly in sequence.  The first local
record above its high-water is therefore either the next one to send or the
one that stops everything after it.  Nothing here writes, sends or settles.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timezone

from . import authority_config, contracts, outbox, pg
from .application_common import SUPPORTED_BATCH_TYPES

ACKNOWLEDGE_FLAG = "--acknowledge-undelivered"
RECONCILE = "sprintctl authority reconcile --json"
SYNC = "sprintctl authority sync --json"
DOCTOR = "sprintctl authority doctor --served --check-sequence --json"

# Our own words: the validator's message can repeat the damaged value.
DAMAGE = "a field is not valid or the record does not match its digests"
ROLLOVER = "sprintctl authority rollover --reason '<why>'"


def served_damage_step(ingest_offset: int) -> str:
    """Say what to do about a served record that fails its own digest."""
    return (
        f"Only the server's operator can repair this. Report the record at ingest offset {ingest_offset}. "
        "Until then, do not quarantine the stream or issue the command again."
    )


# Sequences are bounded so that a malformed message cannot reach int()'s digit
# limit.  The authority names the stream; a gap in another stream is not ours.
_SEQUENCE_GAP = re.compile(
    r"(?:origin stream ['\"]([^'\"]*)['\"] )?"
    r"expected sequence ([0-9]{1,18}), received ([0-9]{1,18})(?![0-9])"
)
_QUARANTINED = "quarantined-divergent-stream"


def expected_sequence(message: str, record: outbox.OutboxRecord) -> int | None:
    """Return the sequence the authority wanted instead of ``record``, if it said so."""
    for stream_id, expected, received in _SEQUENCE_GAP.findall(message):
        if stream_id and stream_id != record.origin_stream_id:
            continue
        if int(received) == record.origin_seq and int(expected) < int(received):
            return int(expected)
    return None


def cursor_past(message: str, records: Sequence[outbox.OutboxRecord]) -> tuple[str, int] | None:
    """Return the stream and next sequence if the authority is already past a sent record.

    It names a gap whose expected sequence is higher than the received one when
    its cursor covers a record that its ledger does not hold.
    """
    for stream_id, expected, received in _SEQUENCE_GAP.findall(message):
        for record in records:
            if (record.origin_seq == int(received) < int(expected)
                    and stream_id in {"", record.origin_stream_id}):
                return record.origin_stream_id, int(expected)
    return None


def type_status(record: outbox.OutboxRecord) -> str:
    """Classify the record's type as current, unsupported, retired or unknown."""
    if contracts.RETIRED_RECORD_TYPE_CLASSES.get(record.event_type) == record.record_class:
        return "retired"
    if contracts.SPRINTCTL_RECORD_TYPE_CLASSES.get(record.event_type) != record.record_class:
        return "unknown"
    return "current" if record.event_type in SUPPORTED_BATCH_TYPES else "unsupported"


class Receipts(dict[str, str]):
    """Local terminal outcomes by event id, and which local records are damaged."""

    damaged: frozenset[str] = frozenset()


def _is_valid(record: outbox.OutboxRecord) -> bool:
    try:
        pg._prepare_ingest_record(
            record, allowed_classes=frozenset({outbox.OBSERVATION, outbox.AUTHORITY_COMMAND})
        )
    except (AttributeError, TypeError, ValueError):
        return False
    return True


def read_receipts(
    paths, records: Sequence[outbox.OutboxRecord], damaged_rows: Collection[str] = (),
) -> Receipts:
    """Return the local terminal outcome of every settled command.

    A record is damaged if its row is in ``damaged_rows``, or if the server
    would refuse its content whatever its position.
    """
    receipts = Receipts()
    receipts.damaged = frozenset(damaged_rows) | {
        r.event_id for r in records if type_status(r) in {"current", "unsupported"} and not _is_valid(r)
    }
    for record in records:
        if record.record_class == outbox.AUTHORITY_COMMAND:
            outcome = authority_config.terminal_authority_outcome(paths, event_id=record.event_id)
            if outcome is not None:
                receipts[record.event_id] = outcome
    return receipts


def record_state(
    record: outbox.OutboxRecord, receipts: Receipts, actor: str | None = None,
) -> str:
    """Return ``sendable``, ``settled``, ``quarantined`` or why it cannot be sent.

    ``actor`` is the served identity, if known.  The authority refuses another
    actor's observation outright; it decides another actor's command.
    """
    outcome = receipts.get(record.event_id)
    if outcome is not None:
        return "quarantined" if outcome == _QUARANTINED else "settled"
    status = type_status(record)
    if status != "current":
        return status
    if record.event_id in receipts.damaged:
        return "damaged"
    if actor is not None and record.record_class == outbox.OBSERVATION and record.actor != actor:
        return "foreign-actor"
    return "sendable"


def damaged_request(
    records: Sequence[outbox.OutboxRecord], receipts: Receipts,
) -> outbox.OutboxRecord | None:
    """Return a damaged record that may be a request with an unknown outcome.

    The server may have decided it although its reply was lost, and the damage
    may hide which request it was.  Only a record that still has the type of an
    observation is known not to be one.
    """
    return next((
        r for r in records
        if r.event_id in receipts.damaged and r.event_id not in receipts
        and not (r.record_class == outbox.OBSERVATION and type_status(r) in {"current", "retired"})
    ), None)


def stream_blocker(
    records: Sequence[outbox.OutboxRecord], receipts: Receipts,
    stream_id: str, high_water: int, actor: str | None = None,
) -> dict[str, object] | None:
    """Describe the record the served cursor needs next, or ``None`` if there is none.

    ``blocked`` is true when some record at or after it can never be sent;
    ``undeliverable_seq`` is the first of those.
    """
    stream = [r for r in records if r.origin_stream_id == stream_id]
    waiting = [r for r in stream if r.origin_seq > high_water]
    if not waiting:
        return None
    first = min(waiting, key=lambda r: r.origin_seq)
    stuck = min(
        (r for r in waiting if record_state(r, receipts, actor) != "sendable"),
        key=lambda r: r.origin_seq, default=None,
    )
    result: dict[str, object] = {
        "origin_stream_id": stream_id, "origin_seq": first.origin_seq,
        "event_id": first.event_id, "event_type": first.event_type,
        "record_class": first.record_class, "state": record_state(first, receipts, actor),
        "blocked": stuck is not None,
        "undeliverable_seq": None if stuck is None else stuck.origin_seq,
        "undeliverable_event_id": None if stuck is None else stuck.event_id,
        "undeliverable_description": None if stuck is None else _describe(stuck, receipts, actor),
    }
    if first.origin_seq != high_water + 1:
        result.update(
            origin_seq=high_water + 1, event_id=None, event_type=None, record_class=None,
            state="missing", blocked=True,
        )
    result["description"] = (
        "no local record found" if result["state"] == "missing" else _describe(first, receipts, actor)
    )
    result["next_commands"] = _next_commands(stream, receipts, str(result["state"]), stream_id)
    return result


def _describe(
    record: outbox.OutboxRecord, receipts: Receipts, actor: str | None
) -> str:
    kind = "observation" if record.record_class == outbox.OBSERVATION else "request"
    state = record_state(record, receipts, actor)
    if state == "foreign-actor":
        return (f"{record.event_type} {kind} {record.event_id} recorded as {record.actor!r}, "
                f"but the server only accepts observations by {actor!r} here")
    prefix = {"sendable": "unsent "}.get(state, f"{state} ")
    return f"{prefix}{record.event_type} {kind} {record.event_id}"


def _next_commands(stream, receipts, state: str, stream_id: str) -> list[str]:
    if state == "sendable":
        return [SYNC]
    # The ledger and this checkout disagree about a settled or missing record,
    # so confirm that before closing the stream.
    commands = [DOCTOR] if state in {"settled", "missing"} else []
    if any(r.record_class == outbox.AUTHORITY_COMMAND and r.event_id not in receipts
           for r in stream):
        commands.append(
            f"sprintctl authority quarantine --stream-id {stream_id} --reason '<why>'"
        )
    return [*commands, ROLLOVER]


def needs_recovery(blocker: dict[str, object] | None) -> bool:
    """True when only closing the stream, not sending it, can move it on."""
    return blocker is not None and "rollover" in str(blocker["next_commands"])


def undelivered_rows(
    records: Sequence[outbox.OutboxRecord], receipts: Receipts, stream_id: str,
    *, high_water: int | None = None, ledger: Collection[str] = (),
    outcomes: Mapping[str, str] | None = None,
) -> list[dict[str, object]]:
    """List records that recovery would leave behind without proof of delivery.

    With a served ``high_water``, ``ledger`` holds the served event ids and
    ``outcomes`` the served decisions that have no local receipt yet.  Without
    one, only local proof is known: ``ledger`` holds the observations an earlier
    reconciliation found, the authority admits a stream in order, so a command it
    decided proves the observations before it were sent, and any command without
    a receipt may have been accepted with its reply lost.
    """
    outcomes = outcomes or {}
    stream = [r for r in records if r.origin_stream_id == stream_id]
    decided = max(
        (r.origin_seq for r in stream if receipts.get(r.event_id) in {"accepted", "rejected"}),
        default=0,
    )
    rows = []
    for record in stream:
        if record.record_class == outbox.OBSERVATION:
            if high_water is None:
                delivery = "sent" if record.origin_seq <= decided or record.event_id in ledger else "unknown"
            elif record.origin_seq > high_water:
                delivery = "not-sent"
            else:
                delivery = "sent" if record.event_id in ledger else "missing-from-ledger"
            if delivery == "sent":
                continue
        else:
            if receipts.get(record.event_id, _QUARANTINED) != _QUARANTINED:
                continue
            delivery = outcomes.get(record.event_id) or (
                "not-sent" if high_water is not None and record.origin_seq > high_water
                else "unknown"
            )
        rows.append(_undelivered_row(record, delivery, record.event_id in receipts.damaged))
    return rows


def missing_observations(
    records: Sequence[outbox.OutboxRecord], high_waters: Mapping[str, int],
    ledger: Collection[str], receipts: Receipts,
) -> list[dict[str, object]]:
    """List observations the served cursor passed that its ledger does not hold."""
    return [
        _undelivered_row(record, "missing-from-ledger", record.event_id in receipts.damaged)
        for record in records
        if record.record_class == outbox.OBSERVATION
        and record.origin_seq <= high_waters.get(record.origin_stream_id, 0)
        and record.event_id not in ledger
    ]


def _undelivered_row(record: outbox.OutboxRecord, delivery: str, damaged: bool) -> dict[str, object]:
    status = type_status(record)
    return {
        "origin_seq": record.origin_seq, "event_id": record.event_id,
        "event_type": record.event_type, "target": _target(record),
        "created_at": record.created_at, "age_seconds": _age_seconds(record.created_at),
        "delivery": delivery, "valid": status in {"current", "unsupported"},
        "damaged": damaged, "reissue": _reissue(record, status, delivery, damaged),
    }


def acknowledgement(operation: str, stream_id: str, rows: Sequence[dict[str, object]]) -> str:
    """Return a short digest of exactly what the operator was shown."""
    shown = [operation, stream_id, [[r["origin_seq"], r["event_id"], r["event_type"]] for r in rows]]
    return hashlib.sha256(json.dumps(shown, separators=(",", ":")).encode()).hexdigest()[:12]


def _refs(record: outbox.OutboxRecord) -> dict:
    refs = record.payload.get("refs") if isinstance(record.payload, dict) else None
    return refs if isinstance(refs, dict) else {}


def _body(record: outbox.OutboxRecord) -> dict:
    body = record.payload.get("payload") if isinstance(record.payload, dict) else None
    return body if isinstance(body, dict) else {}


def _target(record: outbox.OutboxRecord) -> str | None:
    refs = _refs(record)
    if refs.get("aggregate_id") is not None:
        target = f"{refs.get('aggregate_type', 'aggregate')} #{refs['aggregate_id']}"
        to_status = _body(record).get("to_status")
        return f"{target} -> {to_status}" if to_status else target
    for source in (refs, record.payload if isinstance(record.payload, dict) else {}):
        for field, label in (("work_item_id", "item"), ("sprint_id", "sprint")):
            if source.get(field) is not None:
                return f"{label} #{source[field]}"
    return None


def _age_seconds(created_at: str) -> int | None:
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        return max(0, int((datetime.now(timezone.utc) - created).total_seconds()))
    except (AttributeError, TypeError, ValueError):
        return None


def _reissue(record: outbox.OutboxRecord, status: str, delivery: str, damaged: bool) -> str:
    if delivery in {"accepted", "rejected"}:
        return f"the server already {delivery} it: do not reissue it"
    if status not in {"current", "unsupported"}:
        return f"cannot be reissued: its type is {status}"
    observation = record.record_class == outbox.OBSERVATION
    if observation and delivery == "unknown":
        return ("it may already be on the server: 'sprintctl authority reconcile --apply' lists it under "
                "`delivered_observations` if it is, and it then leaves this list. Otherwise record it "
                "again after rollover")
    if damaged:
        check = "check that the server does not have it, then " if delivery == "unknown" else ""
        return (f"its local copy is damaged, so what is shown here may be wrong: if still wanted, {check}"
                f"{'record it' if observation else 'issue it'} again after rollover from another source")
    if observation:
        return ("record the observation again after rollover, as the served identity; "
                "its payload stays in the archived outbox")
    target = shlex.quote(str(_refs(record).get("aggregate_id")))
    body = _body(record)
    if record.event_type in {"item.transition", "item.done"}:
        command = f"sprintctl item status --id {target} --status {shlex.quote(str(body.get('to_status')))}"
        if body.get("reason"):
            command += f" --reason {shlex.quote(str(body['reason']))}"
    elif record.event_type in {"sprint.activate", "sprint.close"}:
        status_value = "active" if record.event_type == "sprint.activate" else "closed"
        command = f"sprintctl sprint status --id {target} --status {status_value}"
    elif record.event_type == "decision.record":
        command = (f"sprintctl item decide --id {target} --kind {shlex.quote(str(body.get('kind')))} "
                   f"--rationale {shlex.quote(str(body.get('rationale')))}")
    else:
        return "issue the request again after rollover; its payload stays in the archived outbox"
    if delivery == "unknown":
        kind = "sprint" if record.event_type.startswith("sprint.") else "item"
        return (f"it may already have been accepted: check 'sprintctl {kind} show --id {target}' "
                "before you issue it again")
    return f"after rollover, if still wanted: {command}"


def _age_text(seconds: object) -> str:
    if not isinstance(seconds, int):
        return "age unknown"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit} old"
    return f"{seconds}s old"


def render_undelivered(rows: Sequence[dict[str, object]]) -> list[str]:
    if not rows:
        return []
    lines = [f"{len(rows)} record(s) have no proof of delivery and will not be sent "
             "once this stream is closed:", *_render_rows(rows)]
    if any(row["delivery"] == "unknown" for row in rows):
        lines.append(f"  '{RECONCILE}' lists the ones the server already has under `confirmed` "
                     "and `delivered_observations`. Check it before closing the stream.")
    return lines


def render_missing_observations(rows: Sequence[dict[str, object]], limit: int = 20) -> list[str]:
    if not rows:
        return []
    lines = [f"{len(rows)} observation(s) are below the served cursor but not in its ledger:",
             *_render_rows(rows[:limit])]
    if len(rows) > limit:
        lines.append(f"  ... and {len(rows) - limit} more; see --json.")
    return lines


def _render_rows(rows: Sequence[dict[str, object]]) -> list[str]:
    lines = []
    for row in rows:
        lines.append(f"  sequence {row['origin_seq']}: {row['event_type']} {row['event_id']}, "
                     f"{row['target'] or 'no recorded target'}, {_age_text(row['age_seconds'])}")
        lines.append(f"    {row['reissue']}")
    return lines


def render_blocker(blocker: dict[str, object]) -> list[str]:
    verb = "is blocked at" if blocker["blocked"] else "next needs"
    lines = [f"Stream {blocker['origin_stream_id']} {verb} sequence {blocker['origin_seq']} "
             f"({blocker['description']})."]
    stuck = blocker["undeliverable_seq"]
    if stuck is not None and stuck != blocker["origin_seq"]:
        lines.append(f"  After that, sequence {stuck} can never be sent "
                     f"({blocker['undeliverable_description']}).")
    lines.append("  Next:")
    lines.extend(f"    {command}" for command in blocker["next_commands"])
    return lines
