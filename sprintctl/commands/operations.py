"""Event, authority, pilot, and projection-read command groups.

The callbacks retain the existing CLI runtime seams through an injected
runtime mapping, without importing cli.py.
"""

import json
import os
import re
import shlex
import sqlite3
import socket
import stat
import subprocess
import sys
import time
import uuid
from contextlib import closing
from functools import wraps
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, TextIO
from urllib.parse import urlsplit

import click

from .. import __version__
from .. import application as _application
from .. import backend as _backend
from .. import authority as _authority
from .. import authority_config as _authority_config
from .. import authority_recovery as _recovery
from .. import commands as _commands
from .. import context_candidates as _context_candidates
from .. import context_contract as _context_contract
from .. import contracts as _contracts
from .. import db as _db
from .. import doctor as _doctor
from .. import maintain as _maintain
from .. import observations as _observations
from .. import outbox as _outbox
from .. import evidence_intake as _evidence_intake
from .. import reserve_intake as _reserve_intake
from .. import proposal_intake as _proposal_intake
from .. import pg as _pg
from .. import project as _project
from .. import projection as _projection
from .. import projection_reads as _projection_reads
from .. import release_trailers as _release_trailers
from .. import served as _served
from .. import served_routes as _served_routes
from .. import sync as _sync
from ..cli_support import _redacted_postgres_error
from ..cli_support import note_reservation_activity as _note_reservation_activity
from ..render import render_sprint_doc


# ---------------------------------------------------------------------------
# event
# ---------------------------------------------------------------------------

def _shadow_observation_envelope(event: dict, repo_id: str) -> _contracts.RecordEnvelope | None:
    """Translate one persisted authority event into a pilot observation.

    The current event table remains authoritative.  The pilot therefore uses a
    deterministic UUID derived from its stable repository identity and the
    backend event ID, rather than introducing another identifier allocation
    path.  Only record types classified as observations are eligible.
    """
    event_type = event["event_type"]
    try:
        if _contracts.record_class_for_type(event_type) is not _contracts.RecordClass.OBSERVATION:
            return None
    except ValueError:
        return None
    raw_payload = event.get("payload")
    payload = json.loads(raw_payload) if isinstance(raw_payload, str) else dict(raw_payload or {})
    event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"sprintctl:{repo_id}:event:{event['id']}"))
    return _contracts.Observation(
        event_id=event_id,
        record_type=event_type,
        schema_version="1",
        actor=event["actor"],
        authored_at=event["created_at"],
        refs={
            "repo_id": repo_id,
            "sprint_id": event["sprint_id"],
            "work_item_id": event.get("work_item_id"),
            "authority_event_id": event["id"],
        },
        payload={"source_type": event["source_type"], "event_payload": payload},
    )


def _shadow_source(envelope: _contracts.RecordEnvelope) -> dict:
    """Return the outbox-shaped record used by parity comparison."""
    return {
        "record_class": envelope.record_class.value,
        "event_id": envelope.event_id,
        "event_type": envelope.record_type,
        "actor": envelope.actor,
        "occurred_at": envelope.authored_at,
        "payload": envelope.to_dict(),
        "runtime_session_id": None,
        "basis_revision": envelope.basis_revision,
        "correlation_id": envelope.correlation_id,
        "causation_id": envelope.causation_id,
    }


def _append_sync_observation(event: dict, *, repo_id: str) -> dict:
    """Durably append a post-commit observation to normal sync state.

    A mirror failure never rolls back or hides the already committed authority
    event.  The structured outcome is instead returned to the operator so a
    pilot defect is observable and retryable without changing normal writes.
    """
    try:
        paths = _sync.repository_sync_paths(cwd=Path.cwd())
    except ValueError as exc:
        return {"status": "unavailable", "detail": str(exc)}
    _sync.migrate_legacy_sync_state(paths)
    envelope = _shadow_observation_envelope(event, repo_id)
    if envelope is None:
        return {"status": "unsupported", "event_type": event["event_type"]}
    producer = _outbox.open_outbox(paths.outbox_path)
    try:
        record = _outbox.append_observation(
            producer,
            event_type=envelope.record_type,
            actor=envelope.actor,
            payload=envelope.to_dict(),
            runtime_session_id=None,
            basis_revision=envelope.basis_revision,
            correlation_id=envelope.correlation_id,
            causation_id=envelope.causation_id,
            occurred_at=envelope.authored_at,
            event_id=envelope.event_id,
        )
    except Exception as exc:  # Authority write already committed; surface, do not undo it.
        return {"status": "error", "detail": str(exc)}
    finally:
        producer.close()
    return {
        "status": "mirrored",
        "event_id": record.event_id,
        "event_type": record.event_type,
    }


@click.group()
def event() -> None:
    """Manage events."""


@event.group("observation")
def event_observation() -> None:
    """Manage offline, item-linked evidence observations."""


def _parse_evidence_ref_option(value: str, option_name: str) -> dict:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise click.ClickException(f"{option_name} must be a JSON object: {exc}") from exc
    if not isinstance(parsed, dict):
        raise click.ClickException(f"{option_name} must be a JSON object")
    return parsed


def _item_evidence_sync_paths() -> _sync.RepositorySyncPaths:
    """Return the normal durable observation/projection locations.

    Evidence is part of normal work memory, not an opt-in migration lane.
    Resolving the fixed repository paths here also makes offline appends
    possible before a remote backend is available.
    """
    try:
        paths = _sync.repository_sync_paths(cwd=Path.cwd())
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    _sync.migrate_legacy_sync_state(paths)
    return paths


@event_observation.command("add")
@click.option(
    "--type",
    "event_type",
    type=click.Choice(_observations.ITEM_EVIDENCE_EVENT_TYPES),
    required=True,
)
@click.option("--sprint-id", type=int, required=True, help="Linked sprint ID")
@click.option("--item-id", "work_item_id", type=int, required=True, help="Linked work item ID")
@click.option("--actor", required=True, help="Observation author")
@click.option("--repo-id", default=None, help="Repository scope; defaults to the current repo")
@click.option(
    "--runtime-session-id",
    default=None,
    help="Runtime session correlation; defaults from SPRINTCTL_RUNTIME_SESSION_ID or CODEX_THREAD_ID",
)
@click.option("--summary", default=None, help="Required summary for work.completed")
@click.option(
    "--evidence-ref",
    "evidence_ref_values",
    multiple=True,
    help='Immutable ref JSON: {"kind":"git-commit","source":"repo:name","revision":"..."}',
)
@click.option(
    "--capsule-ref",
    default=None,
    help='session-capsule/v1 artifact ref JSON with an artifact kind and sha256 revision',
)
@click.option("--basis-revision", default=None, help="Aggregate revision observed by the producer")
@click.option("--event-id", default=None, help="Stable observation UUID for idempotent retry")
@click.option("--occurred-at", default=None, help="ISO 8601 observation time; defaults to now")
@click.option("--correlation-id", default=None, help="Optional correlation UUID")
@click.option("--causation-id", default=None, help="Optional causation UUID")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output JSON")
def event_observation_add(
    event_type,
    sprint_id,
    work_item_id,
    actor,
    repo_id,
    runtime_session_id,
    summary,
    evidence_ref_values,
    capsule_ref,
    basis_revision,
    event_id,
    occurred_at,
    correlation_id,
    causation_id,
    as_json,
) -> None:
    """Append evidence without reading or mutating authoritative item state."""
    paths = _item_evidence_sync_paths()
    runtime_session_id = _detect_runtime_session_id(runtime_session_id)
    if runtime_session_id is None:
        raise click.ClickException(
            "runtime session identity is required; pass --runtime-session-id or set "
            "SPRINTCTL_RUNTIME_SESSION_ID"
        )
    if repo_id is None:
        try:
            _root, repo_id, _marker = _backend.resolve_repo_identity(Path.cwd())
        except _backend.BackendConfigError as exc:
            raise click.ClickException(str(exc)) from exc
        if repo_id is None:
            raise click.ClickException("cannot resolve repo_id; pass --repo-id explicitly")
    evidence_refs = [
        _parse_evidence_ref_option(value, "--evidence-ref")
        for value in evidence_ref_values
    ]
    capsule = (
        _parse_evidence_ref_option(capsule_ref, "--capsule-ref")
        if capsule_ref is not None
        else None
    )
    producer = _outbox.open_outbox(paths.outbox_path)
    try:
        existing = _outbox.get_record(producer, event_id) if event_id is not None else None
        duplicate = existing is not None
        occurred_at = occurred_at or (
            existing.occurred_at
            if existing is not None
            else datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
                "+00:00", "Z"
            )
        )
        record = _observations.append_item_evidence_observation(
            producer,
            event_type=event_type,
            actor=actor,
            repo_id=repo_id,
            sprint_id=sprint_id,
            work_item_id=work_item_id,
            evidence_refs=evidence_refs,
            summary=summary,
            capsule_ref=capsule,
            basis_revision=basis_revision,
            event_id=event_id,
            authored_at=occurred_at,
            correlation_id=correlation_id,
            causation_id=causation_id,
            runtime_session_id=runtime_session_id,
        )
        projected = _observations.project_item_evidence(record)
    except (TypeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        producer.close()

    payload = {
        "operation": "event_observation_add",
        "disposition": "duplicate" if duplicate else "appended",
        "observation": projected.to_dict(),
        "outbox_path": str(paths.outbox_path),
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo(
            f"{payload['disposition'].capitalize()} {event_type} observation "
            f"{record.event_id} for item #{work_item_id}; authority unchanged."
        )


@event_observation.command("list")
@click.option("--item-id", "work_item_id", type=int, default=None, help="Filter by work item ID")
@click.option(
    "--type",
    "event_type",
    type=click.Choice(_observations.ITEM_EVIDENCE_EVENT_TYPES),
    default=None,
)
@click.option(
    "--current-basis-revision",
    default=None,
    help="Current aggregate revision used to classify retained observations",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output JSON")
def event_observation_list(work_item_id, event_type, current_basis_revision, as_json) -> None:
    """List local and ingested evidence with explicit stale-basis visibility."""
    paths = _item_evidence_sync_paths()
    records_by_id: dict[str, dict] = {}

    if paths.outbox_path.exists():
        producer = _outbox.open_outbox(paths.outbox_path)
        try:
            for record in _outbox.list_records(producer):
                records_by_id[record.event_id] = {
                    "record": record,
                    "local": True,
                    "ingested": False,
                    "ingest_offset": None,
                }
        finally:
            producer.close()

    watermark = None
    if paths.projection_path.exists():
        cache = _projection.open_cached_projection(paths.projection_path)
        try:
            projected_watermark = _projection.get_watermark(cache)
            watermark = {
                "ingest_offset": projected_watermark.ingest_offset,
                "advanced_at": projected_watermark.advanced_at,
            }
            for cached in _projection.list_cached_records(cache):
                record = _observations.transport_record_from_mapping(cached.record)
                entry = records_by_id.setdefault(
                    record.event_id,
                    {
                        "record": record,
                        "local": False,
                        "ingested": True,
                        "ingest_offset": cached.ingest_offset,
                    },
                )
                if entry["record"] != record:
                    raise click.ClickException(
                        f"local and cached observation {record.event_id} disagree"
                    )
                entry["ingested"] = True
                entry["ingest_offset"] = cached.ingest_offset
        finally:
            cache.close()

    rendered = []
    try:
        observations = _observations.list_item_evidence(
            (entry["record"] for entry in records_by_id.values()),
            work_item_id=work_item_id,
            event_type=event_type,
            current_revision=current_basis_revision,
        )
    except (TypeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    for observation in observations:
        value = observation.to_dict()
        storage = records_by_id[observation.event_id]
        value["storage"] = {
            "local": storage["local"],
            "ingested": storage["ingested"],
            "ingest_offset": storage["ingest_offset"],
        }
        rendered.append(value)

    payload = {
        "observations": rendered,
        "count": len(rendered),
        "watermark": watermark,
        "authority_mutated": False,
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    if not rendered:
        click.echo("No item evidence observations found.")
        return
    for value in rendered:
        click.echo(
            f"{value['event_id']}  {value['event_type']}  item #{value['work_item_id']}  "
            f"basis={value['basis']['classification']}  session={value['runtime_session_id']}"
        )


def _event_add_impl(
    obj,
    sprint_id: str,
    event_type: str,
    actor: str,
    work_item_id: str | None,
    source_type: str,
    payload: str | None,
    as_json: bool,
) -> None:
    sprint_id = _apply_scoped_id(obj, sprint_id, field="sprint")
    if work_item_id is not None:
        work_item_id = _apply_scoped_id(obj, work_item_id, field="item")
    payload_dict: dict | None = None
    if payload:
        try:
            payload_dict = json.loads(payload)
        except json.JSONDecodeError as e:
            click.echo(f"Invalid JSON payload: {e}", err=True)
            sys.exit(1)
    config = _served_config_or_none(obj)
    if config is not None:
        context = _resolved_context(config)
        result = _run_served(
            "event add", _served.event_add, config.served_profile,
            repo_id=config.repo_id, sprint_id=sprint_id, event_type=event_type,
            work_item_id=work_item_id, source_type=source_type, payload=payload_dict,
            resolved_context=context,
        )
        if as_json:
            click.echo(json.dumps({"operation": "event_add", **result}, indent=2))
            return
        click.echo(f"Recorded event #{result['event_id']}: {result['type']}  (actor: {result['actor']})")
        click.echo(_render_resolved_context(context))
        return
    if not actor:
        click.echo("Error: --actor is required for local event writes.", err=True)
        sys.exit(1)
    store, m = _get_store(obj)
    if m.get_sprint(store, sprint_id) is None:
        click.echo(f"Sprint #{sprint_id} not found.", err=True)
        sys.exit(1)
    if work_item_id is not None and m.get_work_item(store, work_item_id) is None:
        click.echo(f"Work item #{work_item_id} not found.", err=True)
        sys.exit(1)
    try:
        eid = m.create_event(
            store, sprint_id, actor, event_type,
            source_type=source_type, work_item_id=work_item_id, payload=payload_dict,
        )
    except (TypeError, ValueError) as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    _note_reservation_activity(store, m, work_item_id)
    backend_config = obj.get("backend_config")
    repo_id = backend_config.repo_id if backend_config is not None else Path.cwd().name
    persisted = next((event for event in m.list_events(store, sprint_id) if event["id"] == eid), None)
    sync_result = (
        _append_sync_observation(persisted, repo_id=repo_id)
        if persisted is not None
        else {"status": "unavailable", "detail": "created event could not be read back"}
    )
    if as_json:
        click.echo(json.dumps({
            "operation": "event_add",
            "event_id": eid,
            "sprint_id": sprint_id,
            "item_id": work_item_id,
            "type": event_type,
            "actor": actor,
            "source": source_type,
            "synchronization": sync_result,
        }, indent=2))
        return
    click.echo(f"Recorded event #{eid}: {event_type}  (actor: {actor})")
    if sync_result["status"] not in {"unsupported"}:
        click.echo(f"Synchronization: {sync_result['status']}")


@event.command("add")
@click.option("--sprint-id", type=str, required=True, help="Sprint ID or repo#id")
@click.option("--type", "--event-type", "event_type", required=True, help="Event type")
@click.option(
    "--actor",
    default=None,
    help="Actor name for local/remote writes; served mode uses the authenticated server actor",
)
@click.option("--item-id", "work_item_id", type=str, default=None, help="Work item ID or repo#id")
@click.option(
    "--source",
    "source_type",
    default="actor",
    type=click.Choice(["actor", "daemon", "system"]),
    help="Source type",
)
@click.option("--payload", default=None, help="JSON payload string")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output created event metadata as JSON")
@click.pass_obj
def event_add(obj, sprint_id: str, event_type, actor, work_item_id: str | None, source_type, payload, as_json) -> None:
    """Record an event."""
    _event_add_impl(obj, sprint_id, event_type, actor, work_item_id, source_type, payload, as_json)


@event.command("log")
@click.option("--sprint-id", type=str, required=True, help="Sprint ID or repo#id")
@click.option("--type", "--event-type", "event_type", required=True, help="Event type")
@click.option(
    "--actor",
    default=None,
    help="Actor name for local/remote writes; served mode uses the authenticated server actor",
)
@click.option("--item-id", "work_item_id", type=str, default=None, help="Work item ID or repo#id")
@click.option(
    "--source",
    "source_type",
    default="actor",
    type=click.Choice(["actor", "daemon", "system"]),
    help="Source type",
)
@click.option("--payload", default=None, help="JSON payload string")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output created event metadata as JSON")
@click.pass_obj
def event_log(obj, sprint_id: str, event_type, actor, work_item_id: str | None, source_type, payload, as_json) -> None:
    """Alias for 'event add'."""
    _event_add_impl(obj, sprint_id, event_type, actor, work_item_id, source_type, payload, as_json)


# ---------------------------------------------------------------------------
# feature-flagged remote authority command path
# ---------------------------------------------------------------------------

_AUTHORITY_COMMAND_TYPES = (
    "item.transition",
    "item.done",
    "sprint.activate",
    "sprint.close",
    "decision.record",
)


def _authority_repo_uuid(repo_root: Path) -> str:
    manifests = sorted(repo_root.glob("*.dispatch.json"))
    try:
        if len(manifests) != 1:
            raise ValueError("expected exactly one root dispatch manifest")
        raw = json.loads(manifests[0].read_text(encoding="utf-8"))
        repository_identity = raw.get("authority_repo_uuid", raw["repo_id"])
        return str(uuid.UUID(str(repository_identity)))
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise _authority_config.AuthorityCommandConfigError(
            "authority commands require exactly one root *.dispatch.json with a "
            "committed UUID authority_repo_uuid (legacy UUID repo_id is also accepted)"
        ) from exc




def _find_pending_served_status_record(
    outbox_path: Path,
    *,
    record_type: str,
    aggregate_id: int,
    to_status: str | None,
    reason: str | None = None,
    aggregate_uuid: str | None = None,
    basis_revision: str | None = None,
) -> _outbox.OutboxRecord | None:
    """Find an earlier durable request for the exact unchanged transition.

    A direct served invocation can fail after append but before the authority
    admits the record.  Re-minting creates a later origin sequence and can
    only deepen that gap.  Keep the check deliberately conservative: callers
    must use the ordered outbox replay path to resolve the prior request.

    For a release into ``pending``, ``reason`` is part of what "the exact
    unchanged transition" means: a pending durable request with a different
    reason is not this request replayed, it is a second, distinct release
    attempt racing the first. Silently reusing the stale record would report
    (and event-log) the wrong reason, so that case is refused outright rather
    than matched.
    """

    producer = _outbox.open_outbox(outbox_path)
    try:
        for record in _outbox.list_records(producer):
            if (
                record.record_class != _outbox.AUTHORITY_COMMAND
                or record.event_type != record_type
            ):
                continue
            try:
                command = _contracts.record_from_dict(record.payload)
            except (TypeError, ValueError):
                continue
            if not isinstance(command, _contracts.AuthorityCommand):
                continue
            paths = _authority_config.authority_command_paths(cwd=Path.cwd())
            if _authority_config.is_terminal_authority_decision(paths, event_id=record.event_id):
                continue
            if (
                command.refs.get("aggregate_id") == aggregate_id
                and (aggregate_uuid is None or command.refs.get("aggregate_uuid") == aggregate_uuid)
                and command.payload.get("to_status") == to_status
                and (basis_revision is None or command.basis_revision == basis_revision)
            ):
                if to_status == "pending" and command.payload.get("reason") != reason:
                    raise click.ClickException(
                        f"a pending durable release request for item #{aggregate_id} already exists "
                        f"with reason {command.payload.get('reason')!r} (event "
                        f"{record.event_id}); retry this exact command with that reason, "
                        "not a new one"
                    )
                return record
    finally:
        producer.close()
    return None




def _read_local_stream(paths) -> tuple[list[_outbox.OutboxRecord], _recovery.Receipts]:
    producer = _outbox.open_outbox(paths.outbox_path)
    try:
        records = _outbox.list_records(producer)
        damaged = _outbox.damaged_rows(producer)
    finally:
        producer.close()
    return records, _recovery.read_receipts(paths, records, damaged)


def _served_stream_blocker(
    paths, durable: _outbox.OutboxRecord, exc: Exception, actor: str | None = None,
) -> str | None:
    """Explain a served sequence gap that an earlier local record causes.

    The served rejection reaches the client as text only, so the expected
    sequence is read from it.  Returns ``None`` for any other failure: only
    then can repeating the same command succeed.
    """
    expected = _recovery.expected_sequence(str(exc), durable)
    if expected is None:
        return None
    records, receipts = _read_local_stream(paths)
    blocker = _recovery.stream_blocker(
        records, receipts, durable.origin_stream_id, expected - 1, actor
    )
    if blocker is None:
        return None
    if blocker["state"] == "settled":
        # Usually another session settled it in the meantime, so this now works.
        return (f"Sequence {expected} is settled locally. Retry this exact command; if it fails "
                f"the same way, run '{_recovery.RECONCILE}'.")
    return _stream_blocked_message(records, receipts, blocker)


def _stream_blocked_message(records, receipts, blocker: dict[str, object]) -> str:
    """Render a blocker for a status error.

    Quarantine is not advised here: reconcile is what lists the records it
    would strand.  Once quarantined, only rollover is left, so list them now.
    """
    lines = []
    blocker = {**blocker, "blocked": True}
    if _recovery.needs_recovery(blocker):
        if len(blocker["next_commands"]) > 1:
            blocker["next_commands"] = [_recovery.RECONCILE]
        else:
            lines = _recovery.render_undelivered(_recovery.undelivered_rows(
                records, receipts, str(blocker["origin_stream_id"]),
                high_water=int(blocker["origin_seq"]) - 1,
            ))
    elif blocker["next_commands"] == [_recovery.SYNC]:
        blocker["next_commands"] = [_recovery.RECONCILE, _recovery.SYNC]
    return "\n".join([
        *lines, *_recovery.render_blocker(blocker),
        "  Repeating this command cannot succeed until that is resolved.",
    ])


def _known_stream_blocker(
    config, paths, durable: _outbox.OutboxRecord | None, actor: str,
) -> str | None:
    """Return why a status request cannot be admitted, before one is minted.

    A request minted into a stream that is already stuck can never be sent and
    makes ``authority rollover`` refuse.  The served cursor is read only when
    the outbox holds a record that can never be sent.  If it cannot be read,
    the authority's own answer decides.
    """
    records, receipts = _read_local_stream(paths)
    if durable is not None and _recovery.record_state(durable, receipts, actor) == "damaged":
        return (f"This request was recorded before, at sequence {durable.origin_seq} ({durable.event_id}), "
                f"but its local copy is damaged and cannot be sent. Run '{_recovery.RECONCILE}'.")
    unknown = _recovery.damaged_request(records, receipts) if durable is None else None
    if unknown is not None:
        # Wherever the served cursor is: a new request could repeat a decided one.
        return (f"The local copy of the record at sequence {unknown.origin_seq} ({unknown.event_id}) is "
                "damaged and has no recorded outcome. It may be this same request, already accepted by "
                f"the server. Run '{_recovery.RECONCILE}'.")
    stuck = [
        r for r in records
        if _recovery.record_state(r, receipts, actor) not in {"sendable", "settled"}
        and (durable is None or (r.origin_stream_id == durable.origin_stream_id
                                 and r.origin_seq < durable.origin_seq))
    ]
    if not stuck:
        return None
    try:
        cursors = _served.read_records(
            config.served_profile, repo_id=config.repo_id, after_offset=0, limit=1,
        )["stream_high_water"]
        high_water = int(cursors.get(stuck[-1].origin_stream_id, 0))
    except Exception as exc:  # noqa: BLE001 - advisory read; arbitration reports real failures
        click.echo(
            f"Note: the served cursor could not be read ({_served_failure_detail(exc)}). Local "
            f"sequence {stuck[-1].origin_seq} ({stuck[-1].event_type}) can never be sent and may "
            f"block this request. If it fails, run '{_recovery.RECONCILE}'.", err=True,
        )
        return None
    if stuck[-1].origin_seq <= high_water:
        return None
    blocker = _recovery.stream_blocker(
        records, receipts, stuck[-1].origin_stream_id, high_water, actor
    )
    return None if blocker is None else _stream_blocked_message(records, receipts, blocker)


def _authority_rollout_status() -> _authority_config.AuthorityCommandStatus:
    try:
        return _authority_config.authority_command_status(cwd=Path.cwd())
    except _authority_config.AuthorityCommandConfigError as exc:
        raise click.ClickException(str(exc)) from exc


def _authority_command_target(store, m, record_type: str, aggregate_id: int):
    if record_type in {"item.transition", "item.done", "decision.record"}:
        item = m.get_work_item(store, aggregate_id)
        if item is None:
            raise click.ClickException(f"Item #{aggregate_id} not found")
        return "item", item, item["aggregate_uuid"]
    sprint = m.get_sprint(store, aggregate_id)
    if sprint is None:
        raise click.ClickException(f"Sprint #{aggregate_id} not found")
    return "sprint", sprint, sprint["aggregate_uuid"]


def _authority_basis_revision(
    store,
    m,
    record_type: str,
    aggregate_id: int,
    aggregate: dict,
) -> str:
    if record_type in {"item.transition", "item.done", "decision.record"}:
        return _authority.item_revision(aggregate)
    return _authority.sprint_revision(aggregate)


def _mint_authority_command_record(
    *,
    record_type: str,
    actor: str,
    refs: dict[str, object],
    payload: dict,
    basis_revision: str | None,
    outbox_path: Path,
    event_id: str | None = None,
    correlation_id: str | None = None,
    runtime_session_id: str | None = None,
) -> _outbox.OutboxRecord:
    """Build one immutable ``_contracts.AuthorityCommand`` envelope and
    durably append it to the local producer outbox (``.sprintctl/authority-
    command-outbox.db``), returning the appended durable ``OutboxRecord``.

    That record's origin_stream_id/origin_seq/schema_version/payload_sha256/
    created_at (assigned by the outbox append itself, not fabricated here) are
    exactly the shape a served operation's ``record`` argument requires --
    see ``_RECORD_DEFINITION`` in :mod:`sprintctl.vuoro_adapter`.

    Pure extraction of the record-construction step ``authority submit`` has
    always performed when minting a brand-new command (not its idempotent-
    retry path, which looks up a pre-existing durable record by event_id
    instead of minting one). Shared by ``authority submit`` and any other
    command path that needs to mint one durable authority-command envelope,
    e.g. served-mode item/sprint status transitions routed through
    ``work.lifecycle.arbitrate``.
    """

    request = _contracts.AuthorityCommand(
        event_id=event_id or str(uuid.uuid4()),
        record_type=record_type,
        schema_version="1",
        actor=actor,
        authored_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        refs=refs,
        payload=payload,
        basis_revision=basis_revision,
        correlation_id=(
            correlation_id if correlation_id is not None else (event_id or str(uuid.uuid4()))
        ),
    )
    producer = _outbox.open_outbox(outbox_path)
    try:
        runtime_detect = (
            __runtime_source.get("_detect_runtime_session_id", _detect_runtime_session_id)
            if __runtime_source is not None
            else _detect_runtime_session_id
        )
        return _outbox.append_authority_command(
            producer,
            request,
            runtime_session_id=(
                runtime_session_id
                if runtime_session_id is not None
                else runtime_detect(None)
            ),
        )
    finally:
        producer.close()


def _served_record_argument(durable: _outbox.OutboxRecord) -> dict[str, object]:
    """Shape a durable ``OutboxRecord`` into the plain JSON dict a served
    operation's ``record`` input expects (``_RECORD_DEFINITION`` in
    :mod:`sprintctl.vuoro_adapter`).

    Deliberately a small local duplicate of
    ``sprintctl.application.record_to_dict`` rather than a reuse of it:
    ``sprintctl.application`` imports ``sprintctl.cutover``, which chains
    through ``sprintctl.doctor`` to ``sprintctl.pg_migrations``, and served-
    mode call sites must stay free of that import (see
    ``tests/test_served.py::test_served_and_its_optional_dependencies_never_import_postgres_modules``).
    cli.py itself already imports pg-touching modules for local/remote-mode
    commands, so this constraint is about served.py's own dependency surface,
    not about cli.py -- but this shaping is kept next to the served-mode call
    sites that need it rather than reaching into ``application`` out of
    habit.
    """

    return {
        "origin_stream_id": durable.origin_stream_id,
        "origin_seq": durable.origin_seq,
        "event_id": durable.event_id,
        "schema_version": durable.schema_version,
        "record_class": durable.record_class,
        "event_type": durable.event_type,
        "actor": durable.actor,
        "runtime_session_id": durable.runtime_session_id,
        "occurred_at": durable.occurred_at,
        "basis_revision": durable.basis_revision,
        "correlation_id": durable.correlation_id,
        "causation_id": durable.causation_id,
        "payload": json.loads(json.dumps(durable.payload)),
        "payload_sha256": durable.payload_sha256,
        "created_at": durable.created_at,
    }


@click.group("authority")
def authority_commands() -> None:
    """Operate the feature-flagged remote authority command journal."""


@authority_commands.command("status")
@click.option("--json", "as_json", is_flag=True, default=False)
def authority_status(as_json: bool) -> None:
    """Show rollout mode and local durable command counts without secrets."""
    status = _authority_rollout_status()
    payload = status.to_dict()
    payload["outbox_records"] = 0
    payload["pending_records"] = []
    if status.paths.outbox_path.exists():
        producer = _outbox.open_outbox(status.paths.outbox_path)
        try:
            records = _outbox.list_records(producer)
            payload["outbox_records"] = len(records)
            payload["pending_records"] = [
                {
                    "event_id": record.event_id,
                    "origin_stream_id": record.origin_stream_id,
                    "origin_seq": record.origin_seq,
                    "record_class": record.record_class,
                    "event_type": record.event_type,
                }
                for record in records
                if not (
                    record.record_class == _outbox.AUTHORITY_COMMAND
                    and _authority_config.is_terminal_authority_decision(
                        status.paths, event_id=record.event_id
                    )
                )
            ]
        finally:
            producer.close()
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo(f"Authority command mode: {payload['mode']}")
        click.echo(f"Durable producer records: {payload['outbox_records']}")
        click.echo(f"Pending producer records: {len(payload['pending_records'])}")
        for record in payload["pending_records"]:
            click.echo(
                "  "
                f"{record['origin_stream_id']}#{record['origin_seq']} "
                f"{record['event_type']} ({record['event_id']})"
            )


@authority_commands.command("doctor")
@click.option("--served", "as_served", is_flag=True, help="Use the configured served owner.")
@click.option("--check-permissions", is_flag=True, help="Inspect current terminal directory ownership and exact 0700 mode.")
@click.option("--check-sequence", is_flag=True, help="Compare local producer metadata with the served stream cursor.")
@click.option("--write-probe-reservation-id", type=click.IntRange(min=1, max=2**63-1),
              help="Explicitly touch this active reservation in the current session after clean reads.")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def authority_doctor(obj, as_served, check_permissions, check_sequence,
                     write_probe_reservation_id, as_json) -> None:
    """Inspect authority preflight evidence; unknown checks fail closed.

    Without an explicit reservation probe this performs reads only. A successful
    diagnostic never grants permission for another operation.
    """
    from .. import authority_doctor as diagnostic
    from ..reservation import ambient_session_id

    config = _served_config_or_none(obj)
    if config is None:
        raise click.ClickException("authority doctor requires a configured served backend")
    if not check_permissions and not check_sequence:
        check_permissions = check_sequence = True
    try:
        paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    except _authority_config.AuthorityCommandConfigError as error:
        raise click.ClickException(str(error)) from error
    report = diagnostic.diagnose(
        paths, config.served_profile, repo_id=config.repo_id,
        check_permissions=check_permissions, check_sequence=check_sequence,
        probe_reservation_id=write_probe_reservation_id, session_id=ambient_session_id(),
    )
    if as_json:
        click.echo(json.dumps(report, indent=2))
    else:
        click.echo(f"Authority preflight: {report['status']}")
        for name, check in report["checks"].items():
            click.echo(f"  {name}: {check['status']} ({check['reason']})")
            for line in diagnostic.render_details(check):
                click.echo(f"    {line}")
        for row in report["streams"]:
            if row["role"] != "current":
                for line in diagnostic.render_stream(row):
                    click.echo(f"  {line}")
        click.echo(report["scope"])
    if report["status"] != "pass":
        raise SystemExit(1)


def _served_authority_pages(
    read_page, *, page_size: int = 250, offset_key: str = "ingest_offset", after: int = 0,
) -> list[dict[str, object]]:
    """Read an offset-paginated served authority stream to completion."""
    values: list[dict[str, object]] = []
    while True:
        page = read_page(after, page_size)
        if not isinstance(page, list):
            raise click.ClickException("served authority audit returned an invalid page")
        values.extend(page)
        if len(page) < page_size:
            return values
        last = page[-1]
        try:
            after = int(last[offset_key])
        except (KeyError, TypeError, ValueError) as exc:
            raise click.ClickException("served authority audit returned an invalid offset") from exc


@authority_commands.command("reconcile")
@click.option("--apply", "apply_changes", is_flag=True, default=False,
              help="Write local receipts for the commands the served ledger settles. Refused if a "
                   "command conflicts with the ledger; records that only block the stream are "
                   "reported and left alone.")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def authority_reconcile(obj, apply_changes: bool, as_json: bool) -> None:
    """Audit the local outbox against the authoritative served ledger.

    This is deliberately served-led.  It never replays a record, changes a
    served cursor, or reconstructs a decision.  ``--apply`` writes only local
    receipts: served decisions settle matching commands; an old local sequence
    below the served stream high-water but absent from that ledger is marked as
    absent, so it cannot block newer served work forever.

    Records of a retired type are listed under ``retired`` and nothing else:
    they are never settled, even when the served ledger decided them, and they
    do not stop ``--apply`` from settling current records.

    ``conflicts`` also names the first record of each stream that can never be
    sent (``stream-blocked``), so an empty list means the stream can advance.
    Such an entry does not refuse ``--apply``.
    """
    config = _served_config_or_none(obj)
    if config is None:
        raise click.ClickException("authority reconcile requires a served backend")
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    records, receipts = _read_local_stream(paths)
    # Terminal receipts are local dispositions, not retry candidates.  Keep
    # immutable command rows for audit, but never report a quarantined or
    # served-confirmed row as pending on a later reconciliation.
    local = [
        r for r in records
        if r.record_class == _outbox.AUTHORITY_COMMAND and r.event_id not in receipts
    ]

    remote_stream_high_water: dict[str, int] = {}

    def read_record_page(after: int, limit: int) -> object:
        response = _run_served(
            "authority reconcile", _served.read_records,
            config.served_profile, repo_id=config.repo_id,
            after_offset=after, limit=limit,
        )
        cursors = response.get("stream_high_water", {})
        if not isinstance(cursors, dict):
            raise click.ClickException("served authority audit returned invalid stream cursors")
        for stream_id, high_water in cursors.items():
            if not isinstance(stream_id, str) or isinstance(high_water, bool):
                raise click.ClickException("served authority audit returned invalid stream cursors")
            try:
                parsed_high_water = int(high_water)
            except (TypeError, ValueError) as exc:
                raise click.ClickException("served authority audit returned invalid stream cursors") from exc
            if parsed_high_water < 0:
                raise click.ClickException("served authority audit returned invalid stream cursors")
            remote_stream_high_water[stream_id] = max(
                remote_stream_high_water.get(stream_id, 0), parsed_high_water
            )
        return response.get("records")

    remote_entries = _served_authority_pages(read_record_page)
    if remote_stream_high_water:
        # The server reads a page and its cursors in separate statements, so a
        # cursor can cover a record committed after the page was read.  Reading
        # on from the last offset fetches every such record; keep the earlier
        # cursors, which this second read is guaranteed to cover.
        cursors = dict(remote_stream_high_water)
        try:
            last_offset = max((int(e["ingest_offset"]) for e in remote_entries), default=0)
            remote_entries += [
                entry for entry in _served_authority_pages(read_record_page, after=last_offset)
                if int(entry["ingest_offset"]) > last_offset
            ]
        except (KeyError, TypeError, ValueError) as exc:
            raise click.ClickException("served authority audit returned an invalid record") from exc
        remote_stream_high_water = cursors
    decisions = _served_authority_pages(
        lambda after, limit: _run_served(
            "authority reconcile", _served.read_decisions,
            config.served_profile, repo_id=config.repo_id,
            after_offset=after, limit=limit,
        ).get("decisions"), offset_key="decision_ingest_offset",
    )
    remote_by_event: dict[str, tuple[_outbox.OutboxRecord, int]] = {}
    remote_high_water: dict[str, int] = {}
    for entry in remote_entries:
        try:
            record_data = entry["record"]
            if not isinstance(record_data, dict):
                raise TypeError("record is not an object")
            record = _outbox.OutboxRecord(**record_data)
            offset = int(entry["ingest_offset"])
        except (KeyError, TypeError, ValueError) as exc:
            raise click.ClickException("served authority audit returned an invalid record") from exc
        remote_by_event[record.event_id] = (record, offset)
        remote_high_water[record.origin_stream_id] = max(
            remote_high_water.get(record.origin_stream_id, 0), record.origin_seq
        )
    for stream_id, high_water in remote_stream_high_water.items():
        remote_high_water[stream_id] = max(remote_high_water.get(stream_id, 0), high_water)
    decisions_by_request = {
        str(value["request_event_id"]): value for value in decisions
        if isinstance(value.get("request_event_id"), str)
    }

    allowed = frozenset({_outbox.OBSERVATION, _outbox.AUTHORITY_COMMAND})
    confirmed: list[tuple[_outbox.OutboxRecord, dict[str, object]]] = []
    absent: list[_outbox.OutboxRecord] = []
    conflicts: list[dict[str, object]] = []
    pending: list[_outbox.OutboxRecord] = []
    damaged: set[str] = set()
    retired: list[dict[str, object]] = []
    for record in local:
        # The outbox is immutable, so installations upgraded after live claim
        # commands were retired can still contain their old rows.  Those rows
        # must remain auditable, but reconciliation cannot fingerprint them as
        # current authority commands or turn them into pending replay work.
        if _contracts.RETIRED_RECORD_TYPE_CLASSES.get(record.event_type) == record.record_class:
            high_water = remote_high_water.get(record.origin_stream_id, 0)
            if record.event_id in remote_by_event:
                position = "in-served-ledger"
            elif record.origin_seq <= high_water:
                position = "below-served-high-water"
            else:
                position = "after-served-high-water"
            retired.append({
                "event_id": record.event_id, "origin_stream_id": record.origin_stream_id,
                "origin_seq": record.origin_seq, "event_type": record.event_type,
                "served_position": position,
                "blocks_stream": record.origin_seq == high_water + 1,
            })
            continue
        try:
            classified = _contracts.record_class_for_type(record.event_type).value
        except ValueError:
            conflicts.append({"event_id": record.event_id, "origin_seq": record.origin_seq,
                              "reason": "local-event-type-unclassified"})
            continue
        if classified != record.record_class:
            conflicts.append({"event_id": record.event_id, "origin_seq": record.origin_seq,
                              "reason": "local-record-class-mismatch"})
            continue
        remote = remote_by_event.get(record.event_id)
        if remote is None:
            if record.origin_seq <= remote_high_water.get(record.origin_stream_id, 0):
                absent.append(record)
            else:
                pending.append(record)
            continue
        remote_record, offset = remote
        if record.event_id not in receipts.damaged and (
            remote_record.event_type, remote_record.record_class
        ) != (record.event_type, record.record_class):
            # The two records cannot match, and a served type that is not
            # classified this way has no canonical fingerprint to compare.
            conflicts.append({"event_id": record.event_id, "origin_seq": record.origin_seq,
                              "served_ingest_offset": offset, "reason": "semantic-record-mismatch"})
            continue
        try:
            remote_hash = _pg._prepare_ingest_record(remote_record, allowed_classes=allowed).record_sha256
        except (TypeError, ValueError):
            conflicts.append({"event_id": record.event_id, "origin_seq": record.origin_seq,
                              "served_ingest_offset": offset, "reason": "served-record-invalid",
                              "detail": _recovery.DAMAGE, "next_step": _recovery.served_damage_step(offset)})
            continue
        local_hash = None
        if record.event_id not in receipts.damaged:
            local_hash = _pg._prepare_ingest_record(record, allowed_classes=allowed).record_sha256
        position = (record.origin_stream_id, record.origin_seq)
        if position != (remote_record.origin_stream_id, remote_record.origin_seq) or (
            local_hash not in {None, remote_hash}
        ):
            conflicts.append({"event_id": record.event_id, "origin_seq": record.origin_seq,
                              "served_ingest_offset": offset, "reason": "semantic-record-mismatch"})
            continue
        if local_hash is None:
            # The served record is intact and has the same identity and place in
            # the stream, so its decision stands whatever happened to this copy.
            damaged.add(record.event_id)
        decision = decisions_by_request.get(record.event_id)
        if decision is None:
            conflicts.append({"event_id": record.event_id, "origin_seq": record.origin_seq,
                              "served_ingest_offset": offset, "reason": "served-decision-missing"})
            continue
        outcome = decision.get("outcome")
        if outcome not in {"accepted", "rejected"}:
            conflicts.append({"event_id": record.event_id, "origin_seq": record.origin_seq,
                              "served_ingest_offset": offset, "reason": "served-decision-invalid"})
            continue
        confirmed.append((record, decision))

    # An observation has no decision and refuses nothing.  Only a served copy
    # that was compared proves delivery; those that rollover, which reads no
    # server, could not know about are listed, and --apply keeps the proof.
    delivered: list[_outbox.OutboxRecord] = []
    observation_conflicts: list[dict[str, object]] = []
    unproven = {
        row["event_id"] for stream_id in dict.fromkeys(r.origin_stream_id for r in records)
        for row in _recovery.undelivered_rows(
            records, receipts, stream_id,
            ledger=_authority_config.delivered_observations(paths, stream_id))
    }
    for record in records:
        if (record.record_class != _outbox.OBSERVATION or record.event_id not in remote_by_event
                or _recovery.type_status(record) == "unknown"):
            continue
        remote_record, offset = remote_by_event[record.event_id]
        conflict = {"event_id": record.event_id, "origin_seq": record.origin_seq,
                    "served_ingest_offset": offset}
        try:
            remote_hash = _pg._prepare_ingest_record(remote_record, allowed_classes=allowed).record_sha256
        except (TypeError, ValueError):
            observation_conflicts.append({
                **conflict, "reason": "served-record-invalid", "detail": _recovery.DAMAGE,
                "next_step": _recovery.served_damage_step(offset)})
            continue
        if (record.origin_stream_id, record.origin_seq) != (
            remote_record.origin_stream_id, remote_record.origin_seq
        ) or (
            record.event_id not in receipts.damaged
            and _pg._prepare_ingest_record(record, allowed_classes=allowed).record_sha256 != remote_hash
        ):
            observation_conflicts.append({**conflict, "reason": "semantic-record-mismatch"})
        elif record.event_id in unproven:
            delivered.append(record)

    # Recovery comes after --apply, so judge it by the receipts --apply writes.
    settling = {r.event_id: str(d["outcome"]) for r, d in confirmed}
    settling.update({r.event_id: "absent-from-served-ledger" for r in absent})
    if not conflicts:
        receipts.update(settling)
    stream_blockers = []
    undelivered: list[dict[str, object]] = []
    stream_conflicts: list[dict[str, object]] = []
    conflicting = {row["event_id"] for row in conflicts}
    actor = None
    if any(r.record_class == _outbox.OBSERVATION
           and r.origin_seq > remote_high_water.get(r.origin_stream_id, 0) for r in records):
        # Only an unsent observation depends on who this profile is.
        try:
            actor = _served.identity_current(
                config.served_profile, repo_id=config.repo_id
            )["actor"]
        except Exception as exc:  # noqa: BLE001 - the ledger audit stands without it
            click.echo(
                f"Note: the served identity could not be read ({_served_failure_detail(exc)}); "
                "observations recorded as another actor are not detected.", err=True,
            )
    for stream_id in dict.fromkeys(r.origin_stream_id for r in records):
        high_water = remote_high_water.get(stream_id, 0)
        blocker = _recovery.stream_blocker(records, receipts, stream_id, high_water, actor)
        if blocker is None:
            continue
        stream_blockers.append(blocker)
        if _recovery.needs_recovery(blocker):
            undelivered += _recovery.undelivered_rows(
                records, receipts, stream_id, high_water=high_water, ledger=remote_by_event,
                # Every served decision counts, also for a record in conflict.
                outcomes={event_id: str(d["outcome"]) for event_id, d in decisions_by_request.items()
                          if d.get("outcome") in {"accepted", "rejected"}},
            )
        if settling and not apply_changes and not conflicts:
            blocker["next_commands"] = [
                "sprintctl authority reconcile --apply", *blocker["next_commands"]
            ]
        event_id = blocker["undeliverable_event_id"] or blocker["event_id"]
        if blocker["blocked"] and event_id not in conflicting:
            stream_conflicts.append({
                "event_id": event_id,
                "origin_seq": blocker["undeliverable_seq"] or blocker["origin_seq"],
                "reason": "stream-blocked",
            })

    missing = _recovery.missing_observations(records, remote_high_water, remote_by_event, receipts)

    if apply_changes and conflicts:
        raise click.ClickException("served authority reconciliation has conflicts; no local receipts were written")
    applied_confirmed = 0
    applied_absent = 0
    if apply_changes:
        for record, decision in confirmed:
            _authority_config.mark_terminal_authority_decision(
                paths, event_id=record.event_id, outcome=str(decision["outcome"]),
                served_decision=decision,
            )
            applied_confirmed += 1
        for record in absent:
            _authority_config.mark_terminal_authority_decision(
                paths, event_id=record.event_id, outcome="absent-from-served-ledger",
            )
            applied_absent += 1
        for stream_id in dict.fromkeys(r.origin_stream_id for r in delivered):
            _authority_config.record_delivered_observations(
                paths, stream_id, [r.event_id for r in delivered if r.origin_stream_id == stream_id])
    damaged_next = [
        *([] if apply_changes else ["sprintctl authority reconcile --apply"]), _recovery.ROLLOVER
    ]
    payload = {
        "served_authoritative": True,
        "remote_record_count": len(remote_entries),
        "remote_stream_high_water": remote_high_water,
        "confirmed": [{"event_id": r.event_id, "origin_seq": r.origin_seq,
                       "outcome": d["outcome"],
                       **({"local_damage": _recovery.DAMAGE, "next_commands": damaged_next}
                          if r.event_id in damaged else {})} for r, d in confirmed],
        "absent_from_served_ledger": [{"event_id": r.event_id, "origin_seq": r.origin_seq}
                                       for r in absent],
        "pending_after_served_high_water": [{"event_id": r.event_id, "origin_seq": r.origin_seq}
                                              for r in pending],
        "retired": retired,
        "delivered_observations": [{"event_id": r.event_id, "origin_seq": r.origin_seq}
                                   for r in delivered],
        "conflicts": conflicts + observation_conflicts + stream_conflicts,
        "stream_blockers": stream_blockers,
        "undelivered": undelivered,
        "observations_missing_from_served_ledger": missing,
        "applied_confirmed": applied_confirmed,
        "applied_absent": applied_absent,
        "applied_delivered_observations": len(delivered) if apply_changes else 0,
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo("Served-authoritative reconciliation: "
                   f"{len(confirmed)} confirmed, {len(absent)} absent, "
                   f"{len(pending)} pending, {len(retired)} retired, "
                   f"{len(conflicts + observation_conflicts)} conflicts, {len(stream_conflicts)} blocked streams.")
        for row in conflicts + observation_conflicts:
            click.echo(f"  sequence {row['origin_seq']}: {row['reason']} ({row['event_id']})")
            if "next_step" in row:
                click.echo(f"    {row['detail']}. {row['next_step']}")
        for record, decision in confirmed:
            if record.event_id in damaged:
                click.echo(f"  sequence {record.origin_seq}: the server {decision['outcome']} "
                           f"{record.event_id}, but in the local copy {_recovery.DAMAGE}. "
                           "Do not issue it again. Next:")
                for command in damaged_next:
                    click.echo(f"    {command}")
        for row in retired:
            click.echo(f"  sequence {row['origin_seq']}: retired {row['event_type']} "
                       f"({row['event_id']}), {row['served_position']}")
        if delivered:
            click.echo(f"{len(delivered)} observation(s) are on the server without local proof"
                       + ("; it is now recorded:" if apply_changes else "; --apply records it:"))
            for record in delivered:
                click.echo(f"  sequence {record.origin_seq}: {record.event_type} {record.event_id}")
        for line in _recovery.render_missing_observations(missing):
            click.echo(line)
        for line in _recovery.render_undelivered(undelivered):
            click.echo(line)
        for blocker in stream_blockers:
            for line in _recovery.render_blocker(blocker):
                click.echo(line)


def _acknowledge_undelivered_option(command):
    return click.option(
        _recovery.ACKNOWLEDGE_FLAG, "acknowledged", metavar="DIGEST", default=None,
        help="With --apply, accept that the records listed by the dry run will never be sent. "
             "DIGEST is the value the dry run printed; it is refused if the list has changed.",
    )(command)


def _require_undelivered_acknowledgement(
    undelivered: list[dict[str, object]], acknowledged: str | None, digest: str
) -> None:
    if acknowledged is None and not any(row["valid"] for row in undelivered):
        return
    if acknowledged == digest:
        return
    problem = (
        "valid records would be left behind" if acknowledged is None
        else "the records left behind are not the ones that were acknowledged"
    )
    raise click.ClickException("\n".join([
        f"{problem}; nothing was written",
        *_recovery.render_undelivered(undelivered),
        f"To accept this list, repeat with {_recovery.ACKNOWLEDGE_FLAG} {digest}.",
    ]))


def _echo_apply_command(command: list[str], undelivered, digest: str) -> None:
    if any(row["valid"] for row in undelivered):
        command = [*command, _recovery.ACKNOWLEDGE_FLAG, digest]
    click.echo("To apply exactly this:\n    " + shlex.join(command))


@authority_commands.command("quarantine")
@click.option("--stream-id", required=True, help="Origin stream UUID to close locally.")
@click.option("--reason", required=True, help="Auditable reason the stream cannot be reconciled.")
@click.option("--apply", "apply_changes", is_flag=True, default=False,
              help="Write local quarantine receipts; without it, only audit the target.")
@_acknowledge_undelivered_option
@click.option("--json", "as_json", is_flag=True, default=False)
def authority_quarantine(
    stream_id: str, reason: str, apply_changes: bool, acknowledged: str | None, as_json: bool,
) -> None:
    """Quarantine one irreconcilable local authority stream without replaying it.

    This is intentionally local-only.  It neither reads nor writes served
    state, leaves immutable outbox rows untouched, and requires an explicit
    rationale recorded beside every terminal receipt.  Use only after a
    served-led reconciliation audit cannot establish a safe outcome.

    Lists every record without proof of delivery that closing the stream leaves
    behind.  If one is valid, ``--apply`` needs the digest the dry run printed.
    The list is checked again under the producer write lock.
    """
    try:
        canonical_stream_id = str(uuid.UUID(stream_id))
    except (TypeError, ValueError) as exc:
        raise click.ClickException("stream-id must be a UUID") from exc
    if canonical_stream_id != stream_id:
        raise click.ClickException("stream-id must be a canonical UUID")
    if not reason.strip():
        raise click.ClickException("reason must be non-empty")
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    producer = _outbox.open_outbox(paths.outbox_path)
    try:
        if apply_changes:
            # Producers append under this lock, so the list cannot change
            # between the check and the last receipt.
            producer.execute("BEGIN IMMEDIATE")
        local = _outbox.list_records(producer)
        receipts = _recovery.read_receipts(paths, local, _outbox.damaged_rows(producer))
        records = [
            record for record in local
            if record.record_class == _outbox.AUTHORITY_COMMAND
            and record.origin_stream_id == canonical_stream_id
            and record.event_id not in receipts
        ]
        if not records:
            raise click.ClickException("no pending authority commands found for stream-id")
        undelivered = _recovery.undelivered_rows(
            local, receipts, canonical_stream_id,
            ledger=_authority_config.delivered_observations(paths, canonical_stream_id),
        )
        digest = _recovery.acknowledgement("quarantine", canonical_stream_id, undelivered)
        if apply_changes:
            _require_undelivered_acknowledgement(undelivered, acknowledged, digest)
            for record in records:
                _authority_config.mark_terminal_authority_decision(
                    paths, event_id=record.event_id, outcome="quarantined-divergent-stream",
                    quarantine_reason=reason,
                )
    finally:
        producer.close()
    payload = {
        "local_only": True,
        "stream_id": canonical_stream_id,
        "reason": reason.strip(),
        "records": [
            {"event_id": record.event_id, "origin_seq": record.origin_seq,
             "event_type": record.event_type}
            for record in records
        ],
        "undelivered": undelivered,
        "acknowledgement": digest,
        "applied": apply_changes,
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        action = "Quarantined" if apply_changes else "Would quarantine"
        click.echo(f"{action} {len(records)} local authority command(s) in stream {canonical_stream_id}.")
        for line in _recovery.render_undelivered(undelivered):
            click.echo(line)
        if apply_changes:
            click.echo("Next: 'sprintctl authority rollover --reason <why>'.")
        else:
            _echo_apply_command(
                ["sprintctl", "authority", "quarantine", "--stream-id", canonical_stream_id,
                 "--reason", reason, "--apply"], undelivered, digest,
            )


@authority_commands.command("rollover")
@click.option("--reason", required=True, help="Auditable reason the terminal stream is being retired.")
@click.option("--apply", "apply_changes", is_flag=True, default=False,
              help="Archive the terminal local outbox; without it, only audit rollover fitness.")
@_acknowledge_undelivered_option
@click.option("--json", "as_json", is_flag=True, default=False)
def authority_rollover(
    reason: str, apply_changes: bool, acknowledged: str | None, as_json: bool,
) -> None:
    """Start a fresh producer stream after every command in the old one is terminal.

    A full copy of the old SQLite outbox is retained under ``.sprintctl``.  This
    is the only local recovery for a quarantined stream whose next sequence
    cannot be admitted by the served cursor; it never replays or mutates the
    old stream.

    Lists every record without proof of delivery that the archive takes with
    it.  If one is valid, ``--apply`` needs the digest the dry run printed.  The
    list is checked again under the producer write lock, and a producer waiting
    for that lock appends to the new stream.  Pending native requests are not
    part of the stream and stay queued.
    """
    if not reason.strip():
        raise click.ClickException("reason must be non-empty")
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())

    damaged: dict[str, int] = {}

    def inspect(conn) -> tuple[str, list[_outbox.OutboxRecord], list[dict[str, object]], str]:
        nonlocal damaged
        records = _outbox.list_records(conn)
        stream_id = _outbox.get_origin_stream_id(conn)
        if stream_id is None or not records:
            raise click.ClickException("\n".join([
                "authority outbox has no stream to roll over",
                *(copy.describe() for copy in _authority_config.interrupted_rollover_copies(paths)),
            ]))
        if {record.origin_stream_id for record in records} != {stream_id}:
            raise click.ClickException("authority outbox contains multiple command streams; manual recovery required")
        commands = [r for r in records if r.record_class == _outbox.AUTHORITY_COMMAND]
        damaged = _outbox.damaged_rows(conn)
        receipts = _recovery.read_receipts(paths, records, damaged)
        if len(receipts) != len(commands):
            raise click.ClickException("authority stream has pending commands; reconcile or quarantine them first")
        rows = _recovery.undelivered_rows(
            records, receipts, stream_id,
            ledger=_authority_config.delivered_observations(paths, stream_id),
        )
        return stream_id, commands, rows, _recovery.acknowledgement("rollover", stream_id, rows)

    try:
        with closing(_outbox.open_outbox(paths.outbox_path)) as producer:
            origin_stream_id, records, undelivered, digest = inspect(producer)
    except (OSError, sqlite3.Error) as exc:
        raise click.ClickException(
            f"could not read the outbox ({exc}); nothing was changed. "
            "It is safe to run rollover again."
        ) from exc
    archive = paths.state_dir / f"authority-command-outbox.{origin_stream_id}.quarantined.db"
    if apply_changes:
        def verify(conn) -> None:
            nonlocal records, undelivered, digest
            _stream_id, records, undelivered, digest = inspect(conn)
            _require_undelivered_acknowledgement(undelivered, acknowledged, digest)

        try:
            archive = _authority_config.archive_terminal_authority_outbox(
                paths, origin_stream_id=origin_stream_id, reason=reason, verify=verify,
            )
        except _authority_config.AuthorityCommandConfigError as exc:
            raise click.ClickException(str(exc)) from exc
    payload = {
        "local_only": True,
        "origin_stream_id": origin_stream_id,
        "reason": reason.strip(),
        "terminal_command_count": len(records),
        "archive_path": str(archive),
        "fresh_outbox_path": str(paths.outbox_path),
        "undelivered": undelivered,
        "damaged_sequences": sorted(damaged.values()),
        "acknowledgement": digest,
        "applied": apply_changes,
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        action = "Rolled over" if apply_changes else "Would roll over"
        click.echo(f"{action} terminal authority stream {origin_stream_id}.")
        for event_id, sequence in damaged.items():
            click.echo(f"  sequence {sequence} ({event_id}) is damaged; the archive keeps it as it is.")
        for line in _recovery.render_undelivered(undelivered):
            click.echo(line)
        if apply_changes:
            click.echo(f"The old outbox is kept at {archive}.")
        else:
            _echo_apply_command(
                ["sprintctl", "authority", "rollover", "--reason", reason, "--apply"],
                undelivered, digest,
            )


@authority_commands.command("mode")
@click.option(
    "--set",
    "mode",
    type=click.Choice(["off", "shadow", "enforce"]),
    required=True,
)
@click.option("--json", "as_json", is_flag=True, default=False)
def authority_mode(mode: str, as_json: bool) -> None:
    """Set the explicit per-repository authority rollout mode."""
    try:
        status = _authority_config.set_authority_command_mode(mode, cwd=Path.cwd())
    except _authority_config.AuthorityCommandConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(status.to_dict(), indent=2))
    else:
        click.echo(f"Authority command mode set to {status.mode.value}.")


@authority_commands.command("submit")
@click.option("--type", "record_type", type=click.Choice(_AUTHORITY_COMMAND_TYPES), required=True)
@click.option("--aggregate-id", type=int, required=True, help="Item or sprint integer ID")
@click.option("--payload", default="{}", help="Command payload JSON object")
@click.option("--basis-revision", default=None, help="Expected authority revision (auto-detected by default)")
@click.option("--event-id", default=None, help="Caller-supplied stable request UUID")
@click.option("--actor", required=True)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def authority_submit(
    obj,
    record_type,
    aggregate_id,
    payload,
    basis_revision,
    event_id,
    actor,
    as_json,
) -> None:
    """Append one local shadow authority command.

    The former ``enforce`` implementation arbitrated through Sprintctl's
    retired normal direct-PostgreSQL backend.  It is deliberately unavailable
    here: ordinary served lifecycle commands mint and submit their own
    catalog-authorized records, while ``authority sync`` is the retry
    surface for records already retained locally.
    """
    rollout = _authority_rollout_status()
    if rollout.mode is _authority_config.AuthorityCommandMode.OFF:
        raise click.ClickException(
            "authority command mode is off; use 'sprintctl authority mode --set shadow|enforce'"
        )
    if rollout.mode is _authority_config.AuthorityCommandMode.ENFORCE:
        raise click.ClickException(
            "authority submit enforce is retired with the direct PostgreSQL client; "
            "use the corresponding served work command, then use 'authority sync' "
            "only to retry an already-recorded served request"
        )
    store, m = _get_store(obj)
    try:
        command_payload = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise click.ClickException(f"invalid --payload JSON: {exc}") from exc
    if not isinstance(command_payload, dict):
        raise click.ClickException("--payload must be a JSON object")

    producer = _outbox.open_outbox(rollout.paths.outbox_path)
    try:
        durable = _outbox.get_record(producer, event_id) if event_id else None
    finally:
        producer.close()

    if durable is not None:
        try:
            request = _contracts.record_from_dict(durable.payload)
        except (TypeError, ValueError) as exc:
            raise click.ClickException(
                f"durable authority request {durable.event_id!r} is invalid: {exc}"
            ) from exc
        if not isinstance(request, _contracts.AuthorityCommand):
            raise click.ClickException(
                f"event_id {durable.event_id!r} already identifies a non-authority producer record"
            )
        if request.record_type != record_type:
            raise click.ClickException(
                f"event_id {durable.event_id!r} already identifies {request.record_type!r}"
            )
        if request.actor != actor:
            raise click.ClickException(
                f"event_id {durable.event_id!r} already identifies a command from a different actor"
            )
        if request.refs.get("aggregate_id") != aggregate_id:
            raise click.ClickException(
                f"event_id {durable.event_id!r} already identifies a different aggregate"
            )
        if basis_revision is not None and request.basis_revision != basis_revision:
            raise click.ClickException(
                f"event_id {durable.event_id!r} already identifies a different basis revision"
            )
        if any(request.payload.get(key) != value for key, value in command_payload.items()):
            raise click.ClickException(
                f"event_id {durable.event_id!r} already identifies a command with a different payload"
            )
    else:
        aggregate_type, aggregate, aggregate_uuid = _authority_command_target(
            store, m, record_type, aggregate_id
        )
        basis_revision = basis_revision or _authority_basis_revision(
            store, m, record_type, aggregate_id, aggregate
        )
        refs: dict[str, object] = {
            "repo_id": _authority_repo_uuid(rollout.paths.repo_root),
            "aggregate_type": aggregate_type,
            "aggregate_id": aggregate_id,
        }
        if aggregate_uuid is not None:
            refs["aggregate_uuid"] = aggregate_uuid
        try:
            durable = _mint_authority_command_record(
                record_type=record_type,
                actor=actor,
                refs=refs,
                payload=command_payload,
                basis_revision=basis_revision,
                outbox_path=rollout.paths.outbox_path,
                event_id=event_id,
            )
        except (TypeError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        request = _contracts.record_from_dict(durable.payload)


    result: dict[str, object] = {
        "request_event_id": durable.event_id,
        "origin_stream_id": durable.origin_stream_id,
        "origin_seq": durable.origin_seq,
        "mode": rollout.mode.value,
        "status": "pending-shadow",
    }
    if as_json:
        click.echo(json.dumps(result, indent=2))
    else:
        click.echo(
            f"Authority request {result['request_event_id']}: {result['status']} "
            f"(origin sequence {result['origin_seq']})"
        )
        if result.get("reason_code"):
            click.echo(f"Reason: {result['reason_code']}: {result.get('reason_detail')}", err=True)


def _served_authority_sync(config, batch_size: int, as_json: bool) -> None:
    """Served-mode ``authority sync``: flushes durable outbox records through
    one ``work.batch.apply`` call per ``--batch-size`` chunk.

    ``WorkApplication.apply_records`` (application.py:612-644) is the entire
    served sync mechanism: it already self-routes a mixed batch of
    OBSERVATION and AUTHORITY_COMMAND records by ``record_class`` -- runs of
    observations are ingested together and each authority command is
    arbitrated individually -- so unlike the local/remote path
    (``_sync.synchronize_outbox``,
    which also rebuilds a local SQLite projection cache), there is nothing
    else to route here: served mode keeps no local projection at all, every
    served read already goes live to the server.

    Authority commands whose type the server's ``SUPPORTED_BATCH_TYPES``
    (application_common.py) excludes -- ``decision.record`` until its served
    operation exists, or a retired type left in an old outbox -- are
    deliberately excluded from every outgoing chunk, and reported rather than
    silently dropped: sending one would abort its *entire chunk* with a
    confusing ``record-type-not-allowed`` rejection rather than just that
    one record. Each is skipped without stopping anything after it and
    reported under ``unsupported_command_event_ids``.

    A batch never spans a record that cannot be sent (a retired, unknown or
    unsupported type, or a quarantined command). If the served cursor still
    needs that record, everything before it is delivered, the pass stops there,
    names it and exits 1.

    Nothing else stalls a pass. This path once stopped at the first command
    whose payload named a ``...credential_ref`` with no matching local proof
    sidecar, mirroring ``synchronize_outbox``'s stop-at-first-gap rule. No
    authority command payload contract admits proof material any more
    (``_canonical_authority_payload`` in contracts.py), so that gap is now
    unreachable and ``pending_command_event_ids`` is always empty here.

    Note on actor identity: the server refuses a whole batch if it holds an
    observation whose ``actor`` is not the authenticated served identity
    (``_validate_record`` in work_application.py).  Such an observation, e.g.
    from ``event observation add --actor``, can never be sent by this profile.
    When that happens this path sends the records around it.  If the served
    cursor has not passed it, e.g. under an earlier identity, it is reported under
    ``foreign_actor_event_ids`` and exits 1; ``authority reconcile`` names it if
    it blocks the stream.
    """
    resolved_context = _resolved_context(config)
    rollout_paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    producer = _outbox.open_outbox(rollout_paths.outbox_path)
    try:
        # Only when a new Vuoro-Release trailer is actually being enqueued:
        # first ask the catalog whether this server accepts the record type
        # (an older server would reject it, and an outbox record can be
        # neither sent nor skipped), then resolve the authenticated identity
        # observations must carry.  Both are called directly, not through
        # ``_run_served`` (which exits): any failure only skips the harvest.
        harvest = _release_trailers.harvest_release_trailers(
            producer,
            rollout_paths.repo_root,
            server_accepts=lambda: _release_trailers.EVENT_TYPE
            in (_served.batch_record_types(config.served_profile) or ()),
            actor=lambda: _served.identity_current(
                config.served_profile, repo_id=config.repo_id
            )["actor"],
        )
        records = _outbox.list_records(producer)
        damaged_rows = _outbox.damaged_rows(producer)
    finally:
        producer.close()

    included: list[_outbox.OutboxRecord] = []
    unsupported_event_ids: list[str] = []
    # A batch must not reach across a record that is never sent.  If the served
    # cursor still needs that record, the gap would roll back the observations
    # before it too, and no later pass could make progress.
    segments: list[list[_outbox.OutboxRecord]] = [[]]
    receipts = _recovery.read_receipts(rollout_paths, records, damaged_rows)
    damaged: list[_outbox.OutboxRecord] = []

    for record in records:
        state = _recovery.record_state(record, receipts)
        if state == "sendable":
            included.append(record)
            segments[-1].append(record)
            continue
        if state == "damaged":
            damaged.append(record)
        if record.event_type not in _application.SUPPORTED_BATCH_TYPES:
            unsupported_event_ids.append(record.event_id)
        if state != "settled" and segments[-1]:
            segments.append([])

    commands_by_event_id = {
        record.event_id: record
        for record in included
        if record.record_class == _outbox.AUTHORITY_COMMAND
    }

    uploaded_observation_count = 0
    decisions: list[dict[str, object]] = []
    blocked_message = None
    actor: str | None = None
    foreign: list[_outbox.OutboxRecord] = []
    cursor_notes: list[str] = []
    chunks = [
        segment[start : start + batch_size]
        for segment in segments for start in range(0, len(segment), batch_size)
    ]
    while chunks:
        chunk = chunks.pop(0)
        try:
            result = _served.batch_apply(
                config.served_profile,
                repo_id=config.repo_id,
                records=[_served_record_argument(r) for r in chunk],
                idempotency_key=_application.batch_idempotency_key(chunk),
            )
        except Exception as exc:  # noqa: BLE001 - surface any served-mode failure uniformly
            if actor is None and "actor" in str(exc):
                # One foreign observation refuses its whole batch.  Send what
                # is before and after it separately.
                actor = _run_served(
                    "authority sync", _served.identity_current, config.served_profile,
                    repo_id=config.repo_id, resolved_context=resolved_context,
                )["actor"]
                remaining, chunks = [chunk, *chunks], []
                for candidate in remaining:
                    part: list[_outbox.OutboxRecord] = []
                    for record in candidate:
                        if _recovery.record_state(record, receipts, actor) != "foreign-actor":
                            part.append(record)
                            continue
                        foreign.append(record)
                        chunks.append(part)
                        part = []
                    chunks.append(part)
                chunks = [part for part in chunks if part]
                if foreign:
                    continue
            passed = _recovery.cursor_past(str(exc), chunk)
            if passed is not None:
                # The served cursor covers a record its ledger does not hold.
                # Nothing below the cursor can be admitted, so send the rest.
                stream_id, expected = passed
                chunks = [
                    kept for candidate in (chunk, *chunks)
                    if (kept := [r for r in candidate if r.origin_stream_id != stream_id
                                 or r.origin_seq >= expected])
                ]
                cursor_notes.append(
                    f"Records below sequence {expected} were not sent again: the served cursor is "
                    f"past them, but its ledger lacks at least one. Run '{_recovery.RECONCILE}'."
                )
                continue
            refused = next(
                (r for r in chunk if _recovery.expected_sequence(str(exc), r) is not None), chunk[0]
            )
            blocked_message = _served_stream_blocker(rollout_paths, refused, exc, actor)
            if blocked_message is None:
                click.echo(
                    f"Error: served authority sync failed: {_served_failure_detail(exc)}\n"
                    f"{_render_resolved_context(resolved_context)}", err=True,
                )
                sys.exit(1)
            break
        for item in result.get("results", []):
            if item.get("kind") != "decision":
                uploaded_observation_count += 1
                continue
            record = commands_by_event_id.get(item.get("event_id"))
            if record is None:
                raise click.ClickException(
                    "served authority sync returned a decision for a record that was not sent"
                )
            decisions.append(item)
            _authority_config.mark_terminal_authority_decision(
                rollout_paths, event_id=record.event_id, outcome=item.get("outcome"),
            )

    try:
        native_pending = _evidence_intake.status(rollout_paths.outbox_path)["pending_evidence_request_ids"]
        native_status_error = None
    except (ValueError, OSError, sqlite3.Error):
        # Preserve the already committed batch receipts. Unknown native status
        # must not masquerade as an empty pending stream.
        native_pending = None
        native_status_error = "native-evidence-status-unavailable"
    try:
        reserve_state = _reserve_intake.status(rollout_paths.outbox_path)
        reserve_pending = reserve_state["pending_reserve_request_ids"]
        reserve_warnings = reserve_state.get("reserve_warnings", [])
        reserve_status_error = None
    except (ValueError, OSError, sqlite3.Error):
        reserve_pending = None
        reserve_warnings = []
        reserve_status_error = "native-reserve-status-unavailable"
    try:
        proposal_pending = _proposal_intake.status(rollout_paths.outbox_path)["pending_proposal_request_ids"]
        proposal_status_error = None
    except (ValueError, OSError, sqlite3.Error):
        proposal_pending = None
        proposal_status_error = "native-proposal-status-unavailable"
    payload = {
        "uploaded_observation_count": uploaded_observation_count,
        "decisions": decisions,
        # Kept for shape parity with ``_sync.synchronize_outbox``'s report.
        # No served record can stall a pass any more: the only gap this path
        # ever had was a missing proof sidecar, and no authority command
        # payload contract admits proof material.
        "pending_command_event_ids": [],
        "unsupported_command_event_ids": unsupported_event_ids,
        "release_trailers": harvest.to_dict(),
        "pending_evidence_request_ids": native_pending,
        "pending_reserve_request_ids": reserve_pending,
        "pending_proposal_request_ids": proposal_pending,
    }
    if foreign or damaged:
        # Those the cursor already covers block nothing, e.g. observations
        # delivered before this profile changed identity.  A damaged command
        # there still needs reconcile to settle it.
        cursors = _run_served(
            "authority sync", _served.read_records, config.served_profile, after_offset=0,
            limit=1, repo_id=config.repo_id, resolved_context=resolved_context,
        )["stream_high_water"]
        foreign = [r for r in foreign if r.origin_seq > cursors.get(r.origin_stream_id, 0)]
        damaged = [r for r in damaged if r.record_class == _outbox.AUTHORITY_COMMAND
                   or r.origin_seq > cursors.get(r.origin_stream_id, 0)]
    if damaged:
        payload["damaged_event_ids"] = [record.event_id for record in damaged]
        cursor_notes.append(
            f"{len(damaged)} damaged local record(s) cannot be sent. First: sequence "
            f"{damaged[0].origin_seq}, {damaged[0].event_type} {damaged[0].event_id}. "
            f"Run '{_recovery.RECONCILE}'."
        )
    if foreign:
        payload["foreign_actor_event_ids"] = [record.event_id for record in foreign]
        cursor_notes.append(
            f"{len(foreign)} observation(s) recorded as another actor than {actor!r} were not sent; "
            f"the server refuses them. First: sequence {foreign[0].origin_seq}, recorded as "
            f"{foreign[0].actor!r}. Run '{_recovery.RECONCILE}'."
        )
    if blocked_message is not None:
        payload["stream_blocked"] = True
    if native_status_error is not None:
        payload["native_evidence_status_error"] = native_status_error
    if reserve_warnings:
        payload["reserve_warnings"] = reserve_warnings
    if reserve_status_error is not None:
        payload["native_reserve_status_error"] = reserve_status_error
    if proposal_status_error is not None:
        payload["native_proposal_status_error"] = proposal_status_error
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo(
            f"Authority sync: {uploaded_observation_count} observations uploaded, "
            f"{len(decisions)} decisions, {len(payload['pending_command_event_ids'])} pending, "
            f"{len(unsupported_event_ids)} unsupported."
        )
        _echo_release_harvest(harvest)
        if native_status_error is not None:
            click.echo("Native evidence pending status is unavailable; do not infer absorption.", err=True)
        if payload["pending_evidence_request_ids"]:
            click.echo(f"{len(payload['pending_evidence_request_ids'])} native evidence requests pending; use authority evidence-sync.", err=True)
        if reserve_status_error is not None:
            click.echo("Native reserve pending status is unavailable; do not infer absorption.", err=True)
        if reserve_pending:
            click.echo(f"{len(reserve_pending)} native reserve requests pending; use authority reserve-sync.", err=True)
        _echo_reserve_warnings(reserve_warnings)
        if proposal_status_error is not None:
            click.echo("Native proposal pending status is unavailable; do not infer absorption.", err=True)
        if proposal_pending:
            click.echo(f"{len(proposal_pending)} native proposal requests pending; use authority proposal-sync.", err=True)
        if unsupported_event_ids:
            click.echo(
                "these records are not supported over the served batch "
                f"operation; unsupported event ids: {', '.join(unsupported_event_ids)}",
                err=True,
            )
        click.echo(_render_resolved_context(resolved_context))
    for note in cursor_notes:
        click.echo(f"Note: {note}", err=True)
    if blocked_message is not None:
        click.echo(f"Error: authority sync stopped before the end of the outbox.\n{blocked_message}", err=True)
    if blocked_message is not None or foreign or damaged:
        sys.exit(1)


def _echo_reserve_warnings(warnings: list[dict]) -> None:
    for entry in warnings:
        click.echo(f"Warning: reserve request {entry['request_id']}: {entry['warning']}", err=True)


@authority_commands.command("reserve-queue")
@click.option("--request", "request_path", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
@click.option("--run-binding", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
def reserve_queue(request_path, run_binding):
    """Capture reserve intent offline against a previously observed full basis."""
    _root, repo_id, _marker = _backend.resolve_repo_identity(Path.cwd())
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    try:
        result = _reserve_intake.capture(paths.outbox_path, request_path.read_bytes(),
            run_binding.read_bytes(), repo_id=repo_id)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result, indent=2))


@authority_commands.command("reserve-status")
def reserve_status():
    """Read pending reserve intent without connecting or initializing tables."""
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    try:
        result = _reserve_intake.status(paths.outbox_path)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException("native reserve status unavailable") from exc
    click.echo(json.dumps(result, indent=2))
    _echo_reserve_warnings(result.get("reserve_warnings", []))


@authority_commands.command("reserve-sync")
@click.pass_obj
def reserve_sync(obj):
    """Retry exact reserve intent through the native owner; stop at a gap."""
    config = _served_config_or_none(obj)
    if config is None:
        raise click.ClickException("native reserve synchronization requires served mode")
    from vuoro_client.errors import InvocationRejectedError
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    try:
        result = _reserve_intake.synchronize(paths.outbox_path, repo_id=config.repo_id,
            invoke=_served.native_reserve_invoker(config.served_profile, repo_id=config.repo_id),
            rejection_type=InvocationRejectedError)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result, indent=2))
    _echo_reserve_warnings(result.get("reserve_warnings", []))
    if result["pending_reserve_request_ids"]:
        raise click.ClickException("native reserve remains pending; inspect exact retry or owner reconciliation")


@authority_commands.command("proposal-queue")
@click.option("--request", "request_path", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
@click.option("--run-binding", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
def proposal_queue(request_path, run_binding):
    """Capture proposal intent offline against a registered run binding."""
    _root, repo_id, _marker = _backend.resolve_repo_identity(Path.cwd())
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    try:
        result = _proposal_intake.capture(paths.outbox_path, request_path.read_bytes(),
            run_binding.read_bytes(), repo_id=repo_id)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result, indent=2))


@authority_commands.command("proposal-status")
def proposal_status():
    """Read pending proposal intent without connecting or initializing tables."""
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    try:
        result = _proposal_intake.status(paths.outbox_path)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException("native proposal status unavailable") from exc
    click.echo(json.dumps(result, indent=2))


@authority_commands.command("proposal-sync")
@click.pass_obj
def proposal_sync(obj):
    """Retry exact proposal intent through the native owner; stop at a gap."""
    config = _served_config_or_none(obj)
    if config is None:
        raise click.ClickException("native proposal synchronization requires served mode")
    from vuoro_client.errors import InvocationRejectedError
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    try:
        result = _proposal_intake.synchronize(paths.outbox_path, repo_id=config.repo_id,
            invoke=_served.native_proposal_invoker(config.served_profile, repo_id=config.repo_id),
            rejection_type=InvocationRejectedError)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result, indent=2))
    if result["pending_proposal_request_ids"]:
        raise click.ClickException("native proposal remains pending; inspect exact retry or owner reconciliation")


@authority_commands.command("evidence-queue")
@click.option("--request", "request_path", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
@click.option("--run-binding", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
@click.option("--supersedes", default=None)
@click.pass_obj
def evidence_queue(obj, request_path, run_binding, supersedes):
    """Capture evidence intent offline, using a previously registered run binding."""
    _root, repo_id, _marker = _backend.resolve_repo_identity(Path.cwd())
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    try:
        result = _evidence_intake.capture(
            paths.outbox_path, request_path.read_bytes(), run_binding.read_bytes(),
            repo_id=repo_id, supersedes=supersedes,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result, indent=2))


@authority_commands.command("evidence-status")
def evidence_status():
    """List durable pending native evidence intent without connecting."""
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    try:
        result = _evidence_intake.status(paths.outbox_path)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException("native evidence status unavailable") from exc
    click.echo(json.dumps(result, indent=2))


@authority_commands.command("evidence-sync")
@click.pass_obj
def evidence_sync(obj):
    """Retry typed evidence intent through the existing native owner operations."""
    config = _served_config_or_none(obj)
    if config is None:
        raise click.ClickException("native evidence synchronization requires served mode")
    from vuoro_client.errors import InvocationRejectedError
    paths = _authority_config.authority_command_paths(cwd=Path.cwd())
    try:
        result = _evidence_intake.synchronize(
            paths.outbox_path, repo_id=config.repo_id,
            invoke=_served.native_evidence_invoker(config.served_profile, repo_id=config.repo_id),
            rejection_type=InvocationRejectedError,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result, indent=2))
    if result["pending_evidence_request_ids"]:
        raise click.ClickException("native evidence remains pending; inspect attempt state before correcting or retrying")


@authority_commands.command("sync")
@click.option("--batch-size", default=100, type=int, show_default=True)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def authority_sync(obj, batch_size: int, as_json: bool) -> None:
    """Retry durable commands whose local proof sidecar is available."""
    config = _served_config_or_none(obj)
    if config is not None:
        _served_authority_sync(config, batch_size, as_json)
        return
    rollout = _authority_rollout_status()
    if rollout.mode is not _authority_config.AuthorityCommandMode.ENFORCE:
        raise click.ClickException("authority sync requires enforce mode")
    raise click.ClickException(
        "local authority sync through the retired direct PostgreSQL client is unavailable; "
        "configure served mode and retry through the Vuoro authority"
    )



@click.command("sync")
@click.option("--batch-size", default=100, type=int, show_default=True)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def sync_cmd(obj, batch_size: int, as_json: bool) -> None:
    """Retired with the direct PostgreSQL client; use `authority sync`."""
    _get_store(obj)
    raise click.ClickException(
        "sync used the retired direct PostgreSQL client and has no local route; "
        "in served mode run `sprintctl authority sync`"
    )


def _echo_release_harvest(harvest) -> None:
    """One line on harvested Vuoro-Release trailers; malformed ones and a
    noteworthy skip (harvest failure, server without support) to stderr."""
    if harvest.noteworthy_skip:
        click.echo(f"Release trailers: skipped ({harvest.detail}).", err=True)
        return
    if harvest.status != "harvested":
        return
    click.echo(
        f"Release trailers: {harvest.enqueued} enqueued, "
        f"{harvest.malformed} malformed (skipped) on {harvest.ref}."
    )
    for item in harvest.malformed_trailers:
        click.echo(
            f"  malformed Vuoro-Release trailer on {item['commit_sha'][:12]}: "
            f"{item['value']!r}",
            err=True,
        )



# ---------------------------------------------------------------------------
# guarded projection-backed reads: per-repo operator toggle
# ---------------------------------------------------------------------------

@click.group("projection-reads")
def projection_reads_group() -> None:
    """Operate the opt-in, guarded projection-backed read path.

    When enabled, some CLI read surfaces (currently `item show`'s event
    history) are served from an existing cached projection
    instead of backend, with explicit freshness
    disclosure and automatic fallback to backend whenever the cache is
    missing, stale, on an old schema, or never synchronized. Disabling this
    (or leaving it disabled, the default) returns all reads to the current
    backend-only behavior -- this is the rollback path.
    """


@projection_reads_group.command("status")
@click.option("--json", "as_json", is_flag=True, default=False)
def projection_reads_status_cmd(as_json: bool) -> None:
    """Show whether projection reads are enabled and the cache's freshness."""
    try:
        reads_status = _projection_reads.projection_reads_status(cwd=Path.cwd())
    except _projection_reads.ProjectionReadsConfigError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    health = _projection_health()
    payload = reads_status.to_dict()
    payload["health"] = health["health"]
    payload["watermark_offset"] = health["watermark_offset"]
    payload["watermark_age_seconds"] = health["watermark_age_seconds"]
    payload["schema_version"] = health["schema_version"]
    payload["stale_after_seconds"] = health["stale_after_seconds"]
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    click.echo(f"Projection reads: {'enabled' if payload['enabled'] else 'disabled'} (source={payload['source']})")
    click.echo(f"Cache health: {payload['health']}")
    if payload["watermark_offset"] is not None:
        age = payload["watermark_age_seconds"]
        age_text = f"{age:.0f}s" if age is not None else "unknown"
        click.echo(f"Watermark: offset={payload['watermark_offset']} age={age_text}")


def _set_projection_reads_enabled(enabled: bool, *, as_json: bool) -> None:
    try:
        status = _projection_reads.set_projection_reads_enabled(enabled, cwd=Path.cwd())
    except _projection_reads.ProjectionReadsConfigError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    payload = status.to_dict()
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo(f"Projection reads {'enabled' if payload['enabled'] else 'disabled'}.")


@projection_reads_group.command("enable")
@click.option("--json", "as_json", is_flag=True, default=False)
def projection_reads_enable(as_json: bool) -> None:
    """Opt this repository into guarded projection-backed reads."""
    _set_projection_reads_enabled(True, as_json=as_json)


@projection_reads_group.command("disable")
@click.option("--json", "as_json", is_flag=True, default=False)
def projection_reads_disable(as_json: bool) -> None:
    """Rollback: return every read surface to backend-only reads."""
    _set_projection_reads_enabled(False, as_json=as_json)


@event.command("list")
@click.option("--sprint-id", type=str, required=True, help="Sprint ID or repo#id")
@click.option("--item-id", "work_item_id", type=str, default=None, help="Filter by work item ID or repo#id")
@click.option("--type", "event_type", default=None, help="Filter by event type")
@click.option("--knowledge", "knowledge_only", is_flag=True, default=False,
              help="Show only knowledge candidate events (decision, pattern-noted, lesson-learned, risk-accepted)")
@click.option("--limit", default=None, type=int, help="Maximum number of events to return (most recent)")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON")
@click.pass_obj
def event_list(obj, sprint_id, work_item_id, event_type, knowledge_only, limit, as_json) -> None:
    """List events for a sprint."""
    sprint_id = _apply_scoped_id(obj, sprint_id, field="sprint")
    if work_item_id is not None:
        work_item_id = _apply_scoped_id(obj, work_item_id, field="item")
    if knowledge_only and event_type is not None:
        click.echo("Error: --knowledge and --type are mutually exclusive.", err=True)
        sys.exit(1)
    config = _served_config_or_none(obj)
    if config is not None:
        # ``event list --limit`` means the most recent N events, whereas the
        # catalog's pagination limit selects from the beginning of its ordered
        # result. Fetch the complete sprint stream and apply the CLI's filters
        # below to preserve the established flag semantics.
        result = _run_served(
            "event list",
            _served.read_events,
            config.served_profile,
            repo_id=config.repo_id,
            sprint_id=sprint_id,
            work_item_id=work_item_id,
            after_offset=0,
            limit=None,
            resolved_context=_resolved_context(config),
        )
        events = result["events"]
        if knowledge_only:
            events = [e for e in events if e.get("event_type") in _db.KNOWLEDGE_EVENT_TYPES]
            # The store-backed knowledge query deserializes payloads. The
            # read operation intentionally returns ordinary event rows, so
            # normalize this one flag's established JSON output here.
            events = [{**e, "payload": _event_payload(e)} for e in events]
    else:
        store, m = _get_store(obj)
        if m.get_sprint(store, sprint_id) is None:
            click.echo(f"Sprint #{sprint_id} not found.", err=True)
            sys.exit(1)
        if knowledge_only:
            events = m.list_knowledge_candidates(store, sprint_id)
        else:
            events = m.list_events(store, sprint_id)

    if work_item_id is not None:
        events = [e for e in events if e.get("work_item_id") == work_item_id]
    if not knowledge_only and event_type is not None:
        events = [e for e in events if e.get("event_type") == event_type]
    if limit is not None:
        events = events[-limit:]
    if as_json:
        click.echo(json.dumps(events, indent=2))
        return
    if not events:
        click.echo("No events found.")
        if config is not None:
            click.echo(_render_resolved_context(_resolved_context(config)))
        return
    for e in events:
        item_label = f"  item #{e['work_item_id']}" if e.get("work_item_id") else ""
        click.echo(
            f"#{e['id']}  [{e['event_type']}]  {e['actor']}  "
            f"{e['created_at']}{item_label}"
        )
    if config is not None:
        click.echo(_render_resolved_context(_resolved_context(config)))


# ---------------------------------------------------------------------------



_RUNTIME = {}
__runtime_source: dict[str, object] | None = None


def _sync_runtime() -> None:
    source = __runtime_source if __runtime_source is not None else _RUNTIME
    globals().update({key: value for key, value in source.items() if not key.startswith("__")})


def _wrap_runtime_callbacks(command: click.Command) -> None:
    if isinstance(command, click.Group):
        for child in command.commands.values():
            _wrap_runtime_callbacks(child)
        return
    callback = command.callback
    assert callback is not None

    @wraps(callback)
    def runtime_callback(*args, __callback=callback, **kwargs):
        _sync_runtime()
        return __callback(*args, **kwargs)

    command.callback = runtime_callback


def register(root: click.Group, *, runtime: dict[str, object]) -> None:
    """Attach event and rollout command groups with live runtime seams."""
    global __runtime_source
    __runtime_source = runtime
    _RUNTIME.clear()
    _RUNTIME.update({name: value for name, value in runtime.items() if not name.startswith("__")})
    _sync_runtime()
    for command in (event, authority_commands, projection_reads_group, sync_cmd):
        root.add_command(command)
        _wrap_runtime_callbacks(command)
