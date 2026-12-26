"""Approve, import and walk back on the disposable cluster, with made-up records.

SPRINTCTL_S4_REHEARSAL_INPUT may list frozen and reviewed directories, separated
by colons. Each holds one repository and its sources.json, [[repo_id, git_dir,
commit]]. It goes to a target repository of the same name, and the counts are
written to its comparison.json. Then every import is undone again.
"""

import json
import os
import signal
from pathlib import Path

import pytest

from scripts import s4_shard_import as tool
from scripts import s4_shard_material as material
from tests.test_historical_import_pg import (
    ROOT,
    append_ordinary,
    estate,  # noqa: F401 - fixture
    migrate,
    registered_run,
    work_rows,
)
from tests.test_historical_import_pg import manifest as make_manifest
from tests.test_historical_source import prepare, sha
from tests.test_s4_shard_rehearsal import rehearse
from tests.test_s4_shard_rehearsal_pg import compare, target

pytestmark = [
    pytest.mark.pg,
    pytest.mark.skipif(
        not ROOT, reason="requires scripts/s4-disposable-pg.sh isolated cluster"
    ),
]
INPUT = os.environ.get("SPRINTCTL_S4_REHEARSAL_INPUT")


def everything(estate):  # noqa: F811
    """Every row of Work and of the import storage, and the storage's own definition."""
    connect = estate[1]
    with connect("migration") as conn, conn.cursor() as cur:
        catalog = tool.schema.inspect_catalog(cur)
        assert catalog["complete"]
        stored = {
            name: conn.execute(
                f"SELECT to_jsonb(t)::text AS row FROM work_evidence.{name} t ORDER BY 1"
            ).fetchall()
            for name in tool.schema.TABLES
        }
    return work_rows(connect), stored, catalog


@pytest.fixture
def prepared(estate, tmp_path):  # noqa: F811
    migrate(estate)
    estate[2](True)
    append_ordinary(estate[1], registered_run(estate))  # ordinary evidence beside the import
    made = rehearse(tmp_path, target=target(estate, registered_run(estate)))
    return made | {"owner": estate[0]["migration"]}


def approve(estate, made, **options):  # noqa: F811
    with estate[1]("migration") as conn:
        return tool.approve(conn, made["manifest"], made["digest"], **options)


def load(estate, made, **options):  # noqa: F811
    with estate[1]("importer") as conn:
        return tool.run_import(conn, made["digest"], made["materials"], **options)


def undo(estate, made, purpose="migration", **options):  # noqa: F811
    with estate[1](purpose) as conn:
        return tool.undo(conn, made["digest"], **options)


def other_import(estate):  # noqa: F811
    """An import of one event that no other one holds."""
    raw = prepare({
        "id": "ad:" + "Y" * 26, "ts": "2026-01-01T00:00:00Z", "type": "fixture",
        "metadata": {"message": "made up"},
    })
    manifest, digest = make_manifest(estate, registered_run(estate), [raw])
    return {"manifest": manifest, "digest": digest, "materials": [raw]}


def test_undo_restores_every_row_and_allows_the_import_again(estate, prepared):  # noqa: F811
    before = everything(estate)
    approved = approve(estate, prepared)
    first = load(estate, prepared)
    assert first["records"] == len(prepared["materials"]) and not first["already_imported"]
    with estate[1]("migration") as conn:
        assert compare(conn, prepared)["match"]
        conn.execute("SELECT work_evidence.close_historical_manifest(%s,'fixture')",
                     (prepared["digest"],))
    result = undo(estate, prepared, expect_state=approved["state_before"])
    assert everything(estate) == before
    assert result["state_after"] == approved["state_before"] != result["state_before"]
    assert result["removed"]["work.evidence_item"] == first["records"]
    assert approve(estate, prepared)["state_before"] == approved["state_before"]
    load(estate, prepared)
    with estate[1]("migration") as conn:
        assert compare(conn, prepared)["match"]


def test_dry_runs_change_nothing_and_report_the_real_result(estate, prepared):  # noqa: F811
    before = everything(estate)
    dry = approve(estate, prepared, dry_run=True)
    assert everything(estate) == before
    assert approve(estate, prepared)["state_before"] == dry["state_before"]
    approved = everything(estate)
    assert load(estate, prepared, dry_run=True)["records"] == len(prepared["materials"])
    assert everything(estate) == approved
    load(estate, prepared)
    loaded = everything(estate)
    dry = undo(estate, prepared, dry_run=True)
    assert everything(estate) == loaded
    assert undo(estate, prepared) == dry
    assert everything(estate) == before


def test_repeating_approval_and_import_changes_nothing(estate, prepared):  # noqa: F811
    approve(estate, prepared)
    first = load(estate, prepared)
    loaded = everything(estate)
    approve(estate, prepared)
    again = load(estate, prepared)
    assert again["already_imported"] and again["receipts"] == first["receipts"]
    assert everything(estate) == loaded


def test_undo_of_an_unused_approval(estate, prepared):  # noqa: F811
    before = everything(estate)
    approve(estate, prepared)
    undo(estate, prepared)
    assert everything(estate) == before
    with pytest.raises(tool.Refused, match="no such import"):
        undo(estate, prepared)


def test_undo_leaves_another_import_alone(estate, prepared):  # noqa: F811
    other = other_import(estate)
    approve(estate, other)
    load(estate, other)
    before = everything(estate)
    approve(estate, prepared)
    load(estate, prepared)
    undo(estate, prepared)
    assert everything(estate) == before


def test_later_freeze_with_known_events_waits_for_the_undo(estate, prepared, tmp_path):  # noqa: F811
    """How late lines arrive: a new freeze holds the old lines too."""
    approve(estate, prepared)
    load(estate, prepared)
    (tmp_path / "later").mkdir()
    later = rehearse(
        tmp_path / "later", target=target(estate, registered_run(estate)), message="later",
    )
    before = everything(estate)
    with pytest.raises(tool.Refused, match="already in another import"):
        approve(estate, later)
    assert everything(estate) == before
    undo(estate, prepared)
    approve(estate, later)
    load(estate, later)
    with estate[1]("migration") as conn:
        assert compare(conn, later | {"owner": prepared["owner"]})["match"]


def test_undo_refuses_when_the_result_would_surprise(estate, prepared):  # noqa: F811
    approve(estate, prepared)
    load(estate, prepared)
    loaded = everything(estate)
    with pytest.raises(tool.Refused, match="expected state"):
        undo(estate, prepared, expect_state="0" * 64)
    assert everything(estate) == loaded


@pytest.mark.parametrize("name", ["item_id", "content_digest", "entry_digest"])
def test_undo_refuses_while_other_evidence_names_a_record(estate, prepared, name):  # noqa: F811
    approve(estate, prepared)
    load(estate, prepared)
    with estate[1]("migration") as conn:
        cited = conn.execute(
            f"SELECT {name} AS v FROM work_evidence.historical_receipt LIMIT 1"
        ).fetchone()["v"]
    append_ordinary(estate[1], registered_run(estate), provenance={"cites": cited},
                    idempotency_key="citing-1", item_id="citing-1")
    loaded = everything(estate)
    with pytest.raises(tool.Refused, match="evidence_item"):
        undo(estate, prepared)
    assert everything(estate) == loaded


def test_interrupted_undo_removes_nothing(estate, prepared, monkeypatch):  # noqa: F811
    import psycopg

    approve(estate, prepared)
    load(estate, prepared)
    loaded = everything(estate)
    conn, state, calls = estate[1]("migration"), tool.state, []

    def cut(connection):
        calls.append(1)
        if len(calls) == 2:  # everything is deleted, nothing is committed
            os.kill(connection.info.backend_pid, signal.SIGTERM)
        return state(connection)

    monkeypatch.setattr(tool, "state", cut)
    with pytest.raises(psycopg.OperationalError):
        tool.undo(conn, prepared["digest"])
    conn.close()
    assert len(calls) == 2 and everything(estate) == loaded


@pytest.mark.parametrize("purpose", ["importer", "runtime"])
def test_only_the_owner_can_undo(estate, prepared, purpose):  # noqa: F811
    import psycopg

    approve(estate, prepared)
    load(estate, prepared)
    loaded = everything(estate)
    with pytest.raises((psycopg.Error, tool.Refused)):
        undo(estate, prepared, purpose)
    assert everything(estate) == loaded


def test_command_line(estate, prepared, monkeypatch, capsys):  # noqa: F811
    names, connect, _ = estate
    with connect("migration") as conn:
        database = conn.info.dbname
    for key, value in {
        "PGHOST": str(Path(ROOT).resolve() / "sock"), "PGPORT": "55483", "PGDATABASE": database,
    }.items():
        monkeypatch.setenv(key, value)
    directory, digest = prepared["directory"], prepared["digest"]
    (directory / "import-manifest.json").write_bytes(prepared["manifest"])
    (directory / "materials.jsonl").write_bytes(b"".join(m + b"\n" for m in prepared["materials"]))

    def run(role, *args, status=0):
        monkeypatch.setenv("PGUSER", names[role])
        assert tool.main([*args, "--import-manifest-sha256", digest]) == status
        out, err = capsys.readouterr()
        return err if status else json.loads(out)

    before = everything(estate)
    assert run("migration", "approve", str(directory), "--dry-run")["dry_run"]
    assert everything(estate) == before
    assert run("importer", "import", str(directory), status=1) == "failed: InsufficientPrivilege\n"
    approved = run("migration", "approve", str(directory))
    assert run("importer", "import", str(directory))["records"] == len(prepared["materials"])
    assert run("importer", "import", str(directory))["already_imported"]
    (directory / "materials.jsonl").write_bytes(prepared["materials"][0] + b"\n")
    assert "refused" in run("importer", "import", str(directory), status=1)
    assert "refused" in run("migration", "undo", "--expect-state", "0" * 64, status=1)
    run("migration", "undo", "--expect-state", approved["state_before"])
    assert everything(estate) == before


if INPUT:

    def test_rehearsal_input_matches_the_source_and_is_walked_back(estate):  # noqa: F811
        migrate(estate)
        estate[2](True)
        undos = [rehearse_input(estate, Path(directory)) for directory in INPUT.split(":")]
        for made, before, state in reversed(undos):
            undo(estate, made, expect_state=state)
            assert everything(estate)[1:] == before


def rehearse_input(estate, directory):  # noqa: F811
    sources = json.loads((directory / "sources.json").read_bytes())
    [repo_id] = {source[0] for source in sources}
    review = (directory / "review.json").read_bytes()
    raw_manifest = (directory / "source-manifest.json").read_bytes()
    chosen = target(estate, registered_run(estate, repo=repo_id)) | {"target_repo_id": repo_id}
    materials, manifest, digest = material.prepare(directory, sha(raw_manifest), sha(review), chosen)
    made = {
        "sources": sources, "review": review, "materials": materials, "manifest": manifest,
        "digest": digest, "target": chosen, "owner": estate[0]["migration"],
        "index": [
            (entry["source_repo_id"], *(
                (directory / "index" / f"{entry[key]}.json").read_bytes()
                for key in ("report_sha256", "material_sha256")
            ))
            for entry in json.loads(review)["index_rows"]
        ],
    }
    before = everything(estate)[1:]  # later runs add their own row to Work
    state = approve(estate, made)["state_before"]
    receipts = load(estate, made)["receipts"]
    domain = json.loads(raw_manifest)["sources"][0]["record_digest_domain"]
    with estate[1]("migration") as conn:
        result = compare(conn, made, domain)
    (directory / "comparison.json").write_text(json.dumps(result, indent=2, sort_keys=True))
    assert result["match"], result["problems"]
    stored = everything(estate)
    assert load(estate, made)["receipts"] == receipts and everything(estate) == stored
    return made, before, state
