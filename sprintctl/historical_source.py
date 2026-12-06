"""S4 destination historical-source material, not authority admission.

Pure preparation/verification only. A reviewed source manifest and its
provenance must be authenticated by a future owner importer before persistence.
None of these values establish a run, grant, execution fact or Decision.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import uuid
from typing import Any

SCHEMA = "s4-historical-source/v1"
DOMAIN = "s4-historical-source/v1"
MAX_LINE_BYTES = 4 * 1024 * 1024
_HEX = re.compile(r"[0-9a-f]{64}")
_GIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_EVENT = re.compile(r"ad:[0-9A-HJKMNP-TV-Z]{26}")


class HistoricalSourceError(ValueError):
    """Preparation refused without including source contents."""


def _need(condition: bool, reason: str) -> None:
    if not condition:
        raise HistoricalSourceError(reason)


def _fields(value: Any, keys: set[str]) -> None:
    _need(isinstance(value, dict) and set(value) == keys, "invalid closed fields")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise HistoricalSourceError("invalid canonical JSON") from exc


def _hash(value: Any) -> bool:
    return isinstance(value, str) and _HEX.fullmatch(value) is not None


def _text(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 4096
        and bool(value.strip())
        and "\0" not in value
    )


def _positive(value: Any) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def _object(pairs):
    out = {}
    for key, value in pairs:
        _need(key not in out, "duplicate JSON object key")
        out[key] = value
    return out


def _bad_constant(_value):
    raise HistoricalSourceError("nonfinite JSON")


def _parse_line(raw: bytes) -> dict:
    _need(
        type(raw) is bytes and 0 < len(raw) <= MAX_LINE_BYTES, "invalid raw line bound"
    )
    ending = 2 if raw.endswith(b"\r\n") else 1
    _need(
        raw.endswith((b"\r", b"\n"))
        and b"\n" not in raw[:-ending]
        and b"\r" not in raw[:-ending],
        "invalid raw line framing",
    )
    try:
        value = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_bad_constant
        )
        _need(isinstance(value, dict), "source record must be an object")
        _canonical(value)  # also refuses overflowed floats, invalid Unicode
        return value
    except HistoricalSourceError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise HistoricalSourceError("invalid raw line JSON") from exc


def _review(review: dict) -> None:
    _fields(
        review,
        {"manifest_sha256", "source_report_sha256", "mapping_revision", "review_ref"},
    )
    _need(
        _hash(review["manifest_sha256"]) and _hash(review["source_report_sha256"]),
        "invalid review digests",
    )
    _need(
        _text(review["mapping_revision"]) and _text(review["review_ref"]),
        "missing mapping/review binding",
    )


def _position(binding: dict) -> None:
    common = {
        "stream_state",
        "source_repo_id",
        "source_id",
        "source_sha256",
        "line",
        "byte_offset",
    }
    _need(isinstance(binding, dict), "invalid closed fields")
    state = binding.get("stream_state")
    if state == "committed_shard":
        _fields(binding, common | {"shard_path", "git_commit", "git_blob"})
        path = binding["shard_path"]
        _need(
            _text(path)
            and not path.startswith("/")
            and all(p not in {"", ".", ".."} for p in path.split("/")),
            "invalid committed shard path",
        )
        _need(
            all(
                isinstance(binding[k], str) and _GIT.fullmatch(binding[k])
                for k in ("git_commit", "git_blob")
            ),
            "invalid committed Git basis",
        )
    elif state == "uncommitted_tail":
        _fields(binding, common | {"capture_host", "source_path", "reviewing_operator"})
        _need(
            all(
                _text(binding[k])
                for k in ("capture_host", "source_path", "reviewing_operator")
            )
            and binding["source_path"].startswith("/"),
            "invalid protected tail basis",
        )
    else:
        raise HistoricalSourceError("unsupported raw line provenance")
    _need(
        _text(binding["source_repo_id"])
        and _text(binding["source_id"])
        and _hash(binding["source_sha256"]),
        "invalid source identity",
    )
    offset = binding["byte_offset"]
    _need(
        _positive(binding["line"]) and type(offset) is int and 0 <= offset < 2**63,
        "invalid original source position",
    )


def _event(value: Any) -> bool:
    return isinstance(value, str) and _EVENT.fullmatch(value) is not None


def _origin(stream, seq) -> None:
    _need(isinstance(stream, str) and _positive(seq), "invalid producer position")
    try:
        _need(str(uuid.UUID(stream)) == stream, "invalid producer stream")
    except ValueError as exc:
        raise HistoricalSourceError("invalid producer stream") from exc


def _original_digest(event: dict, field: str) -> dict:
    # Distinguish absence, not merely null. Never synthesize an authored hash.
    if field not in event:
        return {"present": False, "sha256": None}
    value = event[field]
    _need(_hash(value), "malformed original digest")
    return {"present": True, "sha256": value}


def _record_digest(event: dict, original: dict, domain: str, validation: str) -> dict:
    _need(
        domain in ("unknown", "auditctl-central-v1"),
        "unsupported source record digest domain",
    )
    result = {**original, "domain": domain, "status": "absent"}
    if not original["present"]:
        return result
    if domain == "unknown":
        result["status"] = "unknown-domain"
        return result
    if validation != "current-valid" or "origin_stream_id" not in event:
        result["status"] = "unverifiable-domain"
        return result
    # Auditctl central-v1 immutable record algorithm, distinct from line hash.
    names = (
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
    )
    _need(
        all(name in event for name in names) and "created_at" in event,
        "incomplete central digest basis",
    )
    value = {name: event[name] for name in names}
    value["producer_created_at"] = event["created_at"]
    _need(
        _sha(_canonical(value)) == original["sha256"],
        "original central record digest mismatch",
    )
    result["status"] = "verified"
    return result


def _content(value: dict) -> bytes:
    # Bytes of this closed representation are the new immutable content binding.
    # The caller's future destination chain/received timestamp is intentionally absent.
    return _canonical(
        {"schema_version": SCHEMA, "authority": "historical-source-only", **value}
    )


def prepare_raw_line(
    *,
    raw: bytes,
    binding: dict,
    review: dict,
    source_row: dict,
    record_digest_domain: str,
) -> bytes:
    """Build exact immutable material from an externally reviewed source location.

    source_row is the exact source-diagnostics row; its supplied raw hash/identity/position must match the raw bytes and
    binding. This does not authenticate the review or verify Git/blob/full
    source bytes. Only exact current-valid and explicitly reviewed historical
    empty-runtime-session refusals are supported by this first slice.
    """
    _review(review)
    _position(binding)
    _fields(
        source_row,
        {
            "raw_line_sha256",
            "event_id",
            "origin_stream_id",
            "origin_seq",
            "validation",
            "source_id",
            "line",
            "byte_offset",
        },
    )
    raw_hash = _sha(raw) if type(raw) is bytes and len(raw) <= MAX_LINE_BYTES else None
    _need(
        raw_hash is not None and raw_hash == source_row["raw_line_sha256"],
        "raw line digest mismatch",
    )
    _need(
        all(
            source_row[k] == binding[k] and type(source_row[k]) is type(binding[k])
            for k in ("source_id", "line", "byte_offset")
        ),
        "reviewed location mismatch",
    )
    event = _parse_line(raw)
    _need(
        _event(event.get("id")) and event["id"] == source_row["event_id"],
        "invalid stable event identity",
    )
    if "event_id" in event:
        _need(event["event_id"] == event["id"], "event identity conflict")
    envelope = {
        "event_id",
        "schema_version",
        "record_class",
        "origin_stream_id",
        "origin_seq",
        "event_type",
        "runtime_session_id",
        "occurred_at",
        "basis_revision",
        "correlation_id",
        "causation_id",
        "payload",
        "payload_sha256",
    }
    _need(
        not envelope & event.keys() or envelope <= event.keys(),
        "partial original envelope",
    )
    if envelope <= event.keys():
        _need(
            type(event["schema_version"]) is int
            and event["schema_version"] == 1
            and event["event_type"] == event.get("type")
            and event["occurred_at"] == event.get("ts"),
            "original envelope identity mismatch",
        )
        fields = {"summary", "refs", "source", "metadata"}
        _need(fields <= event.keys(), "incomplete original payload mapping")
        projected = {key: event[key] for key in fields}
        projected["detail"] = event.get("detail")
        _need(
            _canonical(projected) == _canonical(event["payload"]),
            "original payload projection mismatch",
        )
    origin_fields = {"origin_stream_id", "origin_seq"}
    _need(
        origin_fields <= event.keys() or not origin_fields & event.keys(),
        "partial original producer position",
    )
    stream = event.get("origin_stream_id")
    seq = event.get("origin_seq")
    if origin_fields <= event.keys():
        _origin(stream, seq)
    _need(
        stream == source_row["origin_stream_id"]
        and seq == source_row["origin_seq"]
        and type(seq) is type(source_row["origin_seq"]),
        "reviewed producer position mismatch",
    )
    cls = event.get("record_class")
    _need(
        "record_class" not in event or cls in ("observation", "decision"),
        "invalid historical class",
    )
    context = event.get("resolved_context")
    _need(
        "resolved_context" not in event or isinstance(context, dict),
        "invalid original context",
    )
    class_present = isinstance(context, dict) and "stream_class" in context
    stream_class = context["stream_class"] if class_present else None
    _need(
        not class_present or stream_class in ("live", "fixture"),
        "invalid original stream class",
    )
    status = source_row["validation"]
    if status == "current-valid":
        _need(
            event.get("runtime_session_id") != "",
            "inconsistent current validation",
        )
    elif status == "empty-runtime-session":
        _need(
            event.get("runtime_session_id") == "" and stream is not None,
            "unsupported historical refusal",
        )
    else:
        raise HistoricalSourceError("unsupported source validation status")
    payload = _original_digest(event, "payload_sha256")
    if payload["present"]:
        _need(
            isinstance(event.get("payload"), dict)
            and _sha(_canonical(event["payload"])) == payload["sha256"],
            "original payload digest mismatch",
        )
    original_record = _record_digest(
        event, _original_digest(event, "record_sha256"), record_digest_domain, status
    )
    return _content(
        {
            "representation": "raw-line",
            "historical_validation": "historical-rejected-current"
            if status == "empty-runtime-session"
            else "current-valid",
            "binding": binding,
            "review": review,
            "source_row": source_row,
            "raw_line_available": True,
            "raw_line_base64": base64.b64encode(raw).decode("ascii"),
            "original_event": event,
            "original_record_class": {"present": "record_class" in event, "value": cls},
            "original_stream_class": {"present": class_present, "value": stream_class},
            "original_payload_digest": payload,
            "original_record_digest": original_record,
            "establishes_execution_fact": False,
            "establishes_terminal_decision": False,
            "establishes_stream_completeness": False,
        }
    )


def prepare_index_gap(*, binding: dict, review: dict, source_row: dict) -> bytes:
    """Bind a reviewed index-only position as a gap, never a reconstructed row.

    The report-only gap representation supplies the type-tagged original row
    digest, not stored values. The separate index-source material preparation
    consumes a verified carrier without retroactively upgrading this gap.
    """
    _review(review)
    _fields(
        binding,
        {
            "stream_state",
            "source_repo_id",
            "snapshot_sha256",
            "audit_schema_version",
            "row_digest_domain",
        },
    )
    _need(
        binding["stream_state"] == "index_only"
        and _text(binding["source_repo_id"])
        and _hash(binding["snapshot_sha256"]),
        "invalid index gap provenance",
    )
    _need(
        type(binding["audit_schema_version"]) is int
        and binding["audit_schema_version"] in {2, 4}
        and binding["row_digest_domain"] == "auditctl-index-row/v1",
        "unsupported index source schema/domain",
    )
    _fields(
        source_row,
        {
            "origin_stream_id",
            "origin_seq",
            "event_id",
            "index_row_sha256",
            "validation",
            "validation_reason",
            "raw_line_available",
            "raw_line_sha256",
        },
    )
    _origin(source_row["origin_stream_id"], source_row["origin_seq"])
    _need(
        _event(source_row["event_id"]) and _hash(source_row["index_row_sha256"]),
        "invalid reviewed index row identity",
    )
    _need(
        source_row["raw_line_available"] is False
        and source_row["raw_line_sha256"] is None,
        "index gap cannot carry authored bytes",
    )
    status, reason = source_row["validation"], source_row["validation_reason"]
    _need(
        (status == "valid-current" and reason is None)
        or (
            status == "historical-rejected-current"
            and reason in ("empty-runtime-session-id", "current-validator-refused")
        ),
        "invalid reviewed index row validation",
    )
    return _content(
        {
            "representation": "index-only-gap",
            "binding": binding,
            "review": review,
            "source_row": source_row,
            "raw_line_available": False,
            "raw_line_base64": None,
            "original_event": None,
            "original_record_class": None,
            "original_stream_class": None,
            "original_payload_digest": None,
            "original_record_digest": None,
            "establishes_execution_fact": False,
            "establishes_terminal_decision": False,
            "establishes_stream_completeness": False,
        }
    )


def content_digest(material: bytes) -> str:
    """Verify closed canonical material and return its independent digest."""
    try:
        _need(
            type(material) is bytes and 0 < len(material) <= 20 * 1024 * 1024,
            "invalid material bound",
        )
        value = json.loads(
            material.decode("utf-8"),
            object_pairs_hook=_object,
            parse_constant=_bad_constant,
        )
        _need(
            isinstance(value, dict) and value.get("schema_version") == SCHEMA,
            "invalid material schema",
        )
        if value.get("representation") == "raw-line":
            raw = base64.b64decode(value["raw_line_base64"], validate=True)
            expected = prepare_raw_line(
                raw=raw,
                binding=value["binding"],
                review=value["review"],
                source_row=value["source_row"],
                record_digest_domain=value["original_record_digest"]["domain"],
            )
        elif value.get("representation") == "index-only-gap":
            expected = prepare_index_gap(
                binding=value["binding"],
                review=value["review"],
                source_row=value["source_row"],
            )
        elif value.get("representation") == "index-only-material":
            from .index_source_material import _prepare_record

            expected = _prepare_record(
                binding=value["binding"],
                review=value["review"],
                source_row=value["source_row"],
                index_material=value["index_material"],
            )
        else:
            raise HistoricalSourceError("invalid material representation")
        _need(material == expected, "material differs from verified representation")
    except HistoricalSourceError:
        raise
    except (ValueError, KeyError, TypeError, UnicodeError, RecursionError) as exc:
        raise HistoricalSourceError("invalid historical source material") from exc
    return "sha256:" + _sha(DOMAIN.encode() + b"\0" + material)
