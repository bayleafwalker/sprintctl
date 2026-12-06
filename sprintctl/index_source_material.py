"""Destination verification of Auditctl's closed private index-row material.

Only source preparation: no persistence, authentication, reconstructed
authored records, or upgrade of source classification. This intentionally
does not import or call Auditctl; the shared digest format is a wire contract.
"""

from __future__ import annotations

import base64
import json
import math
import re

from .historical_source import (
    HistoricalSourceError,
    _bad_constant,
    _canonical,
    _fields,
    _hash,
    _need,
    _object,
    _review,
    _sha,
    prepare_index_gap,
)

ROW_DOMAIN = "auditctl-index-row/v1"
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_DESTINATION_BYTES = 20 * 1024 * 1024
MAX_POSITIONS = 100_000
# Exact Auditctl v2/v4 audit_event schema columns at source-owner revision
# f15fc3cfb1ac22e6044e47fb28c2e09e2169005d (PR37).
_V2_COLUMNS = frozenset(
    {
        "id",
        "ts",
        "type",
        "actor",
        "summary",
        "detail",
        "refs",
        "source",
        "metadata",
        "created_at",
        "origin_stream_id",
        "origin_seq",
        "schema_version",
        "record_class",
        "runtime_session_id",
        "basis_revision",
        "correlation_id",
        "causation_id",
        "payload_sha256",
    }
)
_COLUMNS = {
    2: sorted(_V2_COLUMNS),
    4: sorted(_V2_COLUMNS | {"resolved_context", "stream_class"}),
}


def _parse_bound(raw: bytes, expected: str) -> dict:
    _need(
        type(raw) is bytes
        and 0 < len(raw) <= MAX_SOURCE_BYTES
        and _hash(expected)
        and _sha(raw) == expected,
        "index source artifact digest or bound mismatch",
    )
    try:
        result = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_bad_constant
        )
        _need(type(result) is dict, "index source artifact must be an object")
        _canonical(result)
        return result
    except HistoricalSourceError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise HistoricalSourceError("invalid index source artifact JSON") from exc


def _typed_cell(cell) -> None:
    _need(type(cell) is list and len(cell) == 2, "invalid typed index cell")
    tag, value = cell
    if tag == "null":
        _need(value is None, "invalid null cell")
    elif tag == "text":
        _need(type(value) is str, "invalid text cell")
    elif tag == "blob":
        _need(type(value) is str, "invalid blob cell")
        try:
            _need(
                base64.b64encode(base64.b64decode(value, validate=True)).decode("ascii")
                == value,
                "noncanonical blob cell",
            )
        except (ValueError, UnicodeError) as exc:
            raise HistoricalSourceError("invalid blob cell") from exc
    elif tag == "integer":
        _need(
            type(value) is str
            and re.fullmatch(r"0|-?[1-9][0-9]{0,18}", value) is not None,
            "invalid integer cell",
        )
        _need(-(2**63) <= int(value) < 2**63, "integer cell out of range")
    elif tag == "real":
        _need(type(value) is str and len(value) <= 64, "invalid real cell")
        try:
            number = float.fromhex(value)
            _need(
                not math.isnan(number) and number.hex() == value,
                "noncanonical real cell",
            )
        except (ValueError, OverflowError) as exc:
            raise HistoricalSourceError("invalid real cell") from exc
    else:
        raise HistoricalSourceError("unknown typed index cell")


def _prepare_record(
    *, binding: dict, review: dict, source_row: dict, index_material: dict
) -> bytes:
    """Re-derive one destination record, not proof of full source selection."""
    # Reuse the existing gap validator. The immutable original gap schema
    # remains independently valid and is never silently upgraded.
    result = json.loads(
        prepare_index_gap(binding=binding, review=review, source_row=source_row)
    )
    _fields(index_material, {"source_material_sha256", "row_material"})
    _need(
        _hash(index_material["source_material_sha256"]),
        "invalid source material digest",
    )
    row = index_material["row_material"]
    _fields(row, {"domain", "columns", "values"})
    columns = _COLUMNS[binding["audit_schema_version"]]
    _need(
        row["domain"] == ROW_DOMAIN
        and row["columns"] == columns
        and type(row["values"]) is list
        and len(row["values"]) == len(columns),
        "invalid typed index row schema",
    )
    for cell in row["values"]:
        _typed_cell(cell)
    cells = dict(zip(columns, row["values"], strict=True))
    _need(
        cells["id"] == ["text", source_row["event_id"]]
        and cells["origin_stream_id"] == ["text", source_row["origin_stream_id"]]
        and cells["origin_seq"] == ["integer", str(source_row["origin_seq"])],
        "typed index row identity mismatch",
    )
    _need(
        _sha(_canonical(row)) == source_row["index_row_sha256"],
        "typed index row differs from reviewed digest",
    )
    result["representation"] = "index-only-material"
    result["index_material"] = index_material
    encoded = _canonical(result)
    _need(
        len(encoded) <= MAX_DESTINATION_BYTES,
        "index destination material exceeds bound",
    )
    return encoded


def prepare_index_material_batch(
    *,
    carrier_raw: bytes,
    expected_carrier_sha256: str,
    report_raw: bytes,
    expected_report_sha256: str,
    source_repo_id: str,
    review: dict,
) -> tuple[bytes, ...]:
    """Verify the complete exact source carrier and report before returning rows.

    Both digests must be independently held. A caller's review ref and
    repository identity are mapping inputs, not proof of authority. The
    selection is not a whole producer stream or authored source coverage.
    """
    _review(review)
    _need(
        review["source_report_sha256"] == expected_report_sha256,
        "reviewed report digest differs",
    )
    report = _parse_bound(report_raw, expected_report_sha256)
    carrier = _parse_bound(carrier_raw, expected_carrier_sha256)
    _need(_canonical(carrier) == carrier_raw, "source carrier is not canonical bytes")
    _fields(
        report,
        {
            "schema_version",
            "qualification",
            "s4_authority_established",
            "cutover_authorized",
            "snapshot_sha256",
            "snapshot_byte_count",
            "audit_schema_version",
            "row_digest_domain",
            "requested_count",
            "covered_count",
            "missing_count",
            "historical_refusal_count",
            "covered_positions",
            "missing_positions",
        },
    )
    version = report["audit_schema_version"]
    _need(
        report["schema_version"] == "auditctl-index-source-preflight/v1"
        and report["qualification"] == "index-only-observation-not-authored-shard"
        and report["s4_authority_established"] is False
        and report["cutover_authorized"] is False
        and report["row_digest_domain"] == ROW_DOMAIN
        and type(version) is int
        and version in _COLUMNS
        and _hash(report["snapshot_sha256"])
        and type(report["snapshot_byte_count"]) is int
        and 0 < report["snapshot_byte_count"] <= MAX_SOURCE_BYTES,
        "unsupported source report",
    )
    metadata = {
        "schema_version": "auditctl-index-source-material/v1",
        "qualification": "index-row-material-not-authored-shard",
        "source_report_sha256": expected_report_sha256,
        "snapshot_sha256": report["snapshot_sha256"],
        "snapshot_byte_count": report["snapshot_byte_count"],
        "audit_schema_version": version,
        "row_digest_domain": ROW_DOMAIN,
        "raw_line_available": False,
        "raw_line_sha256": None,
        "s4_authority_established": False,
        "cutover_authorized": False,
        "stream_completeness_established": False,
    }
    _fields(carrier, set(metadata) | {"rows"})
    _need(
        _canonical({key: carrier[key] for key in metadata}) == _canonical(metadata),
        "source carrier provenance mismatch",
    )
    rows, expected_rows = carrier["rows"], report["covered_positions"]
    _need(
        type(rows) is list
        and type(expected_rows) is list
        and 0 < len(rows) == len(expected_rows) <= MAX_POSITIONS,
        "source carrier selection mismatch",
    )
    _need(
        all(
            type(report[key]) is int
            for key in (
                "requested_count",
                "covered_count",
                "missing_count",
                "historical_refusal_count",
            )
        )
        and report["requested_count"] == report["covered_count"] == len(rows)
        and report["missing_count"] == 0
        and report["missing_positions"] == [],
        "incomplete reviewed selection",
    )
    binding = {
        "stream_state": "index_only",
        "source_repo_id": source_repo_id,
        "snapshot_sha256": report["snapshot_sha256"],
        "audit_schema_version": version,
        "row_digest_domain": ROW_DOMAIN,
    }
    prepared = []
    previous = None
    event_ids = set()
    rejected = 0
    total_bytes = 0
    for entry, expected_row in zip(rows, expected_rows, strict=True):
        _fields(entry, {"report_row", "row_material"})
        _need(
            _canonical(entry["report_row"]) == _canonical(expected_row),
            "source carrier position differs from reviewed report",
        )
        record = _prepare_record(
            binding=binding,
            review=review,
            source_row=expected_row,
            index_material={
                "source_material_sha256": expected_carrier_sha256,
                "row_material": entry["row_material"],
            },
        )
        position = (expected_row["origin_stream_id"], expected_row["origin_seq"])
        event_id = expected_row["event_id"]
        _need(
            (previous is None or previous < position) and event_id not in event_ids,
            "duplicate or unordered source selection",
        )
        previous = position
        event_ids.add(event_id)
        rejected += expected_row["validation"] == "historical-rejected-current"
        total_bytes += len(record)
        _need(total_bytes <= 2 * MAX_SOURCE_BYTES, "destination batch exceeds bound")
        prepared.append(record)
    _need(
        rejected == report["historical_refusal_count"], "source refusal count mismatch"
    )
    return tuple(prepared)
