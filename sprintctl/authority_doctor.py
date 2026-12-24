"""Read-only producer preflight, with an explicitly selected activity probe.

Observations are diagnostic evidence, never permission to submit a command.
No local database is opened through the initializing outbox API.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from dataclasses import asdict
import os
from pathlib import Path
import shlex
import sqlite3
import stat
from uuid import UUID

from . import authority_config, authority_recovery, contracts, outbox, pg, served

MAX_RECEIPTS = 10_000
MAX_RECEIPT_BYTES = 1_048_576
MAX_RECORD_BYTES = 1_048_576
MAX_TOTAL_RECORD_BYTES = 64 * 1_048_576
MAX_REMOTE_ROWS = 10_000
MAX_LISTED_RETIRED = 100
MAX_ARCHIVES = 100
# The served operations that carry this checkout's authority commands.
COMMAND_OPERATIONS = ("work.lifecycle.arbitrate", "work.batch.apply")
# Refusal codes that are repeated in a report.  Any other code is not shown:
# text a server or driver chose could carry a credential.
SERVER_CODES = frozenset({
    "authority-denied", "authority-required", "credential-invalid", "identity-invalid",
    "identity-required", "identity-revoked", "principal-epoch-stale", "repo-unauthorized",
})
_TEXT_COLUMNS = (
    "origin_stream_id", "event_id", "record_class", "event_type", "actor",
    "runtime_session_id", "occurred_at", "basis_revision", "correlation_id",
    "causation_id", "payload", "payload_sha256", "record_sha256", "created_at",
)


def _check(status: str, reason: str, **evidence) -> dict:
    return {"status": status, "reason": reason, **evidence}


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON field")
        value[key] = item
    return value


def _is_retired(record: outbox.OutboxRecord) -> bool:
    return contracts.RETIRED_RECORD_TYPE_CLASSES.get(record.event_type) == record.record_class


def _payload_intact(record: outbox.OutboxRecord) -> bool:
    return outbox._canonical_payload(record.payload)[2] == record.payload_sha256


def _content_digest(record: outbox.OutboxRecord) -> str:
    """Return a digest to compare a local record with its served copy.

    The owner's validator refuses retired types.  They stay in immutable
    outboxes and ledgers, so their content is compared directly.
    """
    if not _is_retired(record):
        return pg._prepare_ingest_record(
            record, allowed_classes=frozenset({"observation", "authority-command"})
        ).record_sha256
    if not _payload_intact(record):
        raise ValueError("retired record payload does not match its digest")
    content = json.dumps(asdict(record), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "retired:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def served_failure(exc: Exception, otherwise: str) -> dict:
    """Say why a served read failed, and what to do; never render its message.

    A refusal is a known answer and fails.  A server that did not answer, or an
    error that is not recognised, leaves the evidence unknown.
    """
    from .vuoro_credentials import CredentialResolutionError

    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    code = getattr(exc, "code", None)
    if response is not None:
        try:
            code = response.json()["error"]["code"]
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
    evidence = {}
    if type(status) is int:
        evidence["http_status"] = status
        if isinstance(code, str) and code in SERVER_CODES:
            evidence["server_code"] = code
    if isinstance(exc, CredentialResolutionError):
        return _check("fail", "credential-file-unusable", next_step=(
            "Put the credential issued for this server in the profile's credential file, "
            "a regular file with mode 0600."))
    if type(status) is not int:
        try:
            from httpx import TransportError
        except ImportError:
            TransportError = TimeoutError  # type: ignore[misc,assignment]
        if isinstance(exc, (TimeoutError, ConnectionError, TransportError)):
            return _check("unknown", "server-unreachable", next_step=(
                "Check the network and the profile's endpoint, then run the doctor again. "
                "This says nothing about the credential."))
        return _check("unknown", otherwise, next_step=(
            "Run 'sprintctl doctor' to check the profile, credential and server."))
    if status == 401 and code == "identity-revoked":
        return _check("fail", "credential-revoked", **evidence, next_step=(
            "Issue a replacement credential and put it in the profile's credential file. "
            "Keep .sprintctl as it is."))
    if status == 401:
        return _check("fail", "credential-not-accepted", **evidence, next_step=(
            "The server does not know this credential. Put one issued for this server in the "
            "profile's credential file."))
    if status == 403 and code == "repo-unauthorized":
        return _check("fail", "repository-not-authorized", **evidence, next_step=(
            "Check repo_id in .sprintctl/backend.json. If it is right, ask for a credential that "
            "covers this repository."))
    if status == 403:
        return _check("fail", "read-authority-missing", **evidence, next_step=(
            "The credential is valid but may not read. Ask the server's operator to grant it "
            "work:read."))
    if status in {502, 503, 504}:
        return _check("unknown", "server-unreachable", **evidence, next_step=(
            "The server is not available. Run the doctor again later."))
    return _check("unknown", otherwise, **evidence, next_step=(
        "Report the status and code to the server's operator."))


def local_snapshot(path: Path) -> dict:
    """Read bounded metadata and canonical records in one transaction."""
    try:
        if not path.exists():
            return _check("unknown", "outbox-missing")
        if not stat.S_ISREG(path.lstat().st_mode):
            return _check("fail", "outbox-not-regular")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            # Bound SQLite work even for malformed legacy databases.
            budget = iter(range(10_000))
            conn.set_progress_handler(lambda: next(budget, None) is None, 1000)
            conn.execute("BEGIN")
            shape = conn.execute(
                "SELECT COUNT(*) n,MAX(length(CAST(origin_stream_id AS BLOB))) id_bytes,"
                "SUM(CASE WHEN typeof(origin_stream_id)<>'text' OR typeof(next_origin_seq)<>'integer' THEN 1 ELSE 0 END) invalid_types "
                "FROM outbox_stream"
            ).fetchone()
            if shape["n"] != 1:
                return _check("unknown" if not shape["n"] else "fail", "stream-identity-unavailable")
            if shape["invalid_types"] or shape["id_bytes"] != 36:
                return _check("fail", "stream-metadata-type-or-size-invalid")
            streams = conn.execute("SELECT origin_stream_id,next_origin_seq FROM outbox_stream").fetchmany(2)
            if len(streams) != 1:
                return _check("unknown" if not streams else "fail", "stream-identity-unavailable")
            stream, next_seq = tuple(streams[0])
            if not isinstance(stream, str) or str(UUID(stream)) != stream:
                return _check("fail", "stream-identity-invalid")
            if type(next_seq) is not int or next_seq < 1:
                return _check("fail", "next-sequence-invalid")
            row = conn.execute(
                "SELECT COUNT(*) n,MIN(origin_seq) lo,MAX(origin_seq) hi,"
                "COUNT(DISTINCT origin_seq) distinct_n,"
                "SUM(CASE WHEN typeof(origin_stream_id)<>'text' OR origin_stream_id<>? OR typeof(origin_seq)<>'integer' OR typeof(schema_version)<>'integer' THEN 1 ELSE 0 END) foreign_n "
                "FROM outbox_record", (stream,),
            ).fetchone()
            n, lo, hi = row["n"], row["lo"], row["hi"] or 0
            if row["foreign_n"] or n != row["distinct_n"] or n != hi or (n and lo != 1) or next_seq != hi + 1:
                return _check("fail", "local-sequence-gap-or-mismatch")
            if n > MAX_RECEIPTS:
                return _check("unknown", "receipt-inspection-limit")
            byte_size = "+".join(f"COALESCE(length(CAST({column} AS BLOB)),0)" for column in _TEXT_COLUMNS)
            sizes = conn.execute(f"SELECT MAX({byte_size}),SUM({byte_size}) FROM outbox_record").fetchone()
            if (sizes[0] or 0) > MAX_RECORD_BYTES or (sizes[1] or 0) > MAX_TOTAL_RECORD_BYTES:
                return _check("unknown", "record-inspection-byte-limit")
            columns = ",".join((*_TEXT_COLUMNS, "origin_seq", "schema_version"))
            records = conn.execute(f"SELECT {columns} FROM outbox_record ORDER BY origin_seq").fetchall()
            digests = {}
            retired = []
            receipt_event_ids = []
            for value in records:
                try:
                    json.loads(value["payload"], object_pairs_hook=_unique_object)
                except (ValueError, RecursionError):
                    return _check("fail", "local-record-unreadable", stream_id=stream,
                                  origin_seq=value["origin_seq"], next_step=(
                        "No command can read past this record. Keep the outbox and restore it from "
                        "a backup; do not remove the record."))
                record = outbox._record_from_row(value)
                if not _payload_intact(record):
                    return _check("fail", "local-record-invalid", stream_id=stream,
                                  origin_seq=record.origin_seq, event_id=str(UUID(record.event_id)),
                                  record_class=record.record_class)
                digests[record.origin_seq] = {"event_id": record.event_id, "digest": _content_digest(record)}
                if _is_retired(record):
                    retired.append({"origin_seq": record.origin_seq, "event_id": record.event_id,
                                    "event_type": record.event_type})
                try:
                    canonical_id = str(UUID(record.event_id))
                except ValueError:
                    # Generic observation identities predate UUID-only command
                    # receipts; preserve those records without using IDs as paths.
                    if record.record_class == "authority-command":
                        return _check("fail", "authority-event-identity-invalid")
                    continue
                if canonical_id != record.event_id:
                    if record.record_class == "authority-command":
                        return _check("unknown", "noncanonical-receipt-event-identity")
                    continue
                receipt_event_ids.append(record.event_id)
            return _check("pass", "contiguous-local-snapshot", stream_id=stream,
                          next_origin_seq=next_seq, record_count=n, retired_records=retired,
                          receipt_event_ids=receipt_event_ids, record_digests=digests)
    except (OSError, sqlite3.Error, ValueError, TypeError, LookupError, RecursionError):
        return _check("unknown", "outbox-inspection-unavailable", next_command=authority_recovery.RECONCILE,
                      next_step="If that cannot read the outbox either, keep the file and restore it "
                                "from a backup.")


def read_ledger(profile, *, repo_id: str) -> dict:
    """Read the owner's bounded, offset-ordered ledger once, for every stream."""
    after = total = total_bytes = 0
    rows, cursors = [], []
    while True:
        response = served.read_records(profile, repo_id=repo_id, after_offset=after, limit=250)
        if response.get("repo_id") != repo_id:
            return _check("fail", "server-repository-mismatch")
        page = response.get("records")
        cursors.append(response.get("stream_high_water"))
        if not isinstance(page, list) or len(page) > 250:
            return _check("unknown", "server-record-page-invalid")
        for entry in page:
            total += 1
            if total > MAX_REMOTE_ROWS:
                return _check("unknown", "server-record-inspection-limit")
            offset = entry.get("ingest_offset")
            if type(offset) is not int or offset <= after:
                return _check("unknown", "server-record-offset-invalid")
            after = offset
            raw = entry.get("record")
            if not isinstance(raw, dict):
                return _check("unknown", "server-record-invalid")
            size = len(json.dumps(raw, ensure_ascii=False).encode("utf-8"))
            total_bytes += size
            if size > MAX_RECORD_BYTES or total_bytes > MAX_TOTAL_RECORD_BYTES:
                return _check("unknown", "server-record-inspection-byte-limit")
            rows.append((offset, raw))
        if len(page) < 250:
            return _check("pass", "ledger-read", rows=rows, cursors=cursors)


def remote_prefix(ledger: dict, snapshot: dict) -> dict:
    """Judge the live stream by the ledger's records, not just its cursor."""
    if ledger["status"] != "pass":
        return ledger
    high_water = None
    for page in ledger["cursors"]:
        cursor = page.get(snapshot["stream_id"]) if isinstance(page, dict) else None
        if type(cursor) is not int or cursor < 0:
            return _check("unknown", "server-stream-cursor-unavailable")
        if high_water is not None and high_water != cursor:
            return _check("unknown", "server-stream-changed-during-read")
        high_water = cursor
    matching = {}
    for offset, raw in ledger["rows"]:
        if raw.get("origin_stream_id") != snapshot["stream_id"]:
            continue
        try:
            record = outbox.OutboxRecord(**raw)
            digest = _content_digest(record)
        except (TypeError, ValueError):
            return _check("fail", "server-record-integrity-invalid", ingest_offset=offset,
                          next_step=authority_recovery.served_damage_step(offset))
        if record.origin_seq in matching:
            return _check("fail", "server-stream-duplicate-sequence")
        matching[record.origin_seq] = {"event_id": record.event_id, "digest": digest}
    waiting = next((row for row in snapshot["retired_records"] if row["origin_seq"] > high_water), None)
    if waiting is not None:
        return _check("fail", "retired-record-blocks-stream", server_next_origin_seq=high_water + 1,
                      blocking_record=waiting, next_command=authority_recovery.RECONCILE)
    if high_water + 1 != snapshot["next_origin_seq"]:
        return _check("fail", "server-client-sequence-mismatch", server_next_origin_seq=high_water + 1)
    if len(matching) != high_water:
        return _check("unknown", "server-committed-prefix-incomplete")
    if matching != snapshot["record_digests"]:
        return _check("fail", "server-client-record-divergence")
    return _check("pass", "server-client-committed-prefix-aligned", server_next_origin_seq=high_water + 1,
                  compared_records=len(matching))


def terminal_permissions(path: Path) -> dict:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return _check("unknown", "terminal-directory-missing")
    except OSError:
        return _check("unknown", "terminal-directory-unavailable")
    mode = stat.S_IMODE(metadata.st_mode)
    if not stat.S_ISDIR(metadata.st_mode) or mode != 0o700 or metadata.st_uid != os.geteuid():
        return _check("fail", "terminal-directory-not-owned-0700", observed_mode=f"{mode:04o}")
    return _check("pass", "terminal-directory-owned-0700")


def _receipt(path: Path, *, remaining_bytes: int) -> tuple[dict, int] | None:
    """No-follow bounded receipt read; never render any receipt content."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        limit = min(MAX_RECEIPT_BYTES, remaining_bytes)
        if (not stat.S_ISREG(info.st_mode) or info.st_size > limit
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid()):
            raise ValueError("invalid receipt")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("invalid receipt")
        value = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(value, dict):
            raise ValueError("invalid receipt")
        return value, len(raw)
    finally:
        os.close(fd)


def quarantine_check(paths, snapshot: dict) -> dict:
    if snapshot["status"] != "pass":
        return _check("unknown", "current-stream-unavailable")
    stream = snapshot["stream_id"]
    for suffix in ("quarantined.db", "rollover.json"):
        path = paths.state_dir / f"authority-command-outbox.{stream}.{suffix}"
        if path.exists() or path.is_symlink():
            return _check("fail", "current-stream-was-rolled-over")
    try:
        if paths.terminal_dir.is_symlink():
            return _check("fail", "terminal-directory-not-regular")
        remaining_bytes = MAX_TOTAL_RECORD_BYTES
        for event_id in snapshot["receipt_event_ids"]:
            if not isinstance(event_id, str) or str(UUID(event_id)) != event_id:
                return _check("fail", "event-identity-invalid")
            receipt = _receipt(paths.terminal_dir / f"{event_id}.json", remaining_bytes=remaining_bytes)
            if receipt is None:
                continue
            value, consumed = receipt
            remaining_bytes -= consumed
            if value.get("event_id") != event_id or value.get("outcome") not in {
                "accepted", "rejected", "absent-from-served-ledger", "quarantined-divergent-stream",
            }:
                return _check("fail", "terminal-receipt-invalid")
            if value["outcome"] != "quarantined-divergent-stream" and "quarantine_reason" in value:
                return _check("fail", "terminal-receipt-invalid")
            if value["outcome"] == "quarantined-divergent-stream":
                return _check("fail", "current-stream-quarantined")
    except (OSError, ValueError, TypeError, RecursionError):
        return _check("unknown", "terminal-receipt-inspection-unavailable")
    return _check("pass", "no-current-stream-quarantine-observed")


def rollover_leftovers(paths) -> dict:
    """Name working copies that a killed rollover left; the doctor removes nothing."""
    try:
        copies = authority_config.interrupted_rollover_copies(paths)
    except OSError:
        return _check("unknown", "state-directory-unavailable")
    if not copies:
        return _check("pass", "no-interrupted-rollover-copy")
    return _check("fail", "interrupted-rollover-copy", copies=[
        {"path": str(copy.path), "redundant": copy.redundant, "next_command": copy.next_command}
        for copy in copies
    ])


def archived_stream(archived: authority_config.ArchivedOutbox, ledger: dict | None) -> dict:
    """Judge one closed stream's file: is what rollover kept still all there?

    Closing a stream was the operator's decision, so records the server does
    not have are counted, not failed.  Losing or damaging them afterwards fails.
    """
    path = archived.path
    result = {"role": archived.role, "path": str(path), "stream_id": archived.stream_id}
    files = [file for file in (path, *(Path(f"{path}{end}") for end in ("-journal", "-wal", "-shm")))
             if file.exists() or file.is_symlink()]
    files += [archived.manifest] if archived.manifest is not None else []

    def lost(reason: str, **evidence) -> dict:
        return {**result, **_check("fail", reason, **evidence, next_step=(
            "Keep the file and restore it from a backup. If there is none, this command sets it "
            "aside, and the doctor no longer reports it:"
        ), next_command=authority_config.set_aside_command(*(files or [path])))}

    try:
        if archived.role == "archive" and path not in files:
            return lost("archive-missing")
        if path.is_symlink() or not path.is_file():
            return lost("archive-not-regular")
        if path.stat().st_size > 2 * MAX_TOTAL_RECORD_BYTES:
            return {**result, **_check("unknown", "archive-inspection-byte-limit")}
    except OSError:
        return lost("archive-unreadable")
    records = authority_config.read_outbox_file(path)
    if records is None:
        return lost("archive-unreadable")
    if {row["origin_stream_id"] for row in records} != {archived.stream_id}:
        return lost("archive-holds-another-stream")
    result["record_count"] = len(records)
    if path.name.startswith("."):
        visible = path.with_name(path.name.lstrip("."))
        return {**result, **_check(
            "fail", "kept-copy-hidden",
            next_step="It may hold the only copy of some records. Give it a visible name:",
            next_command=f"mv -n -- {shlex.quote(str(path))} {shlex.quote(str(visible))}")}
    if ledger is None or ledger["status"] != "pass":
        return {**result, **_check("unknown", "archive-readable-but-server-ledger-unavailable")}
    served_ids = {raw.get("event_id") for _, raw in ledger["rows"]
                  if raw.get("origin_stream_id") == archived.stream_id}
    result["not_on_server_count"] = sum(row["event_id"] not in served_ids for row in records)
    damaged = [row for row in records if not _row_intact(row)]
    if damaged:
        result["damaged_sequences"] = [row["origin_seq"] for row in damaged][:MAX_LISTED_RETIRED]
    if any(row["event_id"] not in served_ids for row in damaged):
        return lost("archived-record-damaged")
    return {**result, **_check("pass", "archive-complete")}


def _row_intact(row: dict) -> bool:
    try:
        return outbox._canonical_payload(json.loads(row["payload"]))[2] == row["payload_sha256"]
    except (TypeError, ValueError, RecursionError):
        return False


def _worst(statuses) -> str:
    statuses = set(statuses)
    return next((status for status in ("fail", "unknown") if status in statuses), "pass")


def archived_streams(verdicts: list[dict], *, complete: bool = True) -> dict:
    """Summarise the closed streams' verdicts, so the overall result follows the worst."""
    if not complete:
        return _check("unknown", "archive-count-limit")
    if not verdicts:
        return _check("pass", "no-archived-stream", archive_count=0)
    status = _worst(row["status"] for row in verdicts)
    return _check(status, {
        "pass": "every-archived-stream-complete", "unknown": "archived-stream-unverified",
        "fail": "archived-stream-needs-attention",
    }[status], archive_count=len(verdicts))


def command_authorization(profile, identity: dict) -> dict:
    """Compare the caller's authorities, as the owner reports them, with the catalog.

    The service admits a call when its ``required_authority`` is in this same
    set.  Discovery alone proves nothing, so a server that does not report the
    set leaves the answer unknown.
    """
    try:
        required = served.required_authorities(profile)
    except Exception as exc:
        return served_failure(exc, "operation-catalog-unavailable")
    absent = [name for name in COMMAND_OPERATIONS if name not in required]
    if absent:
        return _check("fail", "command-operation-not-served", missing_operations=absent)
    needed = {name: required[name] for name in COMMAND_OPERATIONS}
    if not all(isinstance(value, str) and value for value in needed.values()):
        return _check("unknown", "required-authority-not-published")
    held = identity.get("authorities")
    if not isinstance(held, list) or not all(isinstance(value, str) for value in held):
        return _check("unknown", "owner-does-not-report-authorities", required_authorities=needed)
    lacking = {name: value for name, value in needed.items() if value not in held}
    if lacking:
        return _check("fail", "command-authority-missing", required_authorities=needed,
                      missing_authorities=lacking)
    return _check("pass", "owner-reported-authorities-cover-commands", required_authorities=needed)


def render_details(check: dict) -> list[str]:
    """Return the text lines that say what a check found and what to run next."""
    lines = []
    if check.get("retired_record_count"):
        shown = ", ".join(str(row["origin_seq"]) for row in check["retired_records"][:20])
        more = "" if check["retired_record_count"] <= 20 else ", ..."
        lines.append(f"{check['retired_record_count']} retired record(s), at sequence {shown}{more}")
    if "blocking_record" in check:
        row = check["blocking_record"]
        lines.append(f"sequence {row['origin_seq']} ({row['event_type']}) can never be sent")
    for name, authority in check.get("missing_authorities", {}).items():
        lines.append(f"{name} needs {authority}")
    lines += [f"missing from the server: {name}" for name in check.get("missing_operations", ())]
    if "server_code" in check:
        lines.append(f"the server answered {check['http_status']} {check['server_code']}")
    if "next_step" in check:
        lines.append(f"next: {check['next_step']}")
    if "next_command" in check:
        lines.append(f"next: {check['next_command']}")
    lines += [f"next: {copy['next_command']}" for copy in check.get("copies", ())]
    return lines


def _damaged_record_command(paths, snapshot: dict) -> str:
    """A damaged command is settled from the server's copy; after that, close the stream."""
    try:
        settled = snapshot["record_class"] != outbox.AUTHORITY_COMMAND or (
            authority_config.terminal_authority_outcome(paths, event_id=snapshot["event_id"]) is not None
        )
    except (authority_config.AuthorityCommandConfigError, OSError):
        settled = False
    return authority_recovery.ROLLOVER if settled else authority_recovery.RECONCILE


def render_stream(row: dict) -> list[str]:
    """Return the text lines for one closed stream."""
    lines = [f"{row['role']} {row['path']}: {row['status']} ({row['reason']})"]
    if row.get("not_on_server_count"):
        lines.append(f"  {row['not_on_server_count']} of {row['record_count']} record(s) never reached the server")
    return lines + [f"  {line}" for line in render_details(row)]


def diagnose(paths, profile, *, repo_id: str, check_permissions: bool = True,
             check_sequence: bool = True, probe_reservation_id: int | None = None,
             session_id: str | None = None) -> dict:
    checks = {}
    exercised = []
    actor = None
    try:
        identity = served.identity_current(profile, repo_id=repo_id)
        if identity.get("repo_id") != repo_id or not isinstance(identity.get("actor"), str) or not identity["actor"].strip():
            raise ValueError("invalid identity")
        actor = identity["actor"]
        checks["authenticated_identity"] = _check("pass", "authenticated-owner-read")
        exercised.append("work.identity.current")
    except Exception as exc:
        checks["authenticated_identity"] = served_failure(exc, "authenticated-owner-read-unavailable")
    checks["command_authorization"] = (
        _check("unknown", "authenticated-identity-unavailable") if actor is None
        else command_authorization(profile, identity)
    )
    if check_permissions:
        checks["terminal_permissions"] = terminal_permissions(paths.terminal_dir)
    streams = []
    if check_sequence:
        snapshot = local_snapshot(paths.outbox_path)
        checks["local_sequence"] = {key: value for key, value in snapshot.items()
                                    if key not in {"receipt_event_ids", "record_digests", "retired_records"}}
        if snapshot["reason"] == "local-record-invalid":
            checks["local_sequence"]["next_command"] = _damaged_record_command(paths, snapshot)
        if snapshot.get("retired_records"):
            checks["local_sequence"].update(
                retired_record_count=len(snapshot["retired_records"]),
                retired_records=snapshot["retired_records"][:MAX_LISTED_RETIRED],
            )
        checks["rollover_leftovers"] = rollover_leftovers(paths)
        checks["stream_quarantine"] = quarantine_check(paths, snapshot)
        checks["server_sequence"] = _check(
            "unknown", "authenticated-identity-unavailable" if actor is None else "local-stream-unavailable")
        try:
            closed = authority_config.archived_outboxes(paths)
        except OSError:
            closed = None
        ledger = None
        if actor is not None and (snapshot["status"] == "pass" or closed):
            try:
                ledger = read_ledger(profile, repo_id=repo_id)
                exercised.append("work.read.records")
            except Exception as exc:
                ledger = served_failure(exc, "server-stream-read-unavailable")
            if snapshot["status"] == "pass":
                checks["server_sequence"] = remote_prefix(ledger, snapshot)
                if ledger["status"] == "pass" and local_snapshot(paths.outbox_path) != snapshot:
                    checks["server_sequence"] = _check("unknown", "local-stream-changed-during-read")
                checks["stream_quarantine"] = quarantine_check(paths, snapshot)
        live = [checks[name] for name in ("local_sequence", "stream_quarantine", "server_sequence")]
        status = _worst(row["status"] for row in live)
        streams.append({
            "role": "current", "path": str(paths.outbox_path), "stream_id": snapshot.get("stream_id"),
            **_check(status, next(row["reason"] for row in reversed(live) if row["status"] == status)),
        })
        if closed is None:
            checks["archived_streams"] = _check("unknown", "state-directory-unavailable")
        else:
            verdicts = [archived_stream(row, ledger) for row in closed[:MAX_ARCHIVES]]
            checks["archived_streams"] = archived_streams(verdicts, complete=len(closed) <= MAX_ARCHIVES)
            streams += verdicts
    checks["write_probe"] = _check("unknown", "explicit-own-reservation-probe-required")
    if probe_reservation_id is not None:
        write_attempted = False
        # The probe touches a reservation, which needs neither command operation.
        prerequisites = all(row["status"] == "pass" for key, row in checks.items()
                            if key not in {"write_probe", "command_authorization"})
        if not prerequisites or not session_id or actor is None:
            checks["write_probe"] = _check("unknown", "probe-prerequisites-unverified")
        else:
            try:
                def owned(response):
                    row = response.get("reservation", {})
                    return (response.get("repo_id") == repo_id and row.get("id") == probe_reservation_id
                            and row.get("actor") == actor and row.get("session_id") == session_id
                            and row.get("state") == "active")
                row = served.reservation_operation(profile, "work.read.reservation", repo_id=repo_id,
                    arguments={"reservation_id": probe_reservation_id})
                exercised.append("work.read.reservation")
                if not owned(row):
                    checks["write_probe"] = _check("fail", "probe-reservation-not-current-own-session")
                else:
                    write_attempted = True
                    updated = served.reservation_operation(profile, "work.reservation.touch", repo_id=repo_id,
                        arguments={"reservation_id": probe_reservation_id, "session_id": session_id})
                    exercised.append("work.reservation.touch")
                    checks["write_probe"] = _check("pass" if owned(updated) else "unknown",
                        "authenticated-reservation-activity-recorded" if owned(updated) else "probe-result-binding-unverified")
            except Exception:
                checks["write_probe"] = _check("unknown", "probe-failed-or-outcome-unknown")
        checks["write_probe"].update(reservation_id=probe_reservation_id, write_attempted=write_attempted)
    status = _worst(row["status"] for row in checks.values())
    return {"repo_id": repo_id, "status": status, "checks": checks, "streams": streams,
            "operations_exercised": exercised, "authorizes_command_submission": False,
            "scope": "Selected preflight observations; other operations still require their own authorization.",
            "write_probe_scope": "Selected reservation activity; actor/session metadata checks are advisory and not atomic ownership proof.",
            "retired_paths": ["authority-credentials", "claim-recovery"]}
