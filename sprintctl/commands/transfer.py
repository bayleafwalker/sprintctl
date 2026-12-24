"""CLI boundaries for sprint export and import."""

from __future__ import annotations

import json
import sqlite3
import sys
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

import click

from .. import __version__
from .. import accepted_result as _accepted_result
from .. import backend as _backend
from .. import contracts as _contracts
from .. import db as _db
from ..result_packet import PacketError


GetConn = Callable[[dict[str, Any]], Any]
_get_conn: GetConn | None = None


def register(root: click.Group, *, get_conn: GetConn) -> None:
    """Attach the export and import commands with their connection seam."""
    global _get_conn
    _get_conn = get_conn
    root.add_command(export_cmd)
    root.add_command(import_cmd)


def _registered_conn(obj: dict[str, Any]) -> Any:
    if _get_conn is None:
        raise AssertionError("transfer commands must be registered before invocation")
    return _get_conn(obj)


@click.command("export")
@click.option("--sprint-id", type=int, required=True, help="Sprint ID to export")
@click.option("--output", "output_path", default=None, help="Output file path (default: sprint-N.json)")
@click.pass_obj
def export_cmd(obj: dict[str, Any], sprint_id: int, output_path: str | None) -> None:
    """Export a sprint (sprint, tracks, items, events) to a JSON file."""
    conn = _registered_conn(obj)
    sprint = _db.get_sprint(conn, sprint_id)
    if sprint is None:
        click.echo(f"Sprint #{sprint_id} not found.", err=True)
        sys.exit(1)
    tracks = _db.list_tracks(conn, sprint_id)
    items = _db.list_work_items(conn, sprint_id=sprint_id)
    events = _db.list_events(conn, sprint_id)
    item_ids = [item["id"] for item in items]
    reservations = [
        reservation
        for item_id in item_ids
        for reservation in _db.list_reservations(conn, item_id, active_only=False)
    ]
    claim_history = []
    if item_ids:
        placeholders = ", ".join("?" for _ in item_ids)
        claim_history = [dict(row) for row in conn.execute(
            f"SELECT * FROM claim_history WHERE work_item_id IN ({placeholders})", item_ids
        )]
    refs_by_item: dict[int, list[dict]] = {}
    for item in items:
        item_refs = _db.list_refs(conn, item["id"])
        if item_refs:
            refs_by_item[item["id"]] = item_refs
    repo_id = _backend.load_backend_config(explicit_repo_id=obj.get("explicit_repo_id")).repo_id or "local"
    result_packets, omissions = {}, {}
    for item in items:
        # A copied item gets a new identity and no Release or Decision, so the
        # result it was closed with travels as one inspectable packet.
        try:
            rows, carried, source = _accepted_result.read_store(_db, conn, item["id"])
            if any(kind in ("release", "decision") for kind, _ in rows):
                result_packets[item["id"]] = _accepted_result.create(repo_id, rows, carried, source)
        except PacketError as exc:
            omissions[item["id"]] = str(exc)
            click.echo(f"Item #{item['id']}: no result packet exported: {exc}", err=True)
    envelope = {
        "sprintctl_version": __version__,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sprint": dict(sprint),
        "tracks": [dict(track) for track in tracks],
        "items": [dict(item) for item in items],
        "events": [dict(event) for event in events],
        "refs": refs_by_item,
        "result_packets": result_packets,
        "result_packet_omissions": omissions,
        # Historical claims are archive evidence only; reservations retain
        # their advisory lifecycle state across a local backup/restore.
        "claim_history": claim_history,
        "reservations": reservations,
    }
    dest = output_path or f"sprint-{sprint_id}.json"
    with open(dest, "w") as file:
        json.dump(envelope, file, indent=2)
    click.echo(f"Exported sprint #{sprint_id} to {dest}")


class _Refused(ValueError):
    """An import refusal in our own words. It names a position or a known field, never a value from the file."""


@contextmanager
def _reading(where: str):
    """Turn any failure on one part of the file into a refusal that names the part."""
    try:
        yield
    except (_Refused, PacketError):
        raise
    except KeyError as exc:
        raise _Refused(f"{where} has no {exc} field") from exc
    except sqlite3.Error as exc:
        raise _Refused(f"the local database refused {where} ({type(exc).__name__})") from exc
    except (AttributeError, OverflowError, RecursionError, TypeError, ValueError) as exc:
        raise _Refused(f"{where} has an unsupported value") from exc


def _verified_packets(envelope: dict[str, Any]) -> tuple[dict, dict]:
    """Every result packet in the file verifies and is about the item it is filed under."""
    packets = envelope.get("result_packets", {})
    omissions = envelope.get("result_packet_omissions", {})
    if not isinstance(packets, dict) or not isinstance(omissions, dict):
        raise PacketError("result_packets and result_packet_omissions must be objects")
    if any(not isinstance(reason, str) for reason in omissions.values()):
        raise PacketError("a result packet omission needs a reason")
    sources = {str(item["id"]): item for item in envelope["items"]}
    if not set(packets) | set(omissions) <= set(sources):
        raise PacketError("a result packet or omission is filed under an item that is not in the file")
    for source_id, packet in packets.items():
        try:
            _accepted_result.retained({
                "packet_sha256": packet.get("packet_sha256") if isinstance(packet, dict) else None, "packet": packet})
        except PacketError as exc:
            raise PacketError(f"invalid result packet for item {source_id}: {exc}") from exc
        subject = packet["subject"]
        if (str(subject["item_id"]), subject["aggregate_uuid"]) != (
            source_id, sources[source_id].get("aggregate_uuid")
        ):
            raise PacketError(f"invalid result packet for item {source_id}: it does not describe that item")
    if "result_packets" in envelope:
        for source_id, item in sources.items():
            if item.get("terminal_decision_id") is not None and source_id not in packets and source_id not in omissions:
                raise PacketError(f"item {source_id} was closed by a Decision, but its result packet is missing")
    # An event can carry the packet of an earlier copy; it gets the same check.
    for event in envelope["events"]:
        if event["event_type"] == _accepted_result.IMPORTED_EVENT_TYPE:
            try:
                _accepted_result.retained(event["payload"])
            except PacketError as exc:
                raise PacketError(f"invalid result packet in event {event['id']}: {exc}") from exc
    return packets, omissions


def _checked_envelope(envelope: Any) -> dict[str, Any]:
    """Refuse a file whose shape or identifiers the import could not follow."""
    if not isinstance(envelope, dict) or not isinstance(envelope.get("sprint"), dict):
        raise _Refused("the file is not a sprint export")
    envelope = {**envelope}
    for section in ("tracks", "items", "events", "reservations", "claim_history"):
        rows = envelope.setdefault(section, [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise _Refused(f"{section} must be a list of records")
    if any(type(item.get("track_id")) is not int for item in envelope["items"]):
        raise _Refused("every item needs an integer track_id")
    for section in ("tracks", "items", "events"):
        ids = [row.get("id") for row in envelope[section]]
        if any(type(ident) is not int for ident in ids) or len(set(ids)) != len(ids):
            raise _Refused(f"every record in {section} needs its own integer id")
    tracks = {track["id"] for track in envelope["tracks"]}
    for position, item in enumerate(envelope["items"], 1):
        if item["track_id"] not in tracks:
            raise _Refused(f"items record {position} names a track that is not in the file")
    refs = envelope.setdefault("refs", {})
    if not isinstance(refs, dict):
        raise _Refused("refs must be an object")
    for entry, (item_id, rows) in enumerate(refs.items(), 1):
        if not (item_id.isascii() and item_id.isdigit()):
            raise _Refused(f"refs entry {entry} is not filed under an item id")
        if not isinstance(rows, list):
            raise _Refused(f"refs entry {entry} must be a list")
    return envelope


def _prepared_events(envelope: dict[str, Any]) -> tuple[list[dict], int]:
    """Check and prepare every event before any row is written.

    Local-authority events are retained under explicit imported event types, not replayed.
    """
    prepared_events: list[dict] = []
    imported_history_count = 0
    for position, event in enumerate(envelope["events"], 1):
        with _reading(f"events record {position}"):
            try:
                payload = json.loads(event.get("payload", "{}"))
            except (json.JSONDecodeError, TypeError):
                payload = {}
            event_type = event["event_type"]
            # Sprint import creates new items, so the source's item edits are
            # history of other items, not edits of these.
            archive_only = _contracts.requires_archive_import_handling(event_type, demote_item_edits=True)
            if archive_only:
                _contracts.canonicalize_event_for_archive_import(
                    event_type, payload, event["id"], demote_item_edits=True)
                imported_history_count += 1
            else:
                # Every refusal the generic writer would make happens here,
                # before anything is written, not halfway through the import.
                _contracts.require_generic_event_write_allowed(event_type)
                payload["source_id"] = event["id"]
                payload = _contracts.canonicalize_event_payload(event_type, payload)
            prepared_events.append({"event": event, "payload": payload, "archive_only": archive_only})
    return prepared_events, imported_history_count


@click.command("import")
@click.option("--file", "input_path", required=True, help="Path to exported sprint JSON file")
@click.pass_obj
def import_cmd(obj: dict[str, Any], input_path: str) -> None:
    """Import a sprint from an export JSON file (re-sequences all IDs)."""
    conn = _registered_conn(obj)
    try:
        with open(input_path) as file:
            envelope = json.load(file)
    except (OSError, ValueError, RecursionError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else "it is not UTF-8 JSON"
        click.echo(f"Failed to read the import file: {reason}", err=True)
        sys.exit(1)

    try:
        with _reading("the file"):
            envelope = _checked_envelope(envelope)
            result_packets, omissions = _verified_packets(envelope)
            prepared_events, imported_history_count = _prepared_events(envelope)
    except (_Refused, PacketError) as exc:
        click.echo(f"Import aborted — {exc}", err=True)
        sys.exit(1)
    src_sprint = envelope["sprint"]

    try:
        with _reading("the file"), _db.one_transaction(conn) as writer:
            new_sprint_id, item_count = _write_import(writer, envelope, prepared_events, result_packets)
    except (_Refused, PacketError) as exc:
        click.echo(f"Import aborted — nothing was written: {exc}", err=True)
        sys.exit(1)
    click.echo(
        f"Imported sprint '{src_sprint['name']}' as #{new_sprint_id} "
        f"({item_count} items, {len(envelope['events'])} events)"
    )
    if imported_history_count:
        click.echo(
            f"Retained {imported_history_count} reserved typed event(s) as "
            "non-authoritative imported history."
        )
    for source_id in omissions:
        click.echo(f"Source item {source_id} arrived without its result packet; the file gives the reason.", err=True)


def _write_import(
    conn: Any, envelope: dict[str, Any], prepared_events: list[dict], result_packets: dict[str, dict]
) -> tuple[int, int]:
    """Write a checked export inside the caller's transaction."""
    src_sprint = envelope["sprint"]

    with _reading("the sprint"):
        new_sprint_id = _db.create_sprint(
            conn,
            name=src_sprint["name"],
            goal=src_sprint.get("goal", ""),
            start_date=src_sprint.get("start_date"),
            end_date=src_sprint.get("end_date"),
            status=src_sprint.get("status", "planned"),
            kind=src_sprint.get("kind", "active_sprint"),
        )

    # Map old track IDs → new track IDs
    track_id_map: dict[int, int] = {}
    for position, track in enumerate(envelope["tracks"], 1):
        with _reading(f"tracks record {position}"):
            new_track_id = _db.get_or_create_track(
                conn,
                new_sprint_id,
                track["name"],
                track.get("description", ""),
            )
            track_id_map[track["id"]] = new_track_id

    # Map old item IDs → new item IDs
    item_id_map: dict[int, int] = {}
    for position, item in enumerate(envelope["items"], 1):
        with _reading(f"items record {position}"):
            new_track_id = track_id_map[item["track_id"]]  # guaranteed present after pre-flight
            imported_status = item.get("status", "pending")
            if imported_status == "done":
                # Only a decision writes terminal status, and the decision that
                # closed this item belongs to the source database.  The copy is
                # carried as legacy history rather than given an invented one.
                with _db.legacy_import_gate(conn):
                    new_item_id = conn.execute(
                        "INSERT INTO work_item (sprint_id, track_id, title, description, "
                        "assignee, status, legacy, aggregate_uuid, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, 'done', 1, ?, "
                        "COALESCE(?, strftime('%Y-%m-%dT%H:%M:%SZ','now')))",
                        (
                            new_sprint_id,
                            new_track_id,
                            item["title"],
                            item.get("description", ""),
                            item.get("assignee"),
                            str(uuid.uuid4()),
                            item.get("updated_at", item.get("created_at")),
                        ),
                    ).lastrowid
                item_id_map[item["id"]] = new_item_id
                continue
            new_item_id = _db.create_work_item(
                conn,
                new_sprint_id,
                new_track_id,
                item["title"],
                description=item.get("description", ""),
                assignee=item.get("assignee"),
            )
            # Restore status via raw update (bypasses transition guard for import)
            if imported_status != "pending":
                conn.execute(
                    "UPDATE work_item SET status = ?, updated_at = ? WHERE id = ?",
                    (imported_status, item.get("updated_at", item.get("created_at")), new_item_id),
                )
            item_id_map[item["id"]] = new_item_id

    # Re-insert generic events with source_id. Reserved typed events use an
    # explicit non-authoritative imported representation with an exact wrapper.
    for position, prepared in enumerate(prepared_events, 1):
        with _reading(f"events record {position}"):
            event = prepared["event"]
            old_item_id = event.get("work_item_id")
            new_item_id = item_id_map.get(old_item_id) if old_item_id is not None else None
            if prepared["archive_only"]:
                _db.create_archive_import_event(
                    conn,
                    new_sprint_id,
                    actor=event["actor"],
                    event_type=event["event_type"],
                    source_event_id=event["id"],
                    work_item_id=new_item_id,
                    payload=prepared["payload"],
                    demote_item_edits=True,
                )
            else:
                _db.create_event(
                    conn,
                    new_sprint_id,
                    actor=event["actor"],
                    event_type=event["event_type"],
                    source_type=event.get("source_type", "system"),
                    work_item_id=new_item_id,
                    payload=prepared["payload"],
                    imported=True,
                )

    for source_id, packet in result_packets.items():
        _db.create_archive_import_event(
            conn,
            new_sprint_id,
            actor="sprintctl-import",
            event_type=_contracts.ACCEPTED_RESULT_IMPORTED_EVENT_TYPE,
            source_event_id=None,
            work_item_id=item_id_map[int(source_id)],
            payload={"packet_sha256": packet["packet_sha256"], "packet": packet},
        )

    # Re-insert refs, remapping old item IDs to new item IDs
    for entry, (source_id, item_refs) in enumerate(envelope["refs"].items(), 1):
        new_item_id = item_id_map.get(int(source_id))
        if new_item_id is None:
            continue
        for position, ref in enumerate(item_refs, 1):
            where = f"refs record {position} of entry {entry}"
            with _reading(where):
                if ref["ref_type"] not in _db.REF_TYPES:
                    raise _Refused(f"{where} has an unsupported ref_type; use one of: {', '.join(_db.REF_TYPES)}")
                _db.add_ref(conn, new_item_id, ref["ref_type"], ref["url"], ref.get("label", ""))

    for position, reservation in enumerate(envelope["reservations"], 1):
        with _reading(f"reservations record {position}"):
            new_item_id = item_id_map.get(reservation.get("work_item_id"))
            if new_item_id is None:
                continue
            # Copied items get new identities and no releases, so a copied
            # reservation is carried as history without one, as before schema 24.
            with _db.legacy_import_gate(conn):
                conn.execute(
                    "INSERT INTO reservation(work_item_id, session_id, actor, role, state, created_at, last_activity_at, released_at, interruption_reason, correlation_ref) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (new_item_id, reservation["session_id"], reservation["actor"], reservation["role"],
                     reservation["state"], reservation["created_at"], reservation["last_activity_at"],
                     reservation.get("released_at"), reservation.get("interruption_reason"), reservation.get("correlation_ref")),
                )

    history_columns = [row["name"] for row in conn.execute("PRAGMA table_info(claim_history)")]
    for position, historical_claim in enumerate(envelope["claim_history"], 1):
        with _reading(f"claim_history record {position}"):
            values = dict(historical_claim)
            new_item_id = item_id_map.get(values.get("work_item_id"))
            if new_item_id is None:
                continue
            values["work_item_id"] = new_item_id
            columns = [column for column in history_columns if column != "id" and column in values]
            conn.execute(
                f"INSERT INTO claim_history ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                [values[column] for column in columns],
            )

    return new_sprint_id, len(item_id_map)
