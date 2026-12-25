"""Import shard material into the disposable cluster, then compare the database with Git.

SPRINTCTL_S4_REHEARSAL_INPUT may list frozen and reviewed directories, separated
by colons. Each holds one repository and its sources.json, [[repo_id, git_dir,
commit]]. It goes to a target repository of the same name, and the counts are
written to its comparison.json.
"""

import json
import os
import signal
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import s4_shard_compare as compare_tool
from scripts import s4_shard_material as tool
from tests.test_historical_import_pg import (
    ROOT,
    approve,
    counts,
    estate,  # noqa: F401 - fixture
    migrate,
    registered_run,
    work_rows,
)
from tests.test_historical_source import STREAM, sha
from tests.test_s4_shard_rehearsal import CLASSES, DOMAIN, rehearse

pytestmark = [
    pytest.mark.pg,
    pytest.mark.skipif(
        not ROOT, reason="requires scripts/s4-disposable-pg.sh isolated cluster"
    ),
]
INPUT = os.environ.get("SPRINTCTL_S4_REHEARSAL_INPUT")


def target(estate, run):  # noqa: F811
    return {
        "target_repo_id": "fixture-target",
        "target_workspace_id": "fixture-workspace",
        "import_run_id": run,
        "import_run_principal_id": "fixture-operator",
        "importer_role": estate[0]["importer"],
        "expires_at": (datetime.now(UTC) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    }


@pytest.fixture
def approved(estate, tmp_path):  # noqa: F811
    migrate(estate)
    made = rehearse(tmp_path, target=target(estate, registered_run(estate)))
    approve(estate, made["manifest"], made["digest"])
    estate[2](True)
    return made | {"owner": estate[0]["migration"]}


@pytest.fixture
def damage(estate, approved):  # noqa: F811
    """A superuser past every guard, in a transaction that is always undone."""
    import psycopg

    load(estate, approved)
    with estate[1]("migration") as conn:
        database = conn.info.dbname
    with psycopg.connect(
        host=str(Path(ROOT).resolve() / "sock"), port=55483, dbname=database,
        user="pgadmin_s4_disposable", prepare_threshold=None,  # columns change below
    ) as admin:
        for name, table in admin.execute(
            "SELECT conname, conrelid::regclass::text FROM pg_constraint WHERE contype='c' "
            "AND conrelid=ANY(%s::regclass[])", (list(map(qualified, compare_tool.TABLES)),),
        ).fetchall():
            admin.execute(f'ALTER TABLE {table} DROP CONSTRAINT "{name}"')
        admin.execute("SET LOCAL session_replication_role=replica")
        yield admin
        admin.rollback()


def qualified(table):
    return f"work.{table}" if table == "evidence_item" else f"work_evidence.{table}"


def load(estate, made, materials=None):  # noqa: F811
    with estate[1]("importer") as conn:
        return tool.import_all(conn, made["digest"], materials or made["materials"])


def compare(conn, made, domain=DOMAIN):
    return comparer(made, domain)(conn)


def comparer(made, domain=DOMAIN):
    """Read the source once, then compare it with whatever a connection sees."""
    source = compare_tool.read_source(made["sources"], domain)
    index = compare_tool.read_index(made["index"])
    return lambda conn: compare_tool.compare(
        source, index,
        lambda events: compare_tool.read_tables(conn, made["digest"], made["target"], events),
        review=made["review"], target=made["target"], approved_by=made["owner"],
        manifest_sha256=made["digest"],
    )


def test_import_matches_the_source_and_a_repeat_writes_nothing(estate, approved):  # noqa: F811
    connect = estate[1]
    before = work_rows(connect)
    receipts = load(estate, approved)
    total = len(approved["materials"])
    after = work_rows(connect)
    # Only the evidence chain grew. No producer stream, cursor or other Work row moved.
    assert {table for table in after if after[table] != before[table]} == {"evidence_item"}
    assert len(after["evidence_item"]) - len(before["evidence_item"]) == total
    with connect("migration") as conn:
        result = compare(conn, approved)
        positions = conn.execute(
            "SELECT origin_seq, integrity_domain FROM work_evidence.historical_identity "
            "WHERE origin_stream_id=%s ORDER BY 1", (STREAM,),
        ).fetchall()
        unplaced = conn.execute(
            "SELECT count(*) AS n FROM work_evidence.historical_identity "
            "WHERE origin_stream_id IS NULL AND origin_seq IS NULL"
        ).fetchone()["n"]
    assert result["match"], result["problems"]
    assert result["classes"] == CLASSES and result["index_rows"] == 2
    # Index rows survive for 3 and 4. Position 5 is only in the review: no filler row.
    assert [row["origin_seq"] for row in positions] == [1, 2, 3, 4, 6, 7, 8, 9]
    assert [
        row["origin_seq"] for row in positions if row["integrity_domain"] == "auditctl-index-row/v1"
    ] == [3, 4]
    assert unplaced == 2  # three legacy lines, one of them an exact copy
    stored = counts(estate)
    assert load(estate, approved) == receipts
    assert counts(estate) == stored and work_rows(connect) == after


def test_interrupted_import_leaves_nothing(estate, approved):  # noqa: F811
    import psycopg

    connect = estate[1]
    before, rows = counts(estate), work_rows(connect)
    conn = connect("importer")

    def cut():
        yield from approved["materials"][:4]
        os.kill(conn.info.backend_pid, signal.SIGTERM)
        yield approved["materials"][4]

    with pytest.raises(psycopg.OperationalError):
        tool.import_all(conn, approved["digest"], cut())
    conn.close()
    assert counts(estate) == before and work_rows(connect) == rows
    load(estate, approved)
    with connect("migration") as conn:
        assert compare(conn, approved)["match"]


ALTERED = {
    "text": "coalesce({c},'')||'x'",
    "integer": "coalesce({c},0)+1000",
    "bigint": "coalesce({c},0)+1000",
    "bytea": "{c}||'\\x20'::bytea",
    "timestamp with time zone": "{c}+interval '1 year'",
    "jsonb": "CASE jsonb_typeof({c}) WHEN 'array' THEN '[1]'::jsonb ELSE {c}||'{{\"x\":1}}' END",
}


def test_every_stored_column_and_any_new_one_is_compared(approved, damage):
    """The columns come from the catalog, so one added later is tried here too."""
    check, tried = comparer(approved), 0
    assert check(damage)["match"]
    for table in compare_tool.TABLES:
        columns = damage.execute(
            "SELECT attname, format_type(atttypid,NULL) FROM pg_attribute "
            "WHERE attrelid=%s::regclass AND attnum>0 AND NOT attisdropped", (qualified(table),),
        ).fetchall()
        for column, kind in columns:
            with damage.transaction(force_rollback=True):
                changed = damage.execute(
                    f"UPDATE {qualified(table)} SET {column}={ALTERED[kind].format(c=column)} "
                    f"WHERE ctid=(SELECT min(ctid) FROM {qualified(table)})"
                ).rowcount
                assert changed == 1
                assert not check(damage)["match"], (table, column)
                tried += 1
        with damage.transaction(force_rollback=True):
            damage.execute(f"ALTER TABLE {qualified(table)} ADD COLUMN later text")
            assert f"{table}: unknown or missing field" in check(damage)["problems"], table
    assert tried >= 50 and check(damage)["match"]


ITEM = "(SELECT item_id FROM work_evidence.historical_receipt WHERE manifest_sha256=%(m)s AND ordinal=4)"
MOVES = {
    "missing": ["DELETE FROM work_evidence.historical_receipt WHERE manifest_sha256=%(m)s AND ordinal=4"],
    "extra": [
        "INSERT INTO work_evidence.historical_identity SELECT 'ad:'||repeat('Z',26),repo_id,"
        "workspace_id,source_scope,NULL,NULL,NULL,integrity_domain,integrity_sha256 "
        "FROM work_evidence.historical_identity LIMIT 1"
    ],
    "swapped": [
        "UPDATE work_evidence.historical_material a SET material_bytes=b.material_bytes,"
        "event_id=b.event_id FROM work_evidence.historical_material b,"
        "work_evidence.historical_receipt x,work_evidence.historical_receipt y "
        "WHERE a.content_digest=x.content_digest AND b.content_digest=y.content_digest "
        "AND x.ordinal IN (3,4) AND y.ordinal=7-x.ordinal"
    ],
    "receipt and item in another repository": [
        f"UPDATE work.evidence_item SET repo_id='other' WHERE item_id={ITEM}",
        "UPDATE work_evidence.historical_receipt SET repo_id='other' "
        "WHERE manifest_sha256=%(m)s AND ordinal=4",
    ],
    "receipt and item in another run": [
        f"UPDATE work.evidence_item SET run_id='other' WHERE item_id={ITEM}",
        "UPDATE work_evidence.historical_receipt SET run_id='other' "
        "WHERE manifest_sha256=%(m)s AND ordinal=4",
    ],
    "copy of an item in another run": [
        "INSERT INTO work.evidence_item SELECT (jsonb_populate_record(v,"
        "'{\"run_id\":\"other\"}')).* FROM work.evidence_item v WHERE item_id=" + ITEM
    ],
    "whole import in another repository": [
        f"UPDATE {table} SET repo_id='other'" for table in (
            "work_evidence.historical_manifest", "work_evidence.historical_identity",
            "work_evidence.historical_receipt", "work.evidence_item",
        )
    ],
}


@pytest.mark.parametrize("name", MOVES)
def test_comparison_fails_on_damaged_storage(approved, damage, name):
    for statement in MOVES[name]:
        assert damage.execute(statement, {"m": approved["digest"]}).rowcount
    assert not compare(damage, approved)["match"]


def test_import_under_another_target_fails(estate, tmp_path):  # noqa: F811
    """A flawless import, but not into the repository that was asked for."""
    migrate(estate)
    run = registered_run(estate, repo="fixture-other")
    actual = target(estate, run) | {"target_repo_id": "fixture-other"}
    made = rehearse(tmp_path, target=actual) | {"owner": estate[0]["migration"]}
    approve(estate, made["manifest"], made["digest"])
    estate[2](True)
    load(estate, made)
    with estate[1]("migration") as conn:
        assert compare(conn, made)["match"]
        asked = made | {"target": actual | {"target_repo_id": "fixture-target"}}
        assert not compare(conn, asked)["match"]


def test_two_imports_side_by_side_each_match(estate, approved, tmp_path):  # noqa: F811
    """Rows of another manifest are not taken for strays, also for the same events."""
    load(estate, approved)
    (tmp_path / "second").mkdir()
    second = rehearse(
        tmp_path / "second", target=target(estate, registered_run(estate)), message="second",
    )
    second["owner"] = estate[0]["migration"]
    approve(estate, second["manifest"], second["digest"])
    load(estate, second)
    with estate[1]("migration") as conn:
        for made in (approved, second):
            result = compare(conn, made)
            assert result["match"], result["problems"]


def test_command_line_reads_as_owner_only_and_reports_failure(
    estate, approved, monkeypatch, capsys,  # noqa: F811
):
    names, connect, _ = estate
    with connect("migration") as conn:
        database = conn.info.dbname
    for key, value in {
        "PGHOST": str(Path(ROOT).resolve() / "sock"), "PGPORT": "55483", "PGDATABASE": database,
        "PGUSER": names["migration"],
    }.items():
        monkeypatch.setenv(key, value)
    target_path = approved["directory"] / "target.json"
    target_path.write_text(json.dumps(approved["target"]))
    index_paths = [
        (repo_id, *(str(approved["directory"] / "index" / f"{sha(data)}.json") for data in files))
        for repo_id, *files in approved["index"]
    ]
    args = [
        *(arg for source in approved["sources"] for arg in ("--source", *source)),
        "--record-digest-domain", "auditctl-central-v1",
        *(arg for repo_id, *paths in index_paths for arg in ("--index", repo_id, *paths)),
        "--review", str(approved["directory"] / "review.json"),
        "--target", str(target_path), "--approved-by", names["migration"],
        "--import-manifest-sha256", approved["digest"],
    ]
    assert compare_tool.main(args) == 1
    problems = json.loads(capsys.readouterr().out)["problems"]
    assert problems["historical_receipt: missing row"] == len(approved["materials"])
    load(estate, approved)
    assert compare_tool.main(args) == 0
    assert json.loads(capsys.readouterr().out)["match"]
    monkeypatch.setenv("PGUSER", names["importer"])
    assert compare_tool.main(args) == 1
    assert capsys.readouterr().err == "comparison did not run: InsufficientPrivilege\n"


if INPUT:

    def test_rehearsal_input_matches_the_source(estate):  # noqa: F811
        migrate(estate)
        estate[2](True)
        for directory in map(Path, INPUT.split(":")):
            rehearse_input(estate, directory)


def rehearse_input(estate, directory):  # noqa: F811
    sources = json.loads((directory / "sources.json").read_bytes())
    [repo_id] = {source[0] for source in sources}
    review = (directory / "review.json").read_bytes()
    raw_manifest = (directory / "source-manifest.json").read_bytes()
    chosen = target(estate, registered_run(estate, repo=repo_id)) | {"target_repo_id": repo_id}
    materials, manifest, digest = tool.prepare(directory, sha(raw_manifest), sha(review), chosen)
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
    approve(estate, manifest, digest)
    receipts = load(estate, made)
    domain = json.loads(raw_manifest)["sources"][0]["record_digest_domain"]
    with estate[1]("migration") as conn:
        result = compare(conn, made, domain)
    (directory / "comparison.json").write_text(json.dumps(result, indent=2, sort_keys=True))
    assert result["match"], result["problems"]
    stored = counts(estate)
    assert load(estate, made) == receipts and counts(estate) == stored
