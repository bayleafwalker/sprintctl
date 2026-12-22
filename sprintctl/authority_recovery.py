"""Explain what stops a local authority stream and what recovery would leave behind.

The served ledger admits one stream strictly in sequence.  The first local
record above its high-water is therefore either the next one to send or the
one that stops everything after it.  Nothing here writes, sends or settles.
"""

from __future__ import annotations

import re
import shlex
import sqlite3
from collections.abc import Sequence
from datetime import datetime, timezone

from . import authority_config, contracts, evidence_intake, outbox, proposal_intake, reserve_intake
from .application_common import SUPPORTED_BATCH_TYPES

ACKNOWLEDGE_FLAG = "--acknowledge-undelivered"
RECONCILE = "sprintctl authority reconcile --json"
SYNC = "sprintctl authority sync --json"
DOCTOR = "sprintctl authority doctor --served --check-sequence --json"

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


def type_status(record: outbox.OutboxRecord) -> str:
    """Classify the record's type as current, unsupported, retired or unknown."""
    if contracts.RETIRED_RECORD_TYPE_CLASSES.get(record.event_type) == record.record_class:
        return "retired"
    if contracts.SPRINTCTL_RECORD_TYPE_CLASSES.get(record.event_type) != record.record_class:
        return "unknown"
    return "current" if record.event_type in SUPPORTED_BATCH_TYPES else "unsupported"


def read_receipts(paths, records: Sequence[outbox.OutboxRecord]) -> dict[str, str]:
    """Return the local terminal outcome of every settled command."""
    receipts = {}
    for record in records:
        if record.record_class == outbox.AUTHORITY_COMMAND:
            outcome = authority_config.terminal_authority_outcome(paths, event_id=record.event_id)
            if outcome is not None:
                receipts[record.event_id] = outcome
    return receipts


def record_state(record: outbox.OutboxRecord, receipts: dict[str, str]) -> str:
    """Return ``sendable``, ``settled``, ``quarantined`` or why the type cannot be sent."""
    outcome = receipts.get(record.event_id)
    if outcome is not None:
        return "quarantined" if outcome == _QUARANTINED else "settled"
    status = type_status(record)
    return "sendable" if status == "current" else status


def stream_blocker(
    records: Sequence[outbox.OutboxRecord], receipts: dict[str, str],
    stream_id: str, high_water: int,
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
        (r for r in waiting if record_state(r, receipts) != "sendable"),
        key=lambda r: r.origin_seq, default=None,
    )
    result: dict[str, object] = {
        "origin_stream_id": stream_id, "origin_seq": first.origin_seq,
        "event_id": first.event_id, "event_type": first.event_type,
        "record_class": first.record_class, "state": record_state(first, receipts),
        "blocked": stuck is not None,
        "undeliverable_seq": None if stuck is None else stuck.origin_seq,
        "undeliverable_event_id": None if stuck is None else stuck.event_id,
        "undeliverable_description": None if stuck is None else _describe(stuck, receipts),
    }
    if first.origin_seq != high_water + 1:
        result.update(
            origin_seq=high_water + 1, event_id=None, event_type=None, record_class=None,
            state="missing", blocked=True,
        )
    result["description"] = (
        "no local record found" if result["state"] == "missing" else _describe(first, receipts)
    )
    result["next_commands"] = _next_commands(stream, receipts, str(result["state"]), stream_id)
    return result


def _describe(record: outbox.OutboxRecord, receipts: dict[str, str]) -> str:
    kind = "observation" if record.record_class == outbox.OBSERVATION else "request"
    state = record_state(record, receipts)
    prefix = {"sendable": "unsent "}.get(state, f"{state} ")
    return f"{prefix}{record.event_type} {kind} {record.event_id}"


def _next_commands(stream, receipts, state: str, stream_id: str) -> list[str]:
    if state == "sendable":
        return [SYNC]
    if state in {"settled", "missing"}:
        # The ledger and this checkout disagree; recovery would be a guess.
        return [DOCTOR]
    commands = [r for r in stream if r.record_class == outbox.AUTHORITY_COMMAND]
    if not commands:
        return [DOCTOR]
    rollover = "sprintctl authority rollover --reason '<why>'"
    if all(r.event_id in receipts for r in commands):
        return [rollover]
    return [f"sprintctl authority quarantine --stream-id {stream_id} --reason '<why>'", rollover]


def needs_recovery(blocker: dict[str, object] | None) -> bool:
    """True when only closing the stream, not sending it, can move it on."""
    return blocker is not None and "rollover" in str(blocker["next_commands"])


def undelivered_rows(
    records: Sequence[outbox.OutboxRecord], receipts: dict[str, str], stream_id: str,
    *, high_water: int | None = None,
) -> list[dict[str, object]]:
    """List records that recovery would leave behind without proof of delivery.

    Without a served ``high_water`` the highest locally settled command stands
    in for it, because the authority admits a stream in order.  Observations
    have no local receipt, so one above that point is listed even if a sync
    already sent it.
    """
    stream = [r for r in records if r.origin_stream_id == stream_id]
    if high_water is None:
        high_water = max(
            (r.origin_seq for r in stream
             if receipts.get(r.event_id, _QUARANTINED) != _QUARANTINED), default=0,
        )
    rows = []
    for record in stream:
        if record.record_class == outbox.OBSERVATION:
            if record.origin_seq <= high_water:
                continue
        elif receipts.get(record.event_id, _QUARANTINED) != _QUARANTINED:
            continue
        status = type_status(record)
        rows.append({
            "origin_seq": record.origin_seq, "event_id": record.event_id,
            "event_type": record.event_type, "target": _target(record),
            "created_at": record.created_at, "age_seconds": _age_seconds(record.created_at),
            "valid": status in {"current", "unsupported"},
            "reissue": _reissue(record, status),
        })
    return rows


def pending_native_requests(outbox_path) -> list[dict[str, object]]:
    """List native intake requests that share the outbox file and are still pending."""
    rows = []
    for kind, module in (
        ("evidence", evidence_intake), ("reserve", reserve_intake), ("proposal", proposal_intake),
    ):
        try:
            pending = module.status(outbox_path)[f"pending_{kind}_request_ids"]
        except (ValueError, OSError, sqlite3.Error):
            # An unreadable queue must not look like an empty one.
            pending = [None]
        rows.extend({
            "origin_seq": None, "event_id": request_id, "event_type": f"native {kind} request",
            "target": None, "created_at": None, "age_seconds": None, "valid": True,
            "reissue": f"send it before rollover with 'sprintctl authority {kind}-sync'",
        } for request_id in pending)
    return rows


def _refs(record: outbox.OutboxRecord) -> dict:
    refs = record.payload.get("refs")
    return refs if isinstance(refs, dict) else {}


def _body(record: outbox.OutboxRecord) -> dict:
    body = record.payload.get("payload")
    return body if isinstance(body, dict) else {}


def _target(record: outbox.OutboxRecord) -> str | None:
    refs = _refs(record)
    if refs.get("aggregate_id") is not None:
        target = f"{refs.get('aggregate_type', 'aggregate')} #{refs['aggregate_id']}"
        to_status = _body(record).get("to_status")
        return f"{target} -> {to_status}" if to_status else target
    for source in (refs, record.payload):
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


def _reissue(record: outbox.OutboxRecord, status: str) -> str:
    if status not in {"current", "unsupported"}:
        return f"cannot be reissued: its type is {status}"
    if record.record_class == outbox.OBSERVATION:
        return "record the observation again after rollover; its payload stays in the archived outbox"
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
             "once this stream is closed:"]
    for row in rows:
        place = "unsequenced" if row["origin_seq"] is None else f"sequence {row['origin_seq']}"
        lines.append(f"  {place}: {row['event_type']} {row['event_id'] or '(queue unreadable)'}, "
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
