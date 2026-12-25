"""Shard material and its independent comparison, on made-up records and no database."""

import base64
import json
import os
import subprocess
from collections import Counter
from itertools import pairwise

import pytest

from scripts import s4_shard_compare as compare_tool
from scripts import s4_shard_material as tool
from sprintctl.historical_source import HistoricalSourceError
from tests.test_historical_source import STREAM, encode, sha

LEGACY_REPO, MAIN_REPO = "fixture-legacy", "fixture-main"
CLASSES = {"current-valid": 5, "historical-incompatible": 1, "legacy-no-position": 3}
TARGET = {
    "target_repo_id": "fixture-target",
    "target_workspace_id": "fixture-workspace",
    "import_run_id": "run_" + "0" * 26,
    "import_run_principal_id": "fixture-operator",
    "importer_role": "fixture-importer",
    "expires_at": "2026-01-01T00:00:00Z",
}


def record(name, seq=None, *, session="fixture-session", cls="observation", digest=False):
    """A made-up event. Without a sequence it is a line from before the envelope."""
    payload = {
        "summary": f"é雪 {name}", "detail": None, "refs": [], "source": "fixture",
        "metadata": {"n": [False, None, 2]},
    }
    event = {
        "id": "ad:" + name * 26, "ts": "2026-01-01T00:00:00Z", "type": "fixture.event",
        "actor": "fixture", "created_at": "2026-01-01T00:00:01Z", **payload,
    }
    if seq is None:
        return event
    event |= {
        "event_id": event["id"], "schema_version": 1, "record_class": cls,
        "origin_stream_id": STREAM, "origin_seq": seq, "event_type": event["type"],
        "runtime_session_id": session, "occurred_at": event["ts"], "basis_revision": None,
        "correlation_id": None, "causation_id": None, "payload": payload,
        "payload_sha256": sha(encode(payload)),
    }
    if digest:
        basis = {key: event[key] for key in compare_tool.CENTRAL_V1}
        event["record_sha256"] = sha(encode(basis | {"producer_created_at": event["created_at"]}))
    return event


def shard(*events, ending=b"\n"):
    return b"".join(json.dumps(e, ensure_ascii=False).encode() + ending for e in events)


def files():
    """Positions 3 to 5 are missing; an index row survives for 3 only."""
    copied = record("8")
    return {
        MAIN_REPO: {
            "_artifacts/x/audit/events-1.ndjson": shard(
                record("1", 1, digest=True), record("2", 2, cls="decision")
            ),
            "_artifacts/x/audit/events-2.ndjson": shard(
                record("6", 6, session="", digest=True), record("7", 7), record("A", 8),
                record("B", 9), ending=b"\r\n",
            ),
            "_artifacts/x/audit/empty.ndjson": b"",
            "_artifacts/x/audit/index.db": b"not a shard",
            "_artifacts/x/audit-retired/events-1.ndjson": shard(record("1", 1)),
        },
        LEGACY_REPO: {
            "_artifacts/y/audit/events-1.ndjson": shard(copied, record("9")),
            "_artifacts/y/audit/events-2.ndjson": shard(copied),
        },
    }


INDEX_GAPS = [{
    "binding": {
        "stream_state": "index_only", "source_repo_id": MAIN_REPO, "snapshot_sha256": "6" * 64,
        "audit_schema_version": 4, "row_digest_domain": "auditctl-index-row/v1",
    },
    "source_row": {
        "origin_stream_id": STREAM, "origin_seq": 3, "event_id": "ad:" + "3" * 26,
        "index_row_sha256": "7" * 64, "validation": "valid-current", "validation_reason": None,
        "raw_line_available": False, "raw_line_sha256": None,
    },
}]


def commit(path, tree):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
    }

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(path), "-c", "user.name=f", "-c", "user.email=f@example.invalid",
             "-c", "core.autocrlf=false", *args],
            check=True, capture_output=True, env=env,
        ).stdout.decode().strip()

    path.mkdir()
    git("init", "-q")
    for name, data in tree.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_bytes(data)
    git("add", "-A")
    git("commit", "-q", "-m", "fixture")
    return git("rev-parse", "HEAD")


def write_report(directory, manifest_sha256):
    """The auditctl-source-diagnostics/v1 report, as auditctl 0.4.0 words it for these lines."""
    rows, positions, copies, seen = [], set(), 0, set()
    for source in json.loads((directory / "source-manifest.json").read_bytes())["sources"]:
        offset = 0
        for number, raw in enumerate((directory / source["path"]).read_bytes().splitlines(True), 1):
            event = json.loads(raw)
            empty = event.get("runtime_session_id") == ""
            rows.append({
                "source_id": source["source_id"], "line": number, "byte_offset": offset,
                "raw_line_sha256": sha(raw), "event_id": event["id"],
                "origin_stream_id": event.get("origin_stream_id"),
                "origin_seq": event.get("origin_seq"),
                "validation": "empty-runtime-session" if empty else "current-valid",
            })
            copies += event["id"] in seen
            seen.add(event["id"])
            positions |= {event["origin_seq"]} if "origin_seq" in event else set()
            offset += len(raw)
    ordered = [0, *sorted(positions)]
    report = {
        "schema_version": "auditctl-source-diagnostics/v1", "manifest_sha256": manifest_sha256,
        "line_count": len(rows), "exact_duplicate_copies": copies, "event_identity_conflicts": 0,
        "producer_tuple_conflicts": 0, "idempotency_key_conflicts": 0,
        "stream_gaps": [
            {"origin_stream_id": STREAM, "after": a, "before": b}
            for a, b in pairwise(ordered) if b != a + 1
        ],
        "records": rows,
    }
    (directory / "source-report.json").write_bytes(encode(report))


def rehearse(tmp_path, *, target=TARGET, tree=None, index_gaps=INDEX_GAPS):
    """Freeze, review and prepare made-up repositories."""
    sources = [
        (name, str(tmp_path / name), commit(tmp_path / name, content))
        for name, content in (tree or files()).items()
    ]
    out = tmp_path / "work"
    frozen = tool.freeze(sources, out, "auditctl-central-v1")
    write_report(out, frozen["source_manifest_sha256"])
    reviewed, summary = tool.review(out, frozen["source_manifest_sha256"], index_gaps)
    (out / "review.json").write_bytes(reviewed)
    materials, manifest, digest = tool.prepare(
        out, frozen["source_manifest_sha256"], sha(reviewed), target
    )
    return {
        "sources": sources, "directory": out, "frozen": frozen, "review": reviewed,
        "summary": summary, "materials": materials, "manifest": manifest, "digest": digest,
    }


@pytest.fixture
def made(tmp_path):
    return rehearse(tmp_path)


def stored_rows(materials, manifest_sha256):
    """The rows PostgreSQL would hold: a consistent chain over whatever bytes it was given."""
    rows, previous = [], None
    for ordinal, raw in enumerate(materials):
        value = json.loads(raw)
        src = value["source_row"]
        digest = "sha256:" + sha(b"s4-historical-source/v1\0" + raw)
        item_id = "historical:" + sha(f"{manifest_sha256}:{ordinal}".encode())
        entry = "sha256:" + sha(encode({
            "chain_prev_digest": previous, "chain_seq": ordinal, "digest": digest,
            "item_id": item_id,
        }))
        line = value["representation"] == "raw-line"
        rows.append({
            "ordinal": ordinal, "expected_digest": digest, "expected_event_id": src["event_id"],
            "receipt_digest": digest, "receipt_item_id": item_id, "entry_digest": entry,
            "receipt": {"content_digest": digest, "item_id": item_id, "entry_digest": entry,
                        **compare_tool.SAFE},
            "material_event_id": src["event_id"], "material_bytes": raw,
            "source_scope": value["binding"]["source_repo_id"],
            "origin_stream_id": src["origin_stream_id"], "origin_seq": src["origin_seq"],
            "integrity_domain": "auditctl-raw-line/v1" if line else "auditctl-index-row/v1",
            "integrity_sha256": src["raw_line_sha256" if line else "index_row_sha256"],
            "item_id": item_id, "chain_seq": ordinal, "chain_prev_digest": previous,
            "kind": "historical-source/v1", "ref": "historical-material:" + digest,
            "digest": digest, "claims": [],
        })
        previous = entry
    return rows


def compared(made, materials=None, strays=0):
    return compare_tool.compare(
        compare_tool.read_source(made["sources"], "auditctl-central-v1"),
        stored_rows(made["materials"] if materials is None else materials, made["digest"]),
        strays, review=made["review"], manifest_sha256=made["digest"],
    )


def test_every_line_has_one_class_and_gaps_are_reviewed(made):
    assert made["frozen"]["lines"] == made["summary"]["lines"] == sum(CLASSES.values())
    assert made["frozen"]["ndjson_files_outside_audit"] == 1
    assert made["summary"]["classes"] == CLASSES
    assert made["summary"]["missing_positions"] == 3
    assert json.loads(made["review"])["stream_gaps"] == [
        {"origin_stream_id": STREAM, "after": 2, "before": 6}
    ]
    values = [json.loads(raw) for raw in made["materials"]]
    assert {v["review"]["review_ref"] for v in values} == {"sha256:" + sha(made["review"])}
    lines = [v for v in values if v["representation"] == "raw-line"]
    # No renumbering and no filler: exactly the positions the source has.
    positions = [v["source_row"]["origin_seq"] for v in lines if v["source_row"]["origin_seq"]]
    assert positions == [1, 2, 6, 7, 8, 9]
    assert len(lines) == made["summary"]["lines"] and len(values) == len(lines) + 1
    assert not any(v["establishes_stream_completeness"] for v in values)


def test_line_without_position_keeps_bytes_and_location(made):
    legacy = [
        v for v in map(json.loads, made["materials"])
        if v["binding"]["source_repo_id"] == LEGACY_REPO
    ]
    tree = files()[LEGACY_REPO]
    pinned = {name: revision for name, _, revision in made["sources"]}
    assert len(legacy) == CLASSES["legacy-no-position"]
    for value in legacy:
        binding = value["binding"]
        lines = tree[binding["shard_path"]].splitlines(True)
        assert base64.b64decode(value["raw_line_base64"]) == lines[binding["line"] - 1]
        assert binding["git_commit"] == pinned[LEGACY_REPO]
        assert value["source_row"]["origin_stream_id"] is None
        assert value["source_row"]["origin_seq"] is None
        assert value["original_payload_digest"] == {"present": False, "sha256": None}
        assert value["original_record_digest"]["status"] == "absent"


def test_unbroken_import_matches_and_absent_digest_is_no_mismatch(made):
    result = compared(made)
    assert result["match"] and result["problems"] == {}
    assert result["source"] == result["database"]
    assert result["source"]["classes"] == CLASSES
    assert result["source"]["payload_digest"] == {"verified": 6, "absent": 3}
    assert result["source"]["record_digest"] == {
        "verified": 1, "unverifiable-domain": 1, "absent": 7,
    }
    assert result["exact_copies"] == 1 and result["index_gaps"] == 1
    assert (result["stream_gaps"], result["missing_positions"]) == (1, 3)


def test_output_never_holds_record_text(made):
    text = json.dumps(compared(made), ensure_ascii=False) + json.dumps(made["summary"])
    for hidden in ("雪", "fixture.event", "ad:", STREAM, "_artifacts", LEGACY_REPO):
        assert hidden not in text


def change_byte(materials):
    value = json.loads(materials[1])
    raw = base64.b64decode(value["raw_line_base64"]).replace(b'"fixture"', b'"fixturf"', 1)
    value["raw_line_base64"] = base64.b64encode(raw).decode()
    materials[1] = encode(value)


def change_byte_consistently(materials):
    """Everything that restates the line is changed with it; only Git still disagrees."""
    value = json.loads(materials[0])
    raw = base64.b64decode(value["raw_line_base64"]).replace(b'"fixture"', b'"fixturf"', 1)
    value["raw_line_base64"] = base64.b64encode(raw).decode()
    value["original_event"] = json.loads(raw)
    value["source_row"]["raw_line_sha256"] = sha(raw)
    materials[0] = encode(value)


def remove(materials):
    del materials[4]


def add(materials):
    value = json.loads(materials[0])
    value["binding"]["line"] = 99
    materials.append(encode(value))


def swap(materials):
    materials[3], materials[4] = materials[4], materials[3]


def swap_bytes(materials):
    """Each keeps its place and location, but holds the other's line."""
    first, second = json.loads(materials[3]), json.loads(materials[4])
    for key in ("raw_line_base64", "original_event"):
        first[key], second[key] = second[key], first[key]
    materials[3], materials[4] = encode(first), encode(second)


@pytest.mark.parametrize(
    "damage,expected",
    [
        (change_byte, "raw-line"),
        (change_byte_consistently, "raw-line"),
        (remove, "missing"),
        (add, "extra"),
        (swap, "order"),
        (swap_bytes, "raw-line"),
    ],
)
def test_comparison_fails_when_storage_differs(made, damage, expected):
    materials = list(made["materials"])
    damage(materials)
    result = compared(made, materials)
    assert not result["match"] and result["problems"][expected]


def test_comparison_fails_on_stray_unimported_and_other_review(made):
    assert compared(made, strays=1)["problems"] == {"extra": 1}
    rows = stored_rows(made["materials"], made["digest"])
    rows[-2]["receipt"] = None
    source = compare_tool.read_source(made["sources"], "auditctl-central-v1")
    args = {"review": made["review"], "manifest_sha256": made["digest"]}
    problems = compare_tool.compare(source, rows, 0, **args)["problems"]
    assert problems["not-imported"] == problems["missing"] == 1
    other = json.loads(made["review"]) | {"stream_gaps": []}
    args["review"] = encode(other)
    problems = compare_tool.compare(
        source, stored_rows(made["materials"], made["digest"]), 0, **args
    )["problems"]
    assert problems["gap-review"] and problems["review-binding"] == len(made["materials"])


def test_stored_digests_are_checked_against_their_own_domain():
    good = record("1", 1, digest=True)
    describe = compare_tool.describe
    assert describe(shard(good), "auditctl-central-v1")["record_status"] == "verified"
    assert describe(shard(good), "unknown")["record_status"] == "unknown-domain"
    assert describe(shard(good | {"actor": "x"}), "auditctl-central-v1")["record_status"] == "mismatch"
    bad = good | {"payload_sha256": "0" * 64}
    assert describe(shard(bad), "unknown")["payload_status"] == "mismatch"
    for raw in (b"{\n", b"[]\n", b'{"id":"a","id":"b"}\n', b'{"id":"a","payload":{}}\n'):
        assert describe(raw, "unknown")["class"] == "unsupported"


@pytest.mark.parametrize("change", ["event_identity_conflicts", "producer_tuple_conflicts"])
def test_prepare_refuses_conflicts(made, change):
    out = made["directory"]
    report = json.loads((out / "source-report.json").read_bytes())
    report[change] = 1
    (out / "source-report.json").write_bytes(encode(report))
    pin = made["frozen"]["source_manifest_sha256"]
    with pytest.raises(HistoricalSourceError, match="review does not match"):
        tool.prepare(out, pin, sha(made["review"]), TARGET)
    reviewed, _ = tool.review(out, pin, INDEX_GAPS)
    (out / "review.json").write_bytes(reviewed)
    with pytest.raises(HistoricalSourceError, match="conflicting"):
        tool.prepare(out, pin, sha(reviewed), TARGET)


def test_prepare_refuses_unsupported_line_and_changed_shard(made):
    out = made["directory"]
    report = json.loads((out / "source-report.json").read_bytes())
    report["records"][0]["validation"] = "current-validator-refused"
    (out / "source-report.json").write_bytes(encode(report))
    pin = made["frozen"]["source_manifest_sha256"]
    reviewed, summary = tool.review(out, pin, INDEX_GAPS)
    assert Counter(summary["classes"]).total() == made["frozen"]["lines"]
    assert summary["classes"]["unsupported"] == 1
    (out / "review.json").write_bytes(reviewed)
    with pytest.raises(HistoricalSourceError, match="supported class"):
        tool.prepare(out, pin, sha(reviewed), TARGET)
    with (out / "shards/00000.ndjson").open("ab") as handle:
        handle.write(b"{}\n")
    with pytest.raises(HistoricalSourceError, match="frozen shard changed"):
        tool.review(out, pin, INDEX_GAPS)


def test_index_gap_must_name_a_missing_position(made):
    present = [{**INDEX_GAPS[0], "source_row": INDEX_GAPS[0]["source_row"] | {"origin_seq": 7}}]
    pin = made["frozen"]["source_manifest_sha256"]
    for wrong in (present, INDEX_GAPS * 2):
        with pytest.raises(HistoricalSourceError, match="index gap"):
            tool.review(made["directory"], pin, wrong)


def test_command_line_repeats_the_same_result(made, tmp_path, capsys):
    out = tmp_path / "again"
    args = [arg for source in made["sources"] for arg in ("--source", *source)]
    assert tool.main(["freeze", *args, "--record-digest-domain", "auditctl-central-v1", str(out)]) == 0
    pin = json.loads(capsys.readouterr().out)["source_manifest_sha256"]
    assert pin == made["frozen"]["source_manifest_sha256"]
    write_report(out, pin)
    gaps, target = tmp_path / "gaps.json", tmp_path / "target.json"
    gaps.write_bytes(encode(INDEX_GAPS))
    target.write_bytes(encode(TARGET))
    pinned = ["--source-manifest-sha256", pin]
    assert tool.main(["review", *pinned, "--index-gaps", str(gaps), str(out)]) == 0
    review_sha256 = json.loads(capsys.readouterr().out)["review_sha256"]
    prepare = ["prepare", *pinned, "--target", str(target), "--review-sha256"]
    assert tool.main([*prepare, review_sha256, str(out)]) == 0
    assert json.loads(capsys.readouterr().out)["import_manifest_sha256"] == made["digest"]
    assert (out / "materials.jsonl").read_bytes().split(b"\n")[:-1] == made["materials"]
    assert (out / "materials.jsonl").stat().st_mode & 0o77 == 0
    assert tool.main([*prepare, "0" * 64, str(out)]) == 1
    assert capsys.readouterr().err == "refused: review digest mismatch\n"
