"""Import shard material into the disposable cluster, then compare the database with Git.

SPRINTCTL_S4_REHEARSAL_INPUT may name a frozen and reviewed directory that also
holds sources.json, a list of [repo_id, git_dir, commit]. It is then rehearsed
in the same way, and the counts are written to its comparison.json.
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
from tests.test_s4_shard_rehearsal import CLASSES, rehearse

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
    return made


def load(estate, made, materials=None):  # noqa: F811
    with estate[1]("importer") as conn:
        return tool.import_all(conn, made["digest"], materials or made["materials"])


def compare(conn, made, domain="auditctl-central-v1"):
    rows, strays = compare_tool.read_database(conn, made["digest"])
    return compare_tool.compare(
        compare_tool.read_source(made["sources"], domain), rows, strays,
        review=made["review"], manifest_sha256=made["digest"],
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
    assert result["database"]["classes"] == CLASSES
    # Position 3 is a reviewed index gap; 4 and 5 are reviewed gaps with no row at all.
    assert [row["origin_seq"] for row in positions] == [1, 2, 3, 6, 7, 8, 9]
    assert [
        row["origin_seq"] for row in positions if row["integrity_domain"] == "auditctl-index-row/v1"
    ] == [3]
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


ONE_ROW = (
    "(SELECT content_digest FROM work_evidence.historical_receipt "
    "WHERE manifest_sha256=%(m)s AND ordinal={})"
)
BREAKS = {
    "changed-byte": (
        "UPDATE work_evidence.historical_material SET material_bytes=convert_to(replace("
        "convert_from(material_bytes,'UTF8'),'\"summary\":\"é','\"summary\":\"è'),'UTF8') "
        "WHERE content_digest=" + ONE_ROW.format(4),
        "stored-statement",
    ),
    "changed-raw-byte": (
        "UPDATE work_evidence.historical_material SET material_bytes=convert_to(replace("
        "convert_from(material_bytes,'UTF8'),'\"raw_line_base64\":\"eyJpZCI6ICJh',"
        "'\"raw_line_base64\":\"eyJpZCI6ICJi'),'UTF8') WHERE content_digest=" + ONE_ROW.format(4),
        "raw-line",
    ),
    "missing": (
        "DELETE FROM work_evidence.historical_receipt WHERE manifest_sha256=%(m)s AND ordinal=4",
        "missing",
    ),
    "extra": (
        "INSERT INTO work_evidence.historical_material SELECT 'sha256:'||repeat('0',64),event_id,"
        "material_bytes FROM work_evidence.historical_material WHERE content_digest="
        + ONE_ROW.format(4),
        "extra",
    ),
    "swapped": (
        "UPDATE work_evidence.historical_material m SET material_bytes=o.material_bytes,"
        "event_id=o.event_id FROM work_evidence.historical_material o "
        "WHERE (m.content_digest=" + ONE_ROW.format(3) + " AND o.content_digest=" + ONE_ROW.format(4)
        + ") OR (m.content_digest=" + ONE_ROW.format(4) + " AND o.content_digest="
        + ONE_ROW.format(3) + ")",
        "order",
    ),
}


@pytest.mark.parametrize("name", BREAKS)
def test_comparison_fails_on_damaged_storage(estate, approved, name):  # noqa: F811
    """Damage storage as a superuser, past its guards, in a transaction that is undone."""
    import psycopg

    load(estate, approved)
    statement, expected = BREAKS[name]
    with estate[1]("migration") as conn:
        database = conn.info.dbname
        checks = [
            row["conname"] for row in conn.execute(
                "SELECT conname FROM pg_constraint WHERE contype='c' "
                "AND conrelid='work_evidence.historical_material'::regclass"
            )
        ]
    with psycopg.connect(
        host=str(Path(ROOT).resolve() / "sock"), port=55483, dbname=database,
        user="pgadmin_s4_disposable",
    ) as admin:
        assert compare(admin, approved)["match"]
        for check in checks:
            admin.execute(f'ALTER TABLE work_evidence.historical_material DROP CONSTRAINT "{check}"')
        admin.execute("SET LOCAL session_replication_role=replica")
        changed = admin.execute(statement, {"m": approved["digest"]}).rowcount
        assert changed == (2 if name == "swapped" else 1)
        result = compare(admin, approved)
        assert not result["match"] and result["problems"][expected]
        admin.rollback()
        assert compare(admin, approved)["match"]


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
    args = [
        *(arg for source in approved["sources"] for arg in ("--source", *source)),
        "--record-digest-domain", "auditctl-central-v1",
        "--review", str(approved["directory"] / "review.json"),
        "--import-manifest-sha256", approved["digest"],
    ]
    assert compare_tool.main(args) == 1
    assert json.loads(capsys.readouterr().out)["problems"]["missing"] == sum(CLASSES.values())
    load(estate, approved)
    assert compare_tool.main(args) == 0
    assert json.loads(capsys.readouterr().out)["match"]
    monkeypatch.setenv("PGUSER", names["importer"])
    assert compare_tool.main(args) == 1
    assert capsys.readouterr().err == "comparison did not run: InsufficientPrivilege\n"


if INPUT:

    def test_rehearsal_input_matches_the_source(estate):
        directory = Path(INPUT)
        migrate(estate)
        review = (directory / "review.json").read_bytes()
        pin = sha((directory / "source-manifest.json").read_bytes())
        materials, manifest, digest = tool.prepare(
            directory, pin, sha(review), target(estate, registered_run(estate))
        )
        made = {
            "sources": json.loads((directory / "sources.json").read_bytes()),
            "review": review, "materials": materials, "manifest": manifest, "digest": digest,
        }
        approve(estate, manifest, digest)
        estate[2](True)
        receipts = load(estate, made)
        domain = json.loads((directory / "source-manifest.json").read_bytes())["sources"][0][
            "record_digest_domain"
        ]
        with estate[1]("migration") as conn:
            result = compare(conn, made, domain)
        (directory / "comparison.json").write_text(json.dumps(result, indent=2, sort_keys=True))
        assert result["match"], result["problems"]
        stored = counts(estate)
        assert load(estate, made) == receipts and counts(estate) == stored
