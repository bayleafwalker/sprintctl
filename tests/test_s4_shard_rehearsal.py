"""Shard material and its independent comparison, on made-up records and no database."""

import base64
import copy
import json
import os
import subprocess
from collections import Counter
from datetime import UTC, datetime
from itertools import pairwise

import pytest

from scripts import s4_shard_compare as compare_tool
from scripts import s4_shard_material as tool
from sprintctl import historical_import_schema
from sprintctl.historical_source import HistoricalSourceError
from tests.test_historical_source import STREAM, encode, sha
from tests.test_index_source_material import artifacts, report_bytes, row

LEGACY_REPO, MAIN_REPO = "fixture-legacy", "fixture-main"
CLASSES = {"current-valid": 5, "historical-incompatible": 1, "legacy-no-position": 3}
TARGET = {
    "target_repo_id": "fixture-target",
    "target_workspace_id": "fixture-workspace",
    "import_run_id": "run_" + "0" * 26,
    "import_run_principal_id": "fixture-operator",
    "importer_role": "fixture-importer",
    "expires_at": "2026-01-02T00:00:00.000000Z",
}
DOMAIN = "auditctl-central-v1"
OWNER = "fixture-owner"


def record(name, seq=None, *, session="fixture-session", cls="observation", digest=False, **more):
    """A made-up event. Without a sequence it is a line from before the envelope."""
    payload = {
        "summary": f"é雪 {name}", "detail": None, "refs": [], "source": "fixture",
        "metadata": {"n": [False, None, 2]},
    }
    event = {
        "id": "ad:" + name * 26, "ts": "2026-01-01T00:00:00Z", "type": "fixture.event",
        "actor": "fixture", "created_at": "2026-01-01T00:00:01Z", **payload, **more,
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
    """Positions 3 to 5 are missing; index rows survive for 3 and 4 only."""
    copied = record("8")
    return {
        MAIN_REPO: {
            "_artifacts/x/audit/events-1.ndjson": shard(
                record("1", 1, digest=True), record("2", 2, cls="decision")
            ),
            "_artifacts/x/audit/events-2.ndjson": shard(
                record("6", 6, session="", digest=True), record("7", 7, idempotency_key="fixture-key"),
                record("A", 8, resolved_context={"stream_class": "fixture"}),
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


FIRST = "sources/00000000-0000-4000-8000-000000000000"
SECOND = "sources/11111111-1111-4111-8111-111111111111"
STORE = "a" * 64


def archive():
    """The files above as an archive keeps them: from two hosts, with shorter and equal copies."""
    main, legacy = files()[MAIN_REPO], files()[LEGACY_REPO]
    one, two = (main[f"_artifacts/x/audit/events-{n}.ndjson"] for n in (1, 2))
    here, there = f"{FIRST}/{STORE}", f"{SECOND}/{STORE}"
    return {
        "archive-format.json": b"{}",
        f"{here}/checkout/_artifacts/{MAIN_REPO}/audit/events-1.ndjson": one,
        f"{here}/checkout/_artifacts/{MAIN_REPO}/audit/events-2.ndjson":
            b"".join(two.splitlines(True)[:2]),
        f"{here}/checkout-copy/_artifacts/{MAIN_REPO}/audit/events-1.ndjson":
            b"".join(one.splitlines(True)[:1]),
        f"{there}/_artifacts/{MAIN_REPO}/audit/events-1.ndjson": one,
        f"{there}/_artifacts/{MAIN_REPO}/audit/events-2.ndjson": two,
        f"{there}/_artifacts/{MAIN_REPO}/audit/empty.ndjson": b"",
        **{f"{here}/{path.replace('/y/', f'/{LEGACY_REPO}/')}": data
           for path, data in legacy.items()},
    }


def index_files(*rows):
    """An auditctl preflight report and the typed rows made from it."""
    entries = list(rows) or [
        row(4, 3, "ad:" + "C" * 26), row(4, 4, "ad:" + "D" * 26, rejected=True),
    ]
    report, carrier = artifacts()
    report |= {
        "requested_count": len(entries), "covered_count": len(entries),
        "historical_refusal_count": sum(
            entry["report_row"]["validation"] != "valid-current" for entry in entries
        ),
        "covered_positions": [entry["report_row"] for entry in entries],
    }
    raw = report_bytes(report)
    return MAIN_REPO, raw, encode(carrier | {"source_report_sha256": sha(raw), "rows": entries})


def commit(path, tree, message):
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
    git("commit", "-q", "-m", message)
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


def rehearse(tmp_path, *, target=TARGET, message="fixture", owner=None):
    """Freeze, review and prepare made-up repositories, or one owning name of an archive."""
    if owner is None:
        sources = [
            (name, str(tmp_path / name), commit(tmp_path / name, content, message))
            for name, content in files().items()
        ]
    else:
        sources = [(owner, str(tmp_path / "archive"), commit(tmp_path / "archive", archive(), message))]
    out = tmp_path / "work"
    frozen = tool.freeze(sources, out, DOMAIN, archive=owner is not None)
    write_report(out, frozen["source_manifest_sha256"])
    index = [] if owner == LEGACY_REPO else [index_files()]
    reviewed, summary = tool.review(out, frozen["source_manifest_sha256"], index)
    tool.keep_index(out, index)
    (out / "review.json").write_bytes(reviewed)
    materials, manifest, digest = tool.prepare(
        out, frozen["source_manifest_sha256"], sha(reviewed), target
    )
    return {
        "sources": sources, "archive": owner is not None, "index": index, "target": target, "directory": out, "frozen": frozen, "review": reviewed,
        "summary": summary, "materials": materials, "manifest": manifest, "digest": digest,
    }


@pytest.fixture
def made(tmp_path):
    return rehearse(tmp_path)


NOW = datetime(2026, 1, 1, 12, tzinfo=UTC)


def stored_tables(made, materials=None):
    """What the SQL import writes, restated from its DDL over the importer's own material."""
    pin, target = made["digest"], made["target"]
    basis = json.loads(made["manifest"])
    where = {"repo_id": target["target_repo_id"], "run_id": target["import_run_id"]}
    text = NOW.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    tables, previous = {name: [] for name in compare_tool.TABLES}, None
    for ordinal, raw in enumerate(made["materials"] if materials is None else materials):
        value = json.loads(raw)
        src, line = value["source_row"], value["representation"] == "raw-line"
        digest = "sha256:" + sha(b"s4-historical-source/v1\0" + raw)
        item = "historical:" + sha(f"{pin}:{ordinal}".encode())
        entry = "sha256:" + sha(encode({
            "chain_prev_digest": previous, "chain_seq": ordinal, "digest": digest, "item_id": item,
        }))
        tables["historical_expected"].append({
            "manifest_sha256": pin, "ordinal": ordinal, "content_digest": digest,
            "event_id": src["event_id"],
        })
        if src["event_id"] not in {r["event_id"] for r in tables["historical_identity"]}:
            tables["historical_identity"].append({
                "event_id": src["event_id"], "repo_id": where["repo_id"],
                "workspace_id": target["target_workspace_id"],
                "source_scope": value["binding"]["source_repo_id"],
                "origin_stream_id": src["origin_stream_id"], "origin_seq": src["origin_seq"],
                "source_idempotency_key": (value["original_event"] or {}).get("idempotency_key"),
                "integrity_domain": "auditctl-raw-line/v1" if line else "auditctl-index-row/v1",
                "integrity_sha256": src["raw_line_sha256" if line else "index_row_sha256"],
            })
        tables["historical_material"].append(
            {"content_digest": digest, "event_id": src["event_id"], "material_bytes": raw}
        )
        tables["historical_receipt"].append({
            "manifest_sha256": pin, "ordinal": ordinal, "content_digest": digest, **where,
            "item_id": item, "entry_digest": entry,
            "receipt": {
                "schema_version": "s4-historical-import-receipt/v1", "manifest_sha256": pin,
                "ordinal": ordinal, "content_digest": digest, "item_id": item,
                "chain_seq": ordinal, "entry_digest": entry, "recorded_at": text,
                "establishes_execution_fact": False, "establishes_terminal_decision": False,
                "establishes_stream_completeness": False,
            },
        })
        tables["evidence_item"].append({
            **where, "item_id": item, "idempotency_key": item, "request_digest": digest[7:],
            "chain_seq": ordinal, "chain_prev_digest": previous, "kind": "historical-source/v1",
            "ref": "historical-material:" + digest, "digest": digest,
            "collector": "historical-import",
            "validity": {"basis": "indefinite", "valid_from": text, "valid_until": None,
                         "component_digests": {}},
            "claims": [],
            "provenance": {"historical_source": True, "manifest_sha256": pin, "ordinal": ordinal},
            "created_at": NOW,
        })
        previous = entry
    tables["historical_manifest"].append({
        "manifest_sha256": pin, "manifest_bytes": made["manifest"], **where,
        "workspace_id": target["target_workspace_id"], "importer_role": target["importer_role"],
        "approved_by": OWNER, "item_count": len(basis["entries"]),
        "approved_at": NOW, "expires_at": datetime(2026, 1, 2, tzinfo=UTC),
        **{key: basis[key] for key in (
            "source_manifest_sha256", "mapping_revision", "importer_build_sha256", "review_ref",
        )},
    })
    return tables


def comparer(made, *, target=None, review=None):
    """Read the source once; then compare it with any stored tables."""
    source = compare_tool.read_source(made["sources"], DOMAIN, made["archive"])
    index = compare_tool.read_index(made["index"])
    return lambda tables: compare_tool.compare(
        source, index, lambda events: tables, review=review or made["review"],
        target=target or made["target"], approved_by=OWNER, manifest_sha256=made["digest"],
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
    assert len(lines) == made["summary"]["lines"] and len(values) == len(lines) + 2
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


def test_surviving_index_row_keeps_every_typed_value(made):
    kept = [
        v for v in map(json.loads, made["materials"]) if v["representation"] != "raw-line"
    ]
    rows = json.loads(made["index"][0][2])["rows"]
    assert [v["index_material"]["row_material"] for v in kept] == [r["row_material"] for r in rows]
    assert [v["source_row"]["origin_seq"] for v in kept] == [3, 4]
    # Typed values, but still no authored bytes, so the positions still count as missing.
    assert all(v["original_event"] is None and v["raw_line_base64"] is None for v in kept)
    assert made["summary"]["index_rows"] == 2 and made["summary"]["missing_positions"] == 3


def test_unbroken_import_matches_and_absent_digest_is_no_mismatch(made):
    result = comparer(made)(stored_tables(made))
    assert result["match"], result["problems"]
    assert result["classes"] == CLASSES and result["lines"] == 9
    assert result["payload_digest"] == {"verified": 6, "absent": 3}
    assert result["record_digest"] == {"verified": 1, "unverifiable-domain": 1, "absent": 7}
    assert result["exact_copies"] == 1 and result["index_rows"] == 2
    assert (result["stream_gaps"], result["missing_positions"]) == (1, 3)
    assert result["target"] == TARGET | {"approved_by": OWNER}
    assert len(set(result["materials_sha256"].values())) == 1


def test_output_never_holds_record_text(made):
    damaged = [encode(json.loads(raw) | {"雪 ad:": 1}) for raw in made["materials"]]
    text = json.dumps(
        [comparer(made)(stored_tables(made)), comparer(made)(stored_tables(made, damaged)),
         made["summary"]["classes"]], ensure_ascii=False,
    )
    for hidden in ("雪", "fixture.event", "ad:", STREAM, "_artifacts", LEGACY_REPO):
        assert hidden not in text


def altered(value):
    """The same kind of value, but another one."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1000
    if isinstance(value, str):
        return value + "x"
    if isinstance(value, bytes):
        return value + b" "
    if isinstance(value, datetime):
        return value.replace(year=value.year + 1)
    return {"x": 1} if value is None else [*value, 1]


def variants(value, path=()):
    """Every leaf changed, every field removed and one added, each on its own copy."""
    if isinstance(value, dict):
        yield (*path, "+"), value | {"added": 1}
        for key in value:
            yield (*path, "-" + key), {k: v for k, v in value.items() if k != key}
            for name, changed in variants(value[key], (*path, key)):
                yield name, value | {key: changed}
    else:
        yield path, altered(value)


def test_every_column_of_every_written_table_is_compared(made):
    check, clean = comparer(made), stored_tables(made)
    assert check(clean)["match"]
    tried = 0
    for name, rows in clean.items():
        for position in {0, len(rows) - 1}:
            for path, changed in variants(rows[position]):
                damaged = {**clean, name: [*rows[:position], changed, *rows[position + 1:]]}
                if path in (("-" + key,) for key in compare_tool.TABLES[name][0]):
                    continue  # PostgreSQL has no row without its key
                assert not check(damaged)["match"], (name, path)
                tried += 1
        assert not check({**clean, name: rows[1:]})["match"], name
        assert not check({**clean, name: [*rows, rows[-1] | {
            key: altered(rows[-1][key]) for key in compare_tool.TABLES[name][0]
        }]})["match"], name
    assert tried > 150


def test_every_field_of_the_material_is_compared_even_when_all_digests_follow(made):
    """The damaged material is stored with matching digests, receipt and chain."""
    check, tried = comparer(made), 0
    for position in (0, 3, 5, 6, 7, len(made["materials"]) - 1):
        for path, changed in variants(json.loads(made["materials"][position])):
            materials = list(made["materials"])
            materials[position] = encode(changed)
            tables = stored_tables(made)
            try:
                tables = stored_tables(made, materials)
            except (KeyError, TypeError):
                tables["historical_material"][position]["material_bytes"] = encode(changed)
            assert not check(tables)["match"], path
            tried += 1
    assert tried > 400


def test_every_field_of_the_review_is_compared(made):
    for path, changed in variants(json.loads(made["review"])):
        if path == ("-source_report_sha256",):
            continue  # stops with an error, below
        assert not comparer(made, review=encode(changed))(stored_tables(made))["match"], path
    with pytest.raises(KeyError):
        comparer(made, review=b"{}")(stored_tables(made))


def test_every_field_of_the_target_is_compared(made):
    for key, value in TARGET.items():
        value = "2026-01-03T00:00:00Z" if key == "expires_at" else value + "x"
        result = comparer(made, target=TARGET | {key: value})(stored_tables(made))
        assert not result["match"] and result["target"][key] == value


def test_only_the_named_clock_values_are_free_and_only_in_order(made):
    """Everything else is derived, so this list must not grow unnoticed."""
    assert set(compare_tool.NOT_DERIVED) == {
        "historical_manifest.approved_at", "historical_receipt.receipt.recorded_at",
        "evidence_item.created_at",
    }
    check, tables = comparer(made), stored_tables(made)
    earlier = NOW.replace(hour=1)
    tables["historical_manifest"][0]["approved_at"] = earlier
    tables["evidence_item"][0]["created_at"] = earlier
    assert check(tables)["match"]
    tables["historical_manifest"][0]["approved_at"] = NOW.replace(hour=13)
    assert not check(tables)["match"]


def test_every_table_of_the_storage_is_compared_or_named():
    """A new table fails here until someone decides whether an import writes it."""
    installed, written_at_closure = {"import_policy"}, {"historical_manifest_close"}
    assert set(historical_import_schema.TABLES) - installed - written_at_closure == (
        set(compare_tool.TABLES) - {"evidence_item"}
    )


def test_source_with_changed_missing_extra_or_swapped_record(made):
    def problems(change):
        materials = list(made["materials"])
        change(materials)
        return comparer(made)(stored_tables(made, materials))["problems"]

    def swap(materials):
        materials[3], materials[4] = materials[4], materials[3]

    def add(materials):
        value = json.loads(materials[0])
        value["binding"]["line"] = 99
        materials.append(encode(value))

    def byte(materials):
        materials[3] = materials[3].replace(b'"fixture"', b'"fixturf"', 1)

    assert problems(lambda materials: None) == {}
    assert problems(byte)["historical_material: missing row"] == 1
    assert problems(lambda materials: materials.pop(4))["historical_receipt: missing row"] == 1
    assert problems(add)["historical_receipt: extra row"] == 1
    assert problems(swap)["historical_receipt.content_digest"] == 2


def test_stored_digests_are_checked_against_their_own_domain():
    good = record("1", 1, digest=True)
    describe = compare_tool.describe
    for key in (["a"], 5, None, " "):
        assert describe(shard(good | {"idempotency_key": key}), "unknown")["class"] == "unsupported"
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
    reviewed, _ = tool.review(out, pin, made["index"])
    (out / "review.json").write_bytes(reviewed)
    with pytest.raises(HistoricalSourceError, match="conflicting"):
        tool.prepare(out, pin, sha(reviewed), TARGET)


def test_prepare_refuses_unsupported_line_and_changed_shard(made):
    out = made["directory"]
    report = json.loads((out / "source-report.json").read_bytes())
    report["records"][0]["validation"] = "current-validator-refused"
    (out / "source-report.json").write_bytes(encode(report))
    pin = made["frozen"]["source_manifest_sha256"]
    reviewed, summary = tool.review(out, pin, made["index"])
    assert Counter(summary["classes"]).total() == made["frozen"]["lines"]
    assert summary["classes"]["unsupported"] == 1
    (out / "review.json").write_bytes(reviewed)
    with pytest.raises(HistoricalSourceError, match="supported class"):
        tool.prepare(out, pin, sha(reviewed), TARGET)
    with (out / "shards/00000.ndjson").open("ab") as handle:
        handle.write(b"{}\n")
    with pytest.raises(HistoricalSourceError, match="frozen shard changed"):
        tool.review(out, pin, made["index"])


def test_line_with_unusable_idempotency_key_is_unsupported():
    raw = shard(record("1", 1, idempotency_key=["a"]))
    row_ = {"event_id": "ad:" + "1" * 26, "origin_stream_id": STREAM, "validation": "current-valid"}
    assert tool._class(raw, row_) == "unsupported"


def test_index_row_must_name_a_missing_position_and_match_its_report(made):
    pin, name = made["frozen"]["source_manifest_sha256"], "ad:" + "C" * 26
    for wrong in ([index_files(row(4, 7, name))], made["index"] * 2):
        with pytest.raises(HistoricalSourceError, match="index row"):
            tool.review(made["directory"], pin, wrong)
    repo_id, report, carrier = made["index"][0]
    value = json.loads(carrier)
    changed = copy.deepcopy(value)
    changed["rows"][0]["row_material"]["values"][0] = ["text", "other"]
    with pytest.raises(HistoricalSourceError):
        tool.review(made["directory"], pin, [(repo_id, report, encode(changed))])
    assert not compare_tool.read_index([(repo_id, report, encode(changed))])[0]["sound"]


def test_command_line_repeats_the_same_result(made, tmp_path, capsys):
    out = tmp_path / "again"
    args = [arg for source in made["sources"] for arg in ("--source", *source)]
    assert tool.main(["freeze", *args, "--record-digest-domain", DOMAIN, str(out)]) == 0
    pin = json.loads(capsys.readouterr().out)["source_manifest_sha256"]
    assert pin == made["frozen"]["source_manifest_sha256"]
    write_report(out, pin)
    repo_id, *artifacts_ = made["index"][0]
    paths = [tmp_path / "report.json", tmp_path / "material.json"]
    for path, data in zip(paths, artifacts_, strict=True):
        path.write_bytes(data)
    target = tmp_path / "target.json"
    target.write_bytes(encode(TARGET))
    pinned = ["--source-manifest-sha256", pin]
    assert tool.main(["review", *pinned, "--index", repo_id, *map(str, paths), str(out)]) == 0
    review_sha256 = json.loads(capsys.readouterr().out)["review_sha256"]
    prepare = ["prepare", *pinned, "--target", str(target), "--review-sha256"]
    assert tool.main([*prepare, review_sha256, str(out)]) == 0
    assert json.loads(capsys.readouterr().out)["import_manifest_sha256"] == made["digest"]
    assert (out / "materials.jsonl").read_bytes().split(b"\n")[:-1] == made["materials"]
    assert (out / "materials.jsonl").stat().st_mode & 0o77 == 0
    assert tool.main([*prepare, "0" * 64, str(out)]) == 1
    assert capsys.readouterr().err == "refused: review digest mismatch\n"


def lines_of(made):
    raw = [json.loads(m)["raw_line_base64"] for m in made["materials"]]
    return Counter(base64.b64decode(line) for line in raw if line is not None)


def test_archive_gives_every_line_of_one_name_once(tmp_path):
    distinct = {
        name: {line for path, data in content.items() if tool.SHARD.fullmatch(path)
               for line in data.splitlines(True)}
        for name, content in files().items()
    }
    for name, taken, copies in ((MAIN_REPO, 2, 4), (LEGACY_REPO, 1, 1)):
        (tmp_path / name).mkdir()
        made = rehearse(tmp_path / name, owner=name)
        assert lines_of(made) == Counter(distinct[name])
        assert made["frozen"]["files"] == taken
        assert made["frozen"]["archive_files_without_new_lines"] == copies
        assert made["summary"]["exact_duplicate_copies"] == 0
        for source in json.loads((made["directory"] / "source-manifest.json").read_bytes())["sources"]:
            assert source["source_repo_id"] == name
            assert source["source_id"].startswith(f"{name}@{made['sources'][0][2]}:sources/")
        result = comparer(made)(stored_tables(made))
        assert result["match"], result["problems"]


def test_archive_comparison_fails_on_a_lost_line_and_on_another_name(tmp_path):
    made = rehearse(tmp_path, owner=MAIN_REPO)
    tables = stored_tables(made)
    lost = copy.deepcopy(tables)
    lost["historical_material"].pop(0)
    assert not comparer(made)(lost)["match"]
    [(_, git_dir, pinned)] = made["sources"]
    other = made | {"sources": [(LEGACY_REPO, git_dir, pinned)]}
    assert not comparer(other)(tables)["match"]


def archive_of(tmp_path, content):
    prefix = f"{FIRST}/{STORE}"
    return str(tmp_path / "a"), commit(
        tmp_path / "a", {f"{prefix}/{path}": data for path, data in content.items()}, "fixture"
    )


def test_archive_refuses_what_it_cannot_take_whole(tmp_path):
    a, b, c = (record(name, seq) for name, seq in (("1", 1), ("2", 2), ("3", 3)))
    where = archive_of(tmp_path, {
        "x/_artifacts/fixture-part/audit/1.ndjson": shard(a, b),
        "y/_artifacts/fixture-part/audit/1.ndjson": shard(b, c),
        "x/_artifacts/fixture-twice/audit/1.ndjson": shard(a, a),
        "x/_artifacts/fixture-good/audit/1.ndjson": shard(a),
    })
    for number, name in enumerate(("fixture-part", "fixture-twice")):
        with pytest.raises(HistoricalSourceError, match="repeat some lines"):
            tool.freeze([(name, *where)], tmp_path / str(number), DOMAIN, archive=True)
    with pytest.raises(HistoricalSourceError, match="no shards"):
        tool.freeze([("fixture-absent", *where)], tmp_path / "absent", DOMAIN, archive=True)
    with pytest.raises(HistoricalSourceError, match="one manifest per owning name"):
        tool.freeze([("fixture-good", *where)] * 2, tmp_path / "two", DOMAIN, archive=True)
    assert not (tmp_path / "two").exists()


@pytest.mark.parametrize("stray", [
    f"{FIRST}/{STORE}/_artifacts/fixture-good/loose.ndjson",
    f"{FIRST}/{STORE}/_artifacts/fixture-good/audit/2.NDJSON",
    "elsewhere/_artifacts/fixture-good/audit/2.ndjson",
])
def test_archive_shard_without_an_owning_name_stops_every_freeze(tmp_path, stray):
    where = str(tmp_path / "a"), commit(tmp_path / "a", {
        f"{FIRST}/{STORE}/_artifacts/fixture-good/audit/1.ndjson": shard(record("1", 1)),
        stray: shard(record("2", 2)),
    }, "fixture")
    with pytest.raises(HistoricalSourceError, match="without an owning name"):
        tool.freeze([("fixture-good", *where)], tmp_path / "out", DOMAIN, archive=True)


def test_manifest_over_the_line_limit_is_refused(tmp_path, monkeypatch):
    where = archive_of(tmp_path, {
        "_artifacts/fixture-good/audit/1.ndjson": shard(record("1", 1), record("2", 2)),
    })
    monkeypatch.setattr(tool, "MAX_LINES", 2)
    assert tool.freeze([("fixture-good", *where)], tmp_path / "fits", DOMAIN, archive=True)["lines"] == 2
    monkeypatch.setattr(tool, "MAX_LINES", 1)
    with pytest.raises(HistoricalSourceError, match="more than 1 lines"):
        tool.freeze([("fixture-good", *where)], tmp_path / "over", DOMAIN, archive=True)


def test_archive_command_line(tmp_path, capsys):
    git_dir, pinned = str(tmp_path / "archive"), commit(tmp_path / "archive", archive(), "fixture")
    assert tool.main(["names", git_dir, pinned]) == 0
    assert json.loads(capsys.readouterr().out) == {LEGACY_REPO: 2, MAIN_REPO: 6}
    args = ["freeze", "--source", MAIN_REPO, git_dir, pinned]
    assert tool.main([*args, str(tmp_path / "plain")]) == 1
    assert capsys.readouterr().err == "refused: no shards, or a source given twice\n"
    assert tool.main([*args, "--archive", str(tmp_path / "out")]) == 0
    assert json.loads(capsys.readouterr().out)["lines"] == 6
