"""Independent destination wire-contract tests over synthetic index values."""

import copy
import hashlib
import json

import pytest

from sprintctl import historical_source as h
from sprintctl import index_source_material as m

STREAM = "b37cddf2-8c61-46ad-a89b-f2ac878fe342"
EVENT = "ad:" + "A" * 26
REPO = "fixture-repo"
SNAPSHOT = "2" * 64
ROW_DOMAIN = "auditctl-index-row/v1"


def canonical(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def sha(value):
    return hashlib.sha256(value).hexdigest()


def row(version, seq=1, event_id=EVENT, *, rejected=False):
    # Independent fixture vocabulary, not destination validator internals.
    columns = (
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
    )
    fields = {key: ["null", None] for key in columns}
    fields.update(
        id=["text", event_id],
        origin_stream_id=["text", STREAM],
        origin_seq=["integer", str(seq)],
        summary=["text", "café 雪"],
        metadata=["blob", "e30="],
        refs=["text", " [ ] "],
        record_class=["text", "decision"],
        schema_version=["real", "0x1.8000000000000p+0"]
        if rejected
        else ["integer", "1"],
        runtime_session_id=["text", ""] if rejected else ["null", None],
        payload_sha256=["text", "8" * 64],
    )
    if version == 4:
        fields.update(
            resolved_context=["text", " { } "], stream_class=["text", "fixture"]
        )
    keys = sorted(fields)
    typed = {"domain": ROW_DOMAIN, "columns": keys, "values": [fields[k] for k in keys]}
    report_row = {
        "event_id": event_id,
        "origin_stream_id": STREAM,
        "origin_seq": seq,
        "index_row_sha256": sha(canonical(typed)),
        "validation": "historical-rejected-current" if rejected else "valid-current",
        "validation_reason": "current-validator-refused" if rejected else None,
        "raw_line_available": False,
        "raw_line_sha256": None,
    }
    return {"report_row": report_row, "row_material": typed}


def artifacts(version=4):
    entries = [row(version), row(version, 2, "ad:" + "B" * 26, rejected=True)]
    report = {
        "schema_version": "auditctl-index-source-preflight/v1",
        "qualification": "index-only-observation-not-authored-shard",
        "s4_authority_established": False,
        "cutover_authorized": False,
        "snapshot_sha256": SNAPSHOT,
        "snapshot_byte_count": 4096,
        "audit_schema_version": version,
        "row_digest_domain": ROW_DOMAIN,
        "requested_count": len(entries),
        "covered_count": len(entries),
        "missing_count": 0,
        "historical_refusal_count": 1,
        "covered_positions": [copy.deepcopy(entry["report_row"]) for entry in entries],
        "missing_positions": [],
    }
    carrier = {
        "schema_version": "auditctl-index-source-material/v1",
        "qualification": "index-row-material-not-authored-shard",
        "source_report_sha256": sha(report_bytes(report)),
        "snapshot_sha256": SNAPSHOT,
        "snapshot_byte_count": 4096,
        "audit_schema_version": version,
        "row_digest_domain": ROW_DOMAIN,
        "raw_line_available": False,
        "raw_line_sha256": None,
        "s4_authority_established": False,
        "cutover_authorized": False,
        "stream_completeness_established": False,
        "rows": entries,
    }
    return report, carrier


def report_bytes(report):
    return json.dumps(report, sort_keys=True, ensure_ascii=False).encode() + b"\n"


def prepare(report, carrier, **kw):
    report_raw = report_bytes(report)
    carrier_raw = canonical(carrier)
    review = {
        "manifest_sha256": "1" * 64,
        "source_report_sha256": sha(report_raw),
        "mapping_revision": "fixture/v1",
        "review_ref": "fixture-review",
    }
    args = {
        "carrier_raw": carrier_raw,
        "expected_carrier_sha256": sha(carrier_raw),
        "report_raw": report_raw,
        "expected_report_sha256": sha(report_raw),
        "source_repo_id": REPO,
        "review": review,
        **kw,
    }
    return m.prepare_index_material_batch(**args)


@pytest.mark.parametrize("version", [2, 4])
def test_full_batch_retains_typed_values_and_no_authored_authority(version):
    report, carrier = artifacts(version)
    results = prepare(report, carrier)
    assert results == prepare(report, carrier)
    for raw, entry in zip(results, carrier["rows"], strict=True):
        value = json.loads(raw)
        assert value["representation"] == "index-only-material"
        assert value["source_row"] == entry["report_row"]
        assert value["index_material"] == {
            "source_material_sha256": sha(canonical(carrier)),
            "row_material": entry["row_material"],
        }
        assert value["binding"]["audit_schema_version"] == version
        assert value["binding"]["snapshot_sha256"] == SNAPSHOT
        assert value["binding"]["source_repo_id"] == REPO
        assert value["review"]["source_report_sha256"] == sha(report_bytes(report))
        assert value["raw_line_available"] is False
        for key in (
            "raw_line_base64",
            "original_event",
            "original_payload_digest",
            "original_record_digest",
            "original_record_class",
            "original_stream_class",
        ):
            assert value[key] is None
        for key in (
            "establishes_execution_fact",
            "establishes_terminal_decision",
            "establishes_stream_completeness",
        ):
            assert value[key] is False
        gap = h.prepare_index_gap(
            binding=value["binding"],
            review=value["review"],
            source_row=value["source_row"],
        )
        assert json.loads(gap)["representation"] == "index-only-gap"
        assert h.content_digest(raw) != h.content_digest(gap)
        assert h.content_digest(raw) == "sha256:" + sha(
            b"s4-historical-source/v1\0" + raw
        )


@pytest.mark.parametrize("which", ["report", "carrier", "review"])
def test_independently_held_digests_required(which):
    report, carrier = artifacts()
    if which == "carrier":
        kwargs = {"expected_carrier_sha256": "0" * 64}
    elif which == "report":
        kwargs = {"expected_report_sha256": "0" * 64}
    else:
        kwargs = {
            "review": {
                "manifest_sha256": "1" * 64,
                "source_report_sha256": "0" * 64,
                "mapping_revision": "fixture",
                "review_ref": "fixture-review",
            }
        }
    with pytest.raises(h.HistoricalSourceError):
        prepare(report, carrier, **kwargs)


@pytest.mark.parametrize(
    "mutation",
    [
        "cell",
        "schema",
        "position",
        "carrier-authority",
        "carrier-authored",
        "carrier-extra",
        "late-row",
        "row-extra",
        "snapshot",
        "raw-line",
    ],
)
def test_changed_carrier_refuses_even_with_new_carrier_digest(mutation):
    report, carrier = artifacts()
    entry = carrier["rows"][0]
    if mutation == "cell":
        entry["row_material"]["values"][0] = ["text", "changed"]
    elif mutation == "schema":
        entry["row_material"]["columns"].reverse()
        entry["row_material"]["values"].reverse()
    elif mutation == "position":
        entry["report_row"]["origin_seq"] = 2
    elif mutation == "carrier-authority":
        carrier["s4_authority_established"] = True
    elif mutation == "carrier-authored":
        carrier["raw_line_available"] = True
    elif mutation == "carrier-extra":
        carrier["authored_lines"] = []
    elif mutation == "late-row":
        carrier["rows"][1]["row_material"]["values"][0] = ["text", "changed-later"]
    elif mutation == "row-extra":
        entry["authored_event"] = {}
    elif mutation == "snapshot":
        carrier["snapshot_sha256"] = "3" * 64
    else:
        entry["report_row"]["raw_line_sha256"] = "4" * 64
    with pytest.raises(h.HistoricalSourceError):
        prepare(report, carrier)


@pytest.mark.parametrize(
    "kind",
    ["missing", "duplicate", "unordered", "bad-count", "wrong-domain", "wrong-version"],
)
def test_invalid_report_selection_refuses_even_if_carrier_matches(kind):
    report, carrier = artifacts()
    if kind == "missing":
        report["missing_count"] = 1
        report["missing_positions"] = [{"origin_stream_id": STREAM, "origin_seq": 3}]
    elif kind == "duplicate":
        report["covered_positions"][1] = copy.deepcopy(report["covered_positions"][0])
        carrier["rows"][1] = copy.deepcopy(carrier["rows"][0])
        report["historical_refusal_count"] = 0
    elif kind == "unordered":
        report["covered_positions"].reverse()
        carrier["rows"].reverse()
    elif kind == "bad-count":
        report["historical_refusal_count"] = 0
    elif kind == "wrong-domain":
        report["row_digest_domain"] = "unknown"
        carrier["row_digest_domain"] = "unknown"
    else:
        report["audit_schema_version"] = 3
        carrier["audit_schema_version"] = 3
    carrier["source_report_sha256"] = sha(report_bytes(report))
    with pytest.raises(h.HistoricalSourceError):
        prepare(report, carrier)


@pytest.mark.parametrize(
    "cell",
    [
        ["integer", "01"],
        ["integer", "9223372036854775808"],
        ["blob", "e30"],
        ["real", "1.5"],
        ["text", False],
        ["null", ""],
        ["unknown", "x"],
    ],
)
def test_unsupported_type_even_with_recomputed_source_row_digest(cell):
    report, carrier = artifacts()
    entry = carrier["rows"][0]
    entry["row_material"]["values"][0] = cell
    entry["report_row"]["index_row_sha256"] = sha(canonical(entry["row_material"]))
    report["covered_positions"][0] = copy.deepcopy(entry["report_row"])
    carrier["source_report_sha256"] = sha(report_bytes(report))
    with pytest.raises(h.HistoricalSourceError):
        prepare(report, carrier)


@pytest.mark.parametrize(
    "mutation", ["cell", "original-event", "authority", "provenance", "extra"]
)
def test_per_record_reverification_refuses_tampered_material(mutation):
    report, carrier = artifacts()
    value = json.loads(prepare(report, carrier)[0])
    if mutation == "cell":
        value["index_material"]["row_material"]["values"][0] = ["text", "changed"]
    elif mutation == "original-event":
        value["original_event"] = {}
    elif mutation == "authority":
        value["establishes_terminal_decision"] = True
    elif mutation == "provenance":
        value["index_material"]["source_material_sha256"] = "bad"
    else:
        value["extra"] = {}
    with pytest.raises(h.HistoricalSourceError):
        h.content_digest(canonical(value))


def test_duplicate_json_and_noncanonical_carrier_refuse():
    report, carrier = artifacts()
    duplicate = canonical(carrier).replace(
        b'{"audit_schema_version":4,',
        b'{"audit_schema_version":4,"audit_schema_version":4,',
        1,
    )
    assert duplicate != canonical(carrier)
    for raw in (duplicate, canonical(carrier) + b"\n"):
        with pytest.raises(h.HistoricalSourceError):
            prepare(report, carrier, carrier_raw=raw, expected_carrier_sha256=sha(raw))


def test_batch_and_row_bounds_do_not_return_partial_material(monkeypatch):
    report, carrier = artifacts()
    monkeypatch.setattr(m, "MAX_DESTINATION_BYTES", 100)
    with pytest.raises(h.HistoricalSourceError, match="bound"):
        prepare(report, carrier)
