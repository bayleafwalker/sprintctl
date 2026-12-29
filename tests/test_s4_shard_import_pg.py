"""Approve, import and walk back on the disposable cluster, with made-up records.

SPRINTCTL_S4_REHEARSAL_INPUT may list frozen and reviewed directories, separated
by colons. Each holds one repository and its sources.json, [[repo_id, git_dir,
commit]]. It goes to a target repository of the same name, and the counts are
written to its comparison.json. Then every import is undone again.
"""

import json
import os
import signal
import time
from concurrent.futures import ThreadPoolExecutor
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
from tests.test_historical_import_pg import approve as approve_directly
from tests.test_historical_import_pg import manifest as make_manifest
from tests.test_historical_source import prepare, sha
from tests.test_s4_shard_rehearsal import LEGACY_REPO, MAIN_REPO, rehearse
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
        catalog["indexes"] = conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname IN ('work','work_evidence') ORDER BY 1"
        ).fetchall()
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


def test_archive_names_import_side_by_side_and_come_out_again(estate, tmp_path):  # noqa: F811
    """One manifest for each owning name, all into one target repository."""
    migrate(estate)
    estate[2](True)
    done = []
    for name in (LEGACY_REPO, MAIN_REPO):
        (tmp_path / name).mkdir()
        made = rehearse(tmp_path / name, target=target(estate, registered_run(estate)), owner=name)
        made["owner"] = estate[0]["migration"]
        before = everything(estate)
        made["state"] = approve(estate, made)["state_before"]
        load(estate, made)
        done.append((made, before))
    with estate[1]("migration") as conn:
        for made, _ in done:
            result = compare(conn, made)
            assert result["match"], result["problems"]
            assert result["exact_copies"] == 0
    for made, before in reversed(done):
        undo(estate, made, expect_state=made["state"])
        assert everything(estate)[1:] == before[1:]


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


NAMES = {
    "item id": "SELECT item_id FROM work_evidence.historical_receipt LIMIT 1",
    "content digest": "SELECT content_digest FROM work_evidence.historical_receipt LIMIT 1",
    "entry digest": "SELECT entry_digest FROM work_evidence.historical_receipt LIMIT 1",
    "manifest digest": "SELECT manifest_sha256 FROM work_evidence.historical_manifest",
    "event id": "SELECT event_id FROM work_evidence.historical_identity LIMIT 1",
}


def name_of(estate, kind):  # noqa: F811
    with estate[1]("migration") as conn:
        [value] = conn.execute(NAMES[kind]).fetchone().values()
    return value


def cite(conn, table, value, run=None):
    """One row of Work, not yet committed, that names an imported record."""
    if table == "sprint":
        conn.execute(
            "INSERT INTO work.sprint(repo_id,name,goal,aggregate_uuid) "
            "VALUES('fixture-target','fixture',%s,gen_random_uuid())", (f"See {value}.",),
        )
    else:
        conn.execute(
            "INSERT INTO work.evidence_item(repo_id,run_id,item_id,idempotency_key,request_digest,"
            "chain_seq,kind,ref,digest,collector,validity,claims,provenance) VALUES('fixture-target',"
            "%s,'citing-1','citing-1',repeat('b',64),0,'fixture','local:fixture',"
            "'sha256:'||repeat('c',64),'fixture','{}','[]',jsonb_build_object('cites',%s::text))",
            (run, value),
        )


@pytest.mark.parametrize("kind", NAMES)
@pytest.mark.parametrize("table", ["evidence_item", "sprint"])
def test_undo_refuses_while_another_row_names_the_import(estate, prepared, kind, table):  # noqa: F811
    approve(estate, prepared)
    load(estate, prepared)
    run = registered_run(estate)
    with estate[1]("runtime") as conn:
        cite(conn, table, name_of(estate, kind), run)
    loaded = everything(estate)
    with pytest.raises(tool.Refused, match=table):
        undo(estate, prepared)
    if kind != "event id":  # cannot be waved through
        with pytest.raises(tool.Refused, match=table):
            undo(estate, prepared, allow_event_ids={table: 1})
    assert everything(estate) == loaded


@pytest.mark.parametrize("table", ["evidence_item", "sprint"])
def test_undo_sees_a_citation_that_commits_while_it_waits(estate, prepared, table):  # noqa: F811
    approve(estate, prepared)
    load(estate, prepared)
    value, run = name_of(estate, "item id"), registered_run(estate)
    with ThreadPoolExecutor(1) as pool, estate[1]("runtime") as service:
        cite(service, table, value, run)
        undone = pool.submit(undo, estate, prepared)
        time.sleep(1)
        assert not undone.done()
        service.commit()
        with pytest.raises(tool.Refused, match=table):
            undone.result(timeout=30)
    assert name_of(estate, "item id") == value


def test_undo_gives_up_on_a_busy_database_without_ending_the_other_session(
    estate, prepared, monkeypatch,  # noqa: F811
):
    approve(estate, prepared)
    load(estate, prepared)
    loaded = everything(estate)
    monkeypatch.setattr(tool, "PATIENCE_SECONDS", 0.3)
    with estate[1]("runtime") as service:
        cite(service, "sprint", "nothing")
        began = time.monotonic()
        with pytest.raises(tool.Refused, match="busy"):
            undo(estate, prepared)
        assert time.monotonic() - began < 10
        service.rollback()
    assert everything(estate) == loaded


def test_nothing_in_work_can_be_written_while_the_undo_runs(estate, prepared, monkeypatch):  # noqa: F811
    import psycopg

    approve(estate, prepared)
    load(estate, prepared)
    tried = []

    def probe(step):
        return lambda *args: write() or step(*args)

    def write():
        run = "run_" + "0" * 26
        for table in ("sprint", "evidence_item"):
            with estate[1]("runtime") as service:
                service.execute("SET lock_timeout='50ms'")
                with pytest.raises(psycopg.errors.LockNotAvailable):
                    cite(service, table, "nothing", run)
                service.rollback()
            tried.append(table)

    hold = tool._hold_tables

    def held(conn):
        hold(conn)
        monkeypatch.setattr(tool, "_cited", probe(tool._cited))
        monkeypatch.setattr(tool, "state", probe(tool.state))

    monkeypatch.setattr(tool, "_hold_tables", held)
    undo(estate, prepared)
    assert len(tried) == 6  # at the search, and before and after the deletions


def test_a_row_written_after_the_long_search_is_still_found(estate, prepared, monkeypatch):  # noqa: F811
    approve(estate, prepared)
    load(estate, prepared)
    loaded, hold = everything(estate), tool._hold_tables

    def late(conn):
        with estate[1]("runtime") as service:
            cite(service, "sprint", prepared["digest"])
        hold(conn)

    monkeypatch.setattr(tool, "_hold_tables", late)
    with pytest.raises(tool.Refused, match='name the imported ones: {"sprint": 1}'):
        undo(estate, prepared)
    assert everything(estate)[1:] == loaded[1:]  # the import storage; Work has the late row


def test_each_row_is_counted_once_beside_an_open_transaction(estate, prepared):  # noqa: F811
    event = json.loads(prepared["manifest"])["entries"][0]["event_id"]
    with estate[1]("runtime") as service, estate[1]("runtime") as other:
        cite(other, "sprint", event)
        other.commit()  # older than the open transaction
        service.execute("SELECT pg_current_xact_id()")
        cite(other, "sprint", event)
        other.commit()  # newer, and so only read under the lock
        named = approve(estate, prepared)["event_ids_elsewhere"]
        assert named == {"sprint": 2}
        load(estate, prepared)
        undo(estate, prepared, allow_event_ids=named)


def test_event_ids_named_before_the_import_do_not_trap_it(estate, prepared):  # noqa: F811
    event = json.loads(prepared["manifest"])["entries"][0]["event_id"]
    with estate[1]("runtime") as conn:
        cite(conn, "sprint", event)
    before = everything(estate)
    named = approve(estate, prepared)["event_ids_elsewhere"]
    assert named == {"sprint": 1}
    load(estate, prepared)
    with estate[1]("runtime") as conn:
        cite(conn, "sprint", event)
    with pytest.raises(tool.Refused, match="event ids"):  # a later row is noticed
        undo(estate, prepared, allow_event_ids=named)
    with estate[1]("migration") as conn:
        conn.execute("DELETE FROM work.sprint WHERE id=(SELECT max(id) FROM work.sprint)")
    undo(estate, prepared, allow_event_ids=named)
    assert everything(estate) == before


def test_two_approvals_at_once_cannot_hold_the_same_events(estate, prepared, tmp_path):  # noqa: F811
    (tmp_path / "later").mkdir()
    later = rehearse(
        tmp_path / "later", target=target(estate, registered_run(estate)), message="later",
    )
    with ThreadPoolExecutor(1) as pool, estate[1]("migration") as first:
        first.execute("SELECT 1")  # opens a transaction, so the approval stays uncommitted
        tool.approve(first, prepared["manifest"], prepared["digest"])
        second = pool.submit(approve, estate, later)
        time.sleep(0.5)
        first.commit()
        with pytest.raises(tool.Refused, match="already in another import"):
            second.result(timeout=30)


def test_undo_of_one_of_two_overlapping_imports_keeps_the_shared_events(
    estate, prepared, tmp_path,  # noqa: F811
):
    """Only possible around `approve`, with the storage's own function."""
    (tmp_path / "second").mkdir()
    second = rehearse(
        tmp_path / "second", target=target(estate, registered_run(estate)), message="second",
    )
    approve_directly(estate, second["manifest"], second["digest"])
    load(estate, second)
    before = everything(estate)
    approve_directly(estate, prepared["manifest"], prepared["digest"])
    load(estate, prepared)
    undo(estate, prepared)
    assert everything(estate) == before
    with estate[1]("migration") as conn:
        assert compare(conn, second | {"owner": prepared["owner"]})["match"]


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


def test_every_reference_to_a_deleted_row_is_indexed_during_the_undo(estate, prepared, monkeypatch):  # noqa: F811
    """Otherwise each deleted row makes PostgreSQL read a whole table, and a large undo never ends."""
    approve(estate, prepared)
    load(estate, prepared)
    unindexed, enabled = [], tool.UNDO_INDEXES

    class Watched(dict):
        def __iter__(self):  # the second pass drops the indexes, after the deletions
            unindexed.append(conn.execute(
                "SELECT conrelid::regclass::text AS t, conname FROM pg_constraint c WHERE contype='f' "
                "AND confrelid=ANY(ARRAY['work.evidence_item','work_evidence.historical_material',"
                "'work_evidence.historical_identity','work_evidence.historical_expected']::regclass[]) "
                "AND NOT EXISTS(SELECT 1 FROM pg_index i WHERE i.indrelid=c.conrelid AND "
                "i.indkey::int2[] <@ c.conkey)"
            ).fetchall())
            return super().__iter__()

    monkeypatch.setattr(tool, "UNDO_INDEXES", Watched(enabled))
    with estate[1]("migration") as conn:
        tool.undo(conn, prepared["digest"])
    assert unindexed == [[]]


def test_undo_does_not_slow_down_with_the_square_of_an_analyzed_import(estate, monkeypatch):  # noqa: F811
    """With fresh statistics the planner may compare every deleted event with every other one."""
    import psycopg

    migrate(estate)
    estate[2](True)
    for _ in range(20):  # ordinary rows beside the import
        append_ordinary(estate[1], registered_run(estate))
    raws = [
        prepare({
            "id": f"ad:{number:026d}", "ts": "2026-01-01T00:00:00Z", "type": "fixture",
            "metadata": {"message": "made up"},
        })
        for number in range(300)
    ]
    run = registered_run(estate)
    before = everything(estate)
    manifest, digest = make_manifest(estate, run, raws)
    made = {"manifest": manifest, "digest": digest, "materials": raws}
    approved = approve(estate, made)
    load(estate, made)
    with estate[1]("migration") as conn:
        for name in (*(f"work_evidence.{name}" for name in tool.schema.TABLES), "work.evidence_item"):
            conn.execute(f"ANALYZE {name}")
    execute, plans = psycopg.Connection.execute, {}

    def explained(conn, query, params=None, **options):
        if isinstance(query, str) and query.startswith("DELETE"):
            rows = execute(conn, "EXPLAIN " + query, params).fetchall()
            plans[query.split()[2]] = "\n".join(row["QUERY PLAN"] for row in rows)
        return execute(conn, query, params, **options)

    monkeypatch.setattr(psycopg.Connection, "execute", explained)
    undo(estate, made, expect_state=approved["state_before"])
    monkeypatch.undo()
    assert len(plans) == 7
    # A join that has only a filter reads one side again for each row of the other.
    assert not [table for table, plan in plans.items() if "Join Filter" in plan], plans
    assert everything(estate) == before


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
    assert approved["event_ids_elsewhere"] == {}
    assert run("importer", "import", str(directory))["records"] == len(prepared["materials"])
    assert run("importer", "import", str(directory))["already_imported"]
    (directory / "materials.jsonl").write_bytes(prepared["materials"][0] + b"\n")
    assert "refused" in run("importer", "import", str(directory), status=1)
    assert "refused" in run("migration", "undo", "--expect-state", "0" * 64, status=1)
    loaded, cited = everything(estate), tool._cited
    monkeypatch.setattr(tool, "_cited", lambda conn, *_: conn.execute("SELECT pg_sleep(1.5)"))
    assert "a statement took too long" in run(
        "migration", "undo", "--statement-seconds", "1", status=1
    )
    monkeypatch.setattr(tool, "_cited", cited)
    assert everything(estate) == loaded
    run("migration", "undo", "--expect-state", approved["state_before"],
        "--allow-event-ids", "{}")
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
