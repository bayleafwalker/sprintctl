"""Synthetic S4 source material checks; no importer/runtime authority."""

import base64
import hashlib
import json

import pytest

from sprintctl import historical_source as s

EVENT = "ad:" + "A" * 26
STREAM = "b37cddf2-8c61-46ad-a89b-f2ac878fe342"
REVIEW = {
    "manifest_sha256": "1" * 64,
    "source_report_sha256": "2" * 64,
    "mapping_revision": "fixture/v1",
    "review_ref": "fixture:review",
}
COMMITTED = {
    "stream_state": "committed_shard",
    "source_repo_id": "fixture-repo",
    "source_id": "fixture-shard",
    "source_sha256": "3" * 64,
    "line": 1,
    "byte_offset": 0,
    "shard_path": "audit/events.ndjson",
    "git_commit": "4" * 40,
    "git_blob": "5" * 40,
}
INDEX = {
    "stream_state": "index_only",
    "source_repo_id": "fixture-repo",
    "snapshot_sha256": "6" * 64,
    "audit_schema_version": 4,
    "row_digest_domain": "auditctl-index-row/v1",
}


def encode(x):
    return json.dumps(
        x, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def sha(x):
    return hashlib.sha256(x).hexdigest()


def event(*, cls="observation", session="fixture-session", digest=True):
    payload = {
        "summary": "é雪",
        "detail": None,
        "refs": [],
        "source": "fixture",
        "metadata": {"nested": [False, None, 2], "runtime_session_id": session},
    }
    basis = {
        "origin_stream_id": STREAM,
        "origin_seq": 1,
        "event_id": EVENT,
        "schema_version": 1,
        "record_class": cls,
        "event_type": "fixture.event",
        "actor": "fixture",
        "runtime_session_id": session,
        "occurred_at": "2026-01-01T00:00:00Z",
        "basis_revision": None,
        "correlation_id": None,
        "causation_id": None,
        "payload": payload,
        "payload_sha256": sha(encode(payload)),
        "producer_created_at": "2026-01-01T00:00:01Z",
    }
    # Source bytes use created_at; central digest uses producer_created_at.
    original = {
        **basis,
        **payload,
        "id": EVENT,
        "type": basis["event_type"],
        "ts": basis["occurred_at"],
        "created_at": basis["producer_created_at"],
    }
    del original["producer_created_at"]
    if digest:
        original["record_sha256"] = sha(encode(basis))
    return original


def raw_line(value):
    return (
        json.dumps(value, ensure_ascii=False, separators=(", ", ": ")).encode()
        + b"\r\n"
    )


def row(raw, value, **kwargs):
    return {
        "raw_line_sha256": sha(raw),
        "source_id": COMMITTED["source_id"],
        "line": 1,
        "byte_offset": 0,
        "event_id": value["id"],
        "origin_stream_id": value.get("origin_stream_id"),
        "origin_seq": value.get("origin_seq"),
        "validation": "current-valid",
        **kwargs,
    }


def prepare(value, **kwargs):
    raw = raw_line(value)
    args = {
        "raw": raw,
        "binding": COMMITTED,
        "review": REVIEW,
        "source_row": row(raw, value),
        "record_digest_domain": "auditctl-central-v1",
        **kwargs,
    }
    return s.prepare_raw_line(**args)


@pytest.mark.parametrize("cls", ["observation", "decision"])
def test_exact_original_bytes_digests_and_class(cls):
    original = event(cls=cls)
    material = prepare(original)
    obj = json.loads(material)
    assert obj["original_event"] == original
    assert base64.b64decode(obj["raw_line_base64"]) == raw_line(original)
    assert obj["original_record_class"] == {"present": True, "value": cls}
    assert obj["original_payload_digest"] == {
        "present": True,
        "sha256": original["payload_sha256"],
    }
    assert obj["original_record_digest"] == {
        "present": True,
        "sha256": original["record_sha256"],
        "status": "verified",
        "domain": "auditctl-central-v1",
    }
    assert (
        not obj["establishes_execution_fact"]
        and not obj["establishes_terminal_decision"]
        and not obj["establishes_stream_completeness"]
    )
    assert s.content_digest(material) == "sha256:" + sha(
        b"s4-historical-source/v1\0" + material
    )


def test_legacy_original_absence_is_not_created():
    original = {
        "id": EVENT,
        "ts": "2026-01-01T00:00:00Z",
        "type": "fixture",
        "metadata": {"message": "é"},
    }
    data = json.loads(prepare(original))
    assert data["original_event"] == original
    assert data["original_payload_digest"] == {"present": False, "sha256": None}
    assert data["original_record_digest"]["status"] == "absent"
    assert data["original_record_class"] == {"present": False, "value": None}
    assert data["source_row"]["origin_seq"] is None


def test_historical_empty_session_remains_exact_and_central_unverifiable():
    original = event(session="")
    raw = raw_line(original)
    data = json.loads(
        s.prepare_raw_line(
            raw=raw,
            binding=COMMITTED,
            review=REVIEW,
            source_row=row(raw, original, validation="empty-runtime-session"),
            record_digest_domain="auditctl-central-v1",
        )
    )
    assert data["historical_validation"] == "historical-rejected-current"
    assert data["original_event"]["runtime_session_id"] == ""
    assert base64.b64decode(data["raw_line_base64"]) == raw
    assert data["original_record_digest"]["sha256"] == original["record_sha256"]
    assert data["original_record_digest"]["status"] == "unverifiable-domain"
    with pytest.raises(s.HistoricalSourceError):
        prepare(original)


def test_record_unknown_domain_not_overwritten():
    original = event()
    data = json.loads(prepare(original, record_digest_domain="unknown"))
    assert data["original_record_digest"]["status"] == "unknown-domain"
    assert data["original_record_digest"]["sha256"] == original["record_sha256"]


def test_tail_provenance_distinct_and_no_fabricated_git():
    tail = {
        k: v
        for k, v in COMMITTED.items()
        if k not in {"git_blob", "git_commit", "shard_path"}
    }
    tail.update(
        stream_state="uncommitted_tail",
        capture_host="fixture-host",
        source_path="/fixture/audit.ndjson",
        reviewing_operator="fixture-reviewer",
    )
    data = json.loads(prepare(event(), binding=tail))
    assert data["binding"] == tail
    assert "git_commit" not in data["binding"]
    with pytest.raises(s.HistoricalSourceError):
        prepare(event(), binding={**tail, "git_commit": "7" * 40})


@pytest.mark.parametrize(
    "field,value",
    [
        ("payload_sha256", "9" * 64),
        ("record_sha256", "9" * 64),
        ("record_class", "accepted"),
        ("origin_seq", True),
        ("event_id", "ad:" + "B" * 26),
        ("record_class", []),
        ("payload_sha256", None),
    ],
)
def test_malformed_or_conflicting_original_fields_refuse(field, value):
    original = event()
    original[field] = value
    with pytest.raises(s.HistoricalSourceError):
        prepare(original)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda r: r.update(raw_line_sha256="0" * 64),
        lambda r: r.update(line=2),
        lambda r: r.update(origin_seq=True),
        lambda r: r.update(validation="current-validator-refused"),
        lambda r: r.update(event_id="ad:" + "B" * 26),
    ],
)
def test_reviewed_row_mismatch_refuses(mutator):
    original = event()
    raw = raw_line(original)
    source_row = row(raw, original)
    mutator(source_row)
    with pytest.raises(s.HistoricalSourceError):
        prepare(original, source_row=source_row)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"id":"x","id":"y"}\n',
        b'{"value":NaN}\n',
        b'{"value":1e999}\n',
        b"[]\n",
        b'{"value":1}',
        b'{"value":1}\n{}\n',
        b'{"value":1}\r{}\n',
        b"\xff\n",
    ],
)
def test_bad_original_line_fails_closed(raw):
    source_row = row(raw, event())
    with pytest.raises(s.HistoricalSourceError):
        s.prepare_raw_line(
            raw=raw,
            binding=COMMITTED,
            review=REVIEW,
            source_row=source_row,
            record_digest_domain="unknown",
        )


def index_row(**kw):
    return {
        "origin_stream_id": STREAM,
        "origin_seq": 1,
        "event_id": EVENT,
        "index_row_sha256": "7" * 64,
        "validation": "valid-current",
        "validation_reason": None,
        "raw_line_available": False,
        "raw_line_sha256": None,
        **kw,
    }


@pytest.mark.parametrize(
    "source_row",
    [
        index_row(),
        index_row(
            validation="historical-rejected-current",
            validation_reason="empty-runtime-session-id",
        ),
    ],
)
def test_index_only_snapshot_reference_cannot_manufacture_authored_material(source_row):
    material = s.prepare_index_gap(binding=INDEX, review=REVIEW, source_row=source_row)
    value = json.loads(material)
    assert value["representation"] == "index-only-gap"
    assert value["binding"] == INDEX and value["source_row"] == source_row
    for key in (
        "original_event",
        "raw_line_base64",
        "original_payload_digest",
        "original_record_digest",
        "original_record_class",
    ):
        assert value[key] is None
    assert (
        not value["establishes_stream_completeness"]
        and not value["establishes_terminal_decision"]
    )
    assert s.content_digest(material).startswith("sha256:")


@pytest.mark.parametrize(
    "row",
    [
        index_row(raw_line_available=True),
        index_row(raw_line_sha256="8" * 64),
        index_row(validation_reason="current-validator-refused"),
        index_row(index_row_sha256="bad"),
        index_row(origin_seq=True),
    ],
)
def test_index_gap_forbids_fabricated_line_and_invalid_identity(row):
    with pytest.raises(s.HistoricalSourceError):
        s.prepare_index_gap(binding=INDEX, review=REVIEW, source_row=row)


@pytest.mark.parametrize(
    "mutation",
    [
        "original_event",
        "raw_line_base64",
        "establishes_execution_fact",
        "original_payload_digest",
        "extra_field",
    ],
)
def test_modified_material_reverification_refuses(mutation):
    data = json.loads(prepare(event()))
    data[mutation] = True
    with pytest.raises(s.HistoricalSourceError):
        s.content_digest(encode(data))


def test_provenance_and_mapping_revisions_bind_distinct_content():
    base = prepare(event())
    another = prepare(event(), review={**REVIEW, "mapping_revision": "fixture/v2"})
    changed = prepare(event(), binding={**COMMITTED, "git_blob": "8" * 40})
    assert len({s.content_digest(x) for x in (base, another, changed)}) == 3


def test_original_stream_class_never_inferred():
    original = event()
    assert json.loads(prepare(original))["original_stream_class"] == {
        "present": False,
        "value": None,
    }
    original["resolved_context"] = {
        "repo_id": "fixture",
        "repo_root": "/fixture",
        "artifacts_root": "/fixture/artifacts",
        "published_from": "/fixture",
        "resolution_source": "fixture",
        "stream_class": "fixture",
    }
    assert json.loads(prepare(original))["original_stream_class"] == {
        "present": True,
        "value": "fixture",
    }
    original["resolved_context"]["stream_class"] = "arbitrary"
    with pytest.raises(s.HistoricalSourceError):
        prepare(original)
