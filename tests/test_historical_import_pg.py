"""Opt-in real PostgreSQL owner/role histories in a new local disposable cluster."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sprintctl import historical_import_schema as schema
from sprintctl import pg, pg_migrations
from sprintctl.historical_import import prepare_manifest
from sprintctl.historical_source import HistoricalSourceError, content_digest
from tests.test_historical_source import COMMITTED, REVIEW, prepare
from tests.test_index_source_material import artifacts
from tests.test_index_source_material import prepare as prepare_index

ROOT = os.environ.get("SPRINTCTL_S4_DISPOSABLE_ROOT")
pytestmark = [
    pytest.mark.pg,
    pytest.mark.skipif(
        not ROOT, reason="requires scripts/s4-disposable-pg.sh isolated cluster"
    ),
]


@pytest.fixture
def estate(monkeypatch):
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row

    root = Path(ROOT).resolve()
    assert root.is_relative_to(Path("/tmp")) and (root / "data").is_dir()
    assert (
        stat.S_IMODE(root.stat().st_mode) == 0o700 and root.stat().st_uid == os.getuid()
    )
    base = {"host": str(root / "sock"), "port": 55483, "row_factory": dict_row}
    admin = psycopg.connect(
        dbname="postgres", user="pgadmin_s4_disposable", autocommit=True, **base
    )
    identity = admin.execute(
        "SELECT current_setting('data_directory') AS path,inet_server_addr() AS addr"
    ).fetchone()
    assert (
        Path(identity["path"]).resolve() == root / "data" and identity["addr"] is None
    )
    suffix = uuid.uuid4().hex[:12]
    names = {
        p: f"sprintctl_test_s4_{p}_{suffix}"
        for p in ("migration", "runtime", "importer")
    }
    database = "sprintctl_test_s4_" + suffix
    for purpose, role in names.items():
        admin.execute(
            sql.SQL(
                "CREATE ROLE {} {} NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
            ).format(
                sql.Identifier(role),
                sql.SQL("NOLOGIN" if purpose == "importer" else "LOGIN"),
            )
        )
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    admin.execute(
        sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(
            sql.Identifier(database), sql.Identifier(names["migration"])
        )
    )

    def connect(purpose):
        return psycopg.connect(
            dbname=database, user=names[purpose], options="-c search_path=work", **base
        )

    with psycopg.connect(
        dbname=database, user="pgadmin_s4_disposable", **base
    ) as provision:
        for namespace in ("work", "work_evidence"):
            provision.execute(
                sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(
                    sql.Identifier(namespace), sql.Identifier(names["migration"])
                )
            )
            provision.execute(
                sql.SQL("REVOKE ALL ON SCHEMA {} FROM PUBLIC").format(
                    sql.Identifier(namespace)
                )
            )
        provision.execute(
            sql.SQL("GRANT USAGE ON SCHEMA work TO {}").format(
                sql.Identifier(names["runtime"])
            )
        )
        provision.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA work GRANT SELECT,INSERT,UPDATE,DELETE ON TABLES TO {}"
            ).format(
                sql.Identifier(names["migration"]), sql.Identifier(names["runtime"])
            )
        )
        provision.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA work GRANT USAGE,SELECT,UPDATE ON SEQUENCES TO {}"
            ).format(
                sql.Identifier(names["migration"]), sql.Identifier(names["runtime"])
            )
        )
    monkeypatch.setenv(schema.IMPORT_ROLE_ENV, names["importer"])
    monkeypatch.setenv(schema.RUNTIME_ROLE_ENV, names["runtime"])

    def role_login(enabled):
        admin.execute(
            sql.SQL("ALTER ROLE {} {}").format(
                sql.Identifier(names["importer"]),
                sql.SQL("LOGIN" if enabled else "NOLOGIN"),
            )
        )

    try:
        yield names, connect, role_login
    finally:
        role_login(False)
        admin.execute(
            sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database))
        )
        for role in names.values():
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
        admin.close()


def migrate(estate, target=None):
    _, connect, _ = estate
    with connect("migration") as conn:
        return pg_migrations.migrate_schema(
            pg.PgStore(conn, "fixture-target"), target_version=target
        )


def version(estate):
    _, connect, _ = estate
    with connect("migration") as conn:
        return conn.execute("SELECT version FROM work.schema_version").fetchone()[
            "version"
        ]


def registered_run(
    estate,
    *,
    repo="fixture-target",
    workspace="fixture-workspace",
    principal="fixture-operator",
):
    _, connect, _ = estate
    with connect("runtime") as conn:
        return pg.register_run(
            pg.PgStore(conn, repo),
            principal_id=principal,
            workspace_id=workspace,
            client_id=None,
            grant_id=None,
            idempotency_key="run-" + uuid.uuid4().hex,
            request_digest=uuid.uuid4().hex * 2,
            harness_id="fixture",
            harness_build="fixture",
            model_id="fixture",
            recipe_id="fixture",
            observed_profile={},
        )["run_id"]


def materials():
    # Historical stored decision/class fields remain non-authoritative. The
    # explicit target repo mapping is independent from source inventory labels.
    original = {
        "id": "ad:" + "C" * 26,
        "ts": "2026-01-01T00:00:00Z",
        "type": "fixture",
        "metadata": {"message": "synthetic café"},
    }
    raw = prepare(original)
    report, carrier = artifacts(4)
    index = prepare_index(report, carrier)
    return [raw, *index]


def manifest(
    estate,
    run,
    rows,
    *,
    workspace="fixture-workspace",
    principal="fixture-operator",
    expiry=None,
    repo="fixture-target",
):
    roles, _, _ = estate
    basis = {
        "target_repo_id": repo,
        "target_workspace_id": workspace,
        "import_run_id": run,
        "import_run_principal_id": principal,
        "importer_role": roles["importer"],
        "source_manifest_sha256": REVIEW["manifest_sha256"],
        "mapping_revision": REVIEW["mapping_revision"],
        "importer_build_sha256": "a" * 64,
        "review_ref": "fixture-review",
        "expires_at": (expiry or datetime.now(UTC) + timedelta(minutes=20)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        ),
    }
    return prepare_manifest(basis=basis, materials=rows)


def approve(estate, raw, digest):
    _, connect, _ = estate
    with connect("migration") as conn:
        return conn.execute(
            "SELECT work_evidence.approve_historical_manifest(%s,%s) AS result",
            (raw, digest),
        ).fetchone()["result"]


def import_row(estate, digest, ordinal, raw):
    _, connect, _ = estate
    with connect("importer") as conn:
        return conn.execute(
            "SELECT work_evidence.import_historical_material(%s,%s,%s,%s) AS result",
            (digest, ordinal, content_digest(raw), raw),
        ).fetchone()["result"]


def deny(estate, purpose, sql, params=(), code=None):
    import psycopg

    _, connect, _ = estate
    with pytest.raises(psycopg.Error) as refused, connect(purpose) as conn:
        conn.execute(sql, params)
    if code:
        assert refused.value.sqlstate == code


def counts(estate):
    _, connect, _ = estate
    with connect("migration") as conn:
        return tuple(
            conn.execute(f"SELECT count(*) AS n FROM work_evidence.{table}").fetchone()[
                "n"
            ]
            for table in (
                "historical_manifest",
                "historical_expected",
                "historical_identity",
                "historical_material",
                "historical_receipt",
            )
        )


def test_canonical_preconditions_rollback_and_exact_catalog(estate, monkeypatch):
    roles, connect, login = estate
    assert migrate(estate, 35)["to_version"] == 35
    monkeypatch.delenv(schema.IMPORT_ROLE_ENV)
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError):
        migrate(estate)
    assert version(estate) == 35
    monkeypatch.setenv(schema.IMPORT_ROLE_ENV, roles["importer"])
    login(True)
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError):
        migrate(estate)
    login(False)
    assert version(estate) == 35
    from psycopg import sql

    with connect("migration") as conn:
        conn.execute(
            sql.SQL("GRANT USAGE ON SCHEMA work_evidence TO {}").format(
                sql.Identifier(roles["runtime"])
            )
        )
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError):
        migrate(estate)
    assert version(estate) == 35
    with connect("migration") as conn:
        conn.execute(
            sql.SQL("REVOKE USAGE ON SCHEMA work_evidence FROM {}").format(
                sql.Identifier(roles["runtime"])
            )
        )
    old_run = registered_run(estate)
    with connect("runtime") as conn:
        conn.execute(
            "INSERT INTO work.evidence_item(repo_id,run_id,item_id,idempotency_key,request_digest,chain_seq,kind,ref,digest,collector,validity) VALUES('fixture-target',%s,'reserved-old','reserved-old',repeat('a',64),0,'historical-source/v1','local:old','sha256:'||repeat('a',64),'fixture','{}')",
            (old_run,),
        )
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError):
        migrate(estate)
    assert version(estate) == 35
    with connect("runtime") as conn:
        conn.execute("DELETE FROM work.evidence_item WHERE run_id=%s", (old_run,))
    with connect("migration") as conn:
        conn.execute("CREATE TABLE work_evidence.foreign_fixture(id int)")
    with connect("runtime") as conn:
        h = pg_migrations.compatibility_handshake(pg.PgStore(conn, "fixture-target"))
        assert (
            not h["compatible"] and h["reason"] == "historical-import-storage-invalid"
        )
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError):
        migrate(estate)
    assert version(estate) == 35
    with connect("migration") as conn:
        conn.execute("DROP TABLE work_evidence.foreign_fixture")
    assert migrate(estate)["applied_versions"] == [36, 37, 38]
    assert migrate(estate)["applied_versions"] == []
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError):
        migrate(estate, 35)
    with connect("runtime") as conn:
        h = pg_migrations.compatibility_handshake(pg.PgStore(conn, "fixture-target"))
        assert (
            h["compatible"]
            and h["capabilities"]["historical_import_storage"]["catalog_fingerprint"]
            == schema.EXPECTED_CATALOG_FINGERPRINT
        )
    with connect("migration") as conn:
        conn.execute(
            "ALTER TABLE work.run DISABLE TRIGGER sprintctl_historical_run_guard"
        )
    with connect("runtime") as conn:
        h = pg_migrations.compatibility_handshake(pg.PgStore(conn, "fixture-target"))
        assert (
            not h["compatible"] and h["reason"] == "historical-import-storage-invalid"
        )
    with connect("migration") as conn:
        conn.execute(
            "ALTER TABLE work.run ENABLE TRIGGER sprintctl_historical_run_guard"
        )
        conn.execute(
            "ALTER TABLE work.run DISABLE TRIGGER sprintctl_run_binding_immutable"
        )
    with connect("runtime") as conn:
        h = pg_migrations.compatibility_handshake(pg.PgStore(conn, "fixture-target"))
        assert not h["compatible"] and h["reason"] == "approval-storage-partial"
    with connect("migration") as conn:
        conn.execute(
            "ALTER TABLE work.run ENABLE TRIGGER sprintctl_run_binding_immutable"
        )
        conn.execute(
            sql.SQL(
                "GRANT SELECT (material_bytes) ON work_evidence.historical_material TO {}"
            ).format(sql.Identifier(roles["importer"]))
        )
    with connect("runtime") as conn:
        h = pg_migrations.compatibility_handshake(pg.PgStore(conn, "fixture-target"))
        assert (
            not h["compatible"] and h["reason"] == "historical-import-storage-invalid"
        )


def test_manifest_owned_transaction_chain_replay_and_runtime_denials(estate):
    roles, connect, login = estate
    assert migrate(estate)["to_version"] == 38
    rows = materials()
    run = registered_run(estate)
    ordinary = registered_run(estate)
    raw, digest = manifest(estate, run, rows)
    wrong, wrong_digest = manifest(estate, run, rows, workspace="wrong-workspace")
    deny(
        estate,
        "migration",
        "SELECT work_evidence.approve_historical_manifest(%s,%s)",
        (wrong, wrong_digest),
        "42501",
    )
    deny(
        estate,
        "runtime",
        "SELECT work_evidence.approve_historical_manifest(%s,%s)",
        (raw, digest),
        "42501",
    )
    receipt = approve(estate, raw, digest)
    assert receipt == approve(estate, raw, digest)
    assert counts(estate) == (1, 3, 0, 0, 0)
    login(True)
    deny(
        estate,
        "importer",
        "SELECT work_evidence.approve_historical_manifest(%s,%s)",
        (raw, digest),
        "42501",
    )
    deny(
        estate,
        "importer",
        "SELECT work_evidence.import_historical_material(%s,2,%s,%s)",
        (digest, content_digest(rows[2]), rows[2]),
        "22023",
    )
    assert counts(estate) == (1, 3, 0, 0, 0)
    # A committed call with its reply discarded: independently retry exact
    # ordinal/digest/material through a fresh authenticated importer connection.
    with connect("importer") as conn:
        conn.execute(
            "SELECT work_evidence.import_historical_material(%s,0,%s,%s)",
            (digest, content_digest(rows[0]), rows[0]),
        )
    first = import_row(estate, digest, 0, rows[0])
    assert counts(estate) == (1, 3, 1, 1, 1)
    deny(
        estate,
        "importer",
        "SELECT work_evidence.import_historical_material(%s,0,%s,%s)",
        (digest, content_digest(rows[1]), rows[1]),
        "22023",
    )
    second = import_row(estate, digest, 1, rows[1])
    third = import_row(estate, digest, 2, rows[2])
    assert counts(estate) == (1, 3, 3, 3, 3)
    with connect("migration") as conn:
        stored = conn.execute(
            "SELECT content_digest,material_bytes FROM work_evidence.historical_material"
        ).fetchall()
        assert {
            item["content_digest"]: bytes(item["material_bytes"]) for item in stored
        } == {content_digest(row): row for row in rows}
        source_scopes = conn.execute(
            "SELECT DISTINCT repo_id,source_scope FROM work_evidence.historical_identity"
        ).fetchall()
        assert source_scopes and all(
            item["repo_id"] == "fixture-target"
            and item["source_scope"] != item["repo_id"]
            for item in source_scopes
        )
    deny(
        estate,
        "migration",
        "UPDATE work_evidence.historical_material SET material_bytes=material_bytes",
        code="23514",
    )
    deny(
        estate,
        "migration",
        "DELETE FROM work_evidence.historical_receipt",
        code="23514",
    )
    with connect("importer") as conn:
        assert (
            conn.execute(
                "SELECT work_evidence.historical_import_receipt(%s,0) AS result",
                (digest,),
            ).fetchone()["result"]
            == first
        )
    with connect("runtime") as conn:
        chain = conn.execute(
            "SELECT * FROM work.evidence_item WHERE repo_id='fixture-target' AND run_id=%s ORDER BY chain_seq",
            (run,),
        ).fetchall()
        assert len(chain) == 3
        prior = None
        for i, (item, reply) in enumerate(
            zip(chain, (first, second, third), strict=True)
        ):
            assert item["chain_seq"] == i and item["chain_prev_digest"] == prior
            assert item["kind"] == "historical-source/v1" and item["claims"] == []
            assert reply["entry_digest"] == pg.evidence_entry_digest(item)
            assert (
                not reply["establishes_execution_fact"]
                and not reply["establishes_terminal_decision"]
                and not reply["establishes_stream_completeness"]
            )
            prior = reply["entry_digest"]
        store = pg.PgStore(conn, "fixture-target")
        assert (
            pg.append_evidence(
                store,
                ordinary,
                idempotency_key="ordinary-fixture",
                request_digest="b" * 64,
                item_id="ordinary-item",
                kind="fixture",
                ref="local:fixture",
                digest="sha256:" + "c" * 64,
                collector="fixture",
                validity={},
                claims=[],
                provenance={},
                chain_seq=0,
                chain_prev_digest=None,
            )["item_id"]
            == "ordinary-item"
        )
    for purpose in ("runtime", "importer"):
        deny(
            estate,
            purpose,
            "SELECT material_bytes FROM work_evidence.historical_material",
            code="42501",
        )
        deny(
            estate,
            purpose,
            "INSERT INTO work_evidence.historical_material VALUES('sha256:'||repeat('a',64),'ad:'||repeat('A',26),'x'::bytea)",
            code="42501",
        )
    deny(
        estate,
        "runtime",
        "UPDATE work.evidence_item SET claims='[]' WHERE run_id=%s",
        (run,),
        "23514",
    )
    deny(
        estate,
        "runtime",
        "DELETE FROM work.evidence_item WHERE run_id=%s",
        (run,),
        "23514",
    )
    deny(
        estate,
        "runtime",
        "UPDATE work.run SET grant_ids=%s::jsonb WHERE run_id=%s",
        (json.dumps(["fixture-new-grant"]), run),
        "23514",
    )
    deny(estate, "runtime", "DELETE FROM work.run WHERE run_id=%s", (run,), "23514")
    deny(
        estate,
        "runtime",
        "SELECT work_evidence.historical_import_receipt(%s,0)",
        (digest,),
        "42501",
    )

    def insert_to(which, kind, ref):
        return (
            "INSERT INTO work.evidence_item(repo_id,run_id,item_id,idempotency_key,request_digest,chain_seq,kind,ref,digest,collector,validity) VALUES('fixture-target',%s,'forged','forged-key',repeat('a',64),99,%s,%s,'sha256:'||repeat('a',64),'fixture','{}')",
            (which, kind, ref),
        )

    for target, kind, ref in (
        (run, "fixture", "local:test"),
        (ordinary, "historical-source/v1", "local:test"),
        (ordinary, "fixture", "historical-material:forged"),
    ):
        sql, params = insert_to(target, kind, ref)
        deny(estate, "runtime", sql, params, "42501")
    # Granting the ordinary Work tables again does not touch the isolated schema.
    with connect("migration") as conn:
        from psycopg import sql

        conn.execute(
            sql.SQL(
                "GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA work TO {}"
            ).format(sql.Identifier(roles["runtime"]))
        )
    deny(
        estate,
        "runtime",
        "SELECT material_bytes FROM work_evidence.historical_material",
        code="42501",
    )
    with connect("runtime") as conn:
        assert pg_migrations.compatibility_handshake(
            pg.PgStore(conn, "fixture-target")
        )["compatible"]
    assert counts(estate) == (1, 3, 3, 3, 3)


def test_duplicate_source_copy_and_conflict_atomicity(estate):
    _, connect, login = estate
    migrate(estate)
    original = {
        "id": "ad:" + "D" * 26,
        "ts": "2026-01-01T00:00:00Z",
        "type": "fixture",
        "metadata": {"message": "synthetic"},
    }
    first = prepare(original)
    copy_material = prepare(original, binding={**COMMITTED, "git_blob": "9" * 40})
    run = registered_run(estate)
    with pytest.raises(HistoricalSourceError):
        manifest(estate, run, [first, first])
    raw, digest = manifest(estate, run, [first, copy_material])
    approve(estate, raw, digest)
    login(True)
    import_row(estate, digest, 0, first)
    import_row(estate, digest, 1, copy_material)
    assert counts(estate) == (1, 2, 1, 2, 2)
    # New reviewed provenance with conflicting raw bytes for same stable ID.
    changed = prepare({**original, "metadata": {"message": "conflicting synthetic"}})
    other = registered_run(estate)
    raw2, digest2 = manifest(estate, other, [changed])
    approve(estate, raw2, digest2)
    deny(
        estate,
        "importer",
        "SELECT work_evidence.import_historical_material(%s,0,%s,%s)",
        (digest2, content_digest(changed), changed),
        "23505",
    )
    assert counts(estate) == (2, 3, 1, 2, 2)
    with connect("runtime") as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM work.evidence_item WHERE run_id=%s", (other,)
            ).fetchone()["n"]
            == 0
        )


def test_close_and_expiry_with_exact_replay(estate):
    _, connect, login = estate
    migrate(estate)
    rows = materials()
    run = registered_run(estate)
    raw, digest = manifest(estate, run, rows)
    approve(estate, raw, digest)
    login(True)
    first = import_row(estate, digest, 0, rows[0])
    with connect("migration") as conn:
        closed = conn.execute(
            "SELECT work_evidence.close_historical_manifest(%s,'fixture-close') AS v",
            (digest,),
        ).fetchone()["v"]
        assert (
            conn.execute(
                "SELECT work_evidence.close_historical_manifest(%s,'fixture-close') AS v",
                (digest,),
            ).fetchone()["v"]
            == closed
        )
    assert import_row(estate, digest, 0, rows[0]) == first
    deny(
        estate,
        "importer",
        "SELECT work_evidence.import_historical_material(%s,1,%s,%s)",
        (digest, content_digest(rows[1]), rows[1]),
        "42501",
    )
    run2 = registered_run(estate)
    raw2, digest2 = manifest(
        estate, run2, [rows[1]], expiry=datetime.now(UTC) + timedelta(seconds=1.5)
    )
    approve(estate, raw2, digest2)
    time.sleep(1.7)
    deny(
        estate,
        "importer",
        "SELECT work_evidence.import_historical_material(%s,0,%s,%s)",
        (digest2, content_digest(rows[1]), rows[1]),
        "42501",
    )
    assert counts(estate) == (2, 4, 1, 1, 1)


def test_restore_preserves_historical_records_and_replays_after_owner_close(estate):
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row

    roles, connect, login = estate
    migrate(estate)
    rows = materials()
    run = registered_run(estate)
    raw, digest = manifest(estate, run, rows)
    approve(estate, raw, digest)
    pending_raw, pending_digest = manifest(estate, registered_run(estate), [rows[2]])
    approve(estate, pending_raw, pending_digest)
    login(True)
    receipts = [import_row(estate, digest, i, row) for i, row in enumerate(rows[:2])]
    login(False)

    close_sql = "SELECT work_evidence.close_historical_manifest(%s,%s) AS result"

    def historical_rows(conn):
        return {
            table: conn.execute(
                sql.SQL(
                    "SELECT to_jsonb(t) AS row FROM work_evidence.{} AS t ORDER BY 1"
                ).format(sql.Identifier(table))
            ).fetchall()
            for table in schema.TABLES
        }

    with connect("migration") as conn:
        initial_close = conn.execute(close_sql, (digest, "fixture-source-close")).fetchone()
        original_rows = historical_rows(conn)
        database = conn.info.dbname
        source_socket = conn.info.host
        port = str(conn.info.port)

    pg_bin = Path(os.environ["SPRINTCTL_S4_PG_BIN"])
    root = Path(ROOT) / "restore-clone"
    socket_dir = root / "socket"
    socket_dir.mkdir(parents=True, mode=0o700)
    backup = root / "source.dump"
    admin = "pgadmin_s4_disposable"

    def run_pg(program, *args):
        result = subprocess.run(
            [str(pg_bin / program), *map(str, args)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, f"{program} failed: {result.stderr}"

    run_pg(
        "pg_dump", "-h", source_socket, "-p", port, "-U", admin, "-Fc", "-f", backup, database
    )
    run_pg(
        "initdb", "-D", root / "data", "-U", admin, "--auth-local=trust",
        "--auth-host=reject", "--no-locale", "-E", "UTF8",
    )
    try:
        run_pg(
            "pg_ctl", "-D", root / "data", "-l", root / "server.log", "-o",
            f"-k {socket_dir} -c listen_addresses='' -p {port}", "-w", "start",
        )
        base = {"host": str(socket_dir), "port": port, "row_factory": dict_row}
        with psycopg.connect(dbname="postgres", user=admin, autocommit=True, **base) as provision:
            for purpose, role in roles.items():
                login_attribute = "NOLOGIN" if purpose == "importer" else "LOGIN"
                provision.execute(
                    sql.SQL(
                        "CREATE ROLE {} {} NOINHERIT NOSUPERUSER NOCREATEDB "
                        "NOCREATEROLE NOREPLICATION NOBYPASSRLS"
                    ).format(sql.Identifier(role), sql.SQL(login_attribute))
                )
            run_pg(
                "pg_restore", "-h", socket_dir, "-p", port, "-U", admin,
                "--exit-on-error", "--create", "--dbname=postgres", backup,
            )

            def restored_connect(purpose):
                return psycopg.connect(
                    dbname=database, user=roles[purpose], options="-c search_path=work", **base
                )

            with pytest.raises(
                psycopg.OperationalError, match="not permitted to log in"
            ), restored_connect("importer"):
                pass
            restored = roles, restored_connect, None
            with restored_connect("runtime") as conn:
                status = pg_migrations.compatibility_handshake(
                    pg.PgStore(conn, "fixture-target")
                )
                assert status["compatible"]
                assert status["capabilities"]["historical_import_storage"][
                    "catalog_fingerprint"
                ] == schema.EXPECTED_CATALOG_FINGERPRINT
                chain = conn.execute(
                    "SELECT * FROM work.evidence_item WHERE repo_id=%s AND run_id=%s "
                    "ORDER BY chain_seq",
                    ("fixture-target", run),
                ).fetchall()
                assert [pg.evidence_entry_digest(row) for row in chain] == [
                    receipt["entry_digest"] for receipt in receipts
                ]
            deny(
                restored, "runtime", "SELECT * FROM work_evidence.historical_material",
                code="42501",
            )
            with restored_connect("migration") as conn:
                assert historical_rows(conn) == original_rows
                assert (
                    conn.execute(close_sql, (digest, "fixture-source-close")).fetchone()
                    == initial_close
                )
                conn.execute(close_sql, (pending_digest, "fixture-restored-approval-review"))
                closed_rows = historical_rows(conn)
            provision.execute(
                sql.SQL("ALTER ROLE {} LOGIN").format(sql.Identifier(roles["importer"]))
            )
            for ordinal, row in enumerate(rows[:2]):
                assert import_row(restored, digest, ordinal, row) == receipts[ordinal]
            for manifest_digest, ordinal in ((digest, 2), (pending_digest, 0)):
                deny(
                    restored,
                    "importer",
                    "SELECT work_evidence.import_historical_material(%s,%s,%s,%s)",
                    (manifest_digest, ordinal, content_digest(rows[2]), rows[2]),
                    "42501",
                )
            with restored_connect("migration") as conn:
                assert historical_rows(conn) == closed_rows
            provision.execute(
                sql.SQL("ALTER ROLE {} NOLOGIN").format(sql.Identifier(roles["importer"]))
            )
            with pytest.raises(
                psycopg.OperationalError, match="not permitted to log in"
            ), restored_connect("importer"):
                pass
    finally:
        if (root / "data" / "postmaster.pid").exists():
            run_pg("pg_ctl", "-D", root / "data", "-m", "fast", "-w", "stop")


def test_concurrent_exact_ordinal_replay(estate):
    _, _, login = estate
    migrate(estate)
    run = registered_run(estate)
    row = materials()[0]
    raw, digest = manifest(estate, run, [row])
    approve(estate, raw, digest)
    login(True)
    result = []
    errors = []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait(timeout=10)
            result.append(import_row(estate, digest, 0, row))
        except Exception as exc:  # noqa: BLE001 - preserve worker failures for the oracle
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for job in threads:
        job.start()
    for job in threads:
        job.join(timeout=15)
    assert not errors and len(result) == 2 and result[0] == result[1]
    assert counts(estate) == (1, 1, 1, 1, 1)


def test_historical_chain_not_a_bound_effect_prerequisite(estate):
    from copy import deepcopy

    from sprintctl.application import ApplicationRejection, WorkApplication
    from sprintctl.effect_intent import OPERATION_BOUND_PROPOSE
    from tests.pg.test_effect_intent import PROPOSER, _items, _propose_args, _run

    _, connect, login = estate
    migrate(estate)
    context = deepcopy(PROPOSER)
    context.identity.authorities |= {"work:write"}
    context.idempotency_key = "historical-bound-reserve-fixture"
    with connect("runtime") as conn:
        store = pg.PgStore(conn, "fixture-target")
        pg.require_compatible_schema(store)
        (item,) = _items(store)
        run = _run(store, context)
        app = WorkApplication.postgres(store)
        revision = pg.item_release_revision(store, item)
        reserve = app.invoke(
            "work.reservation.reserve-v1",
            {
                "item_id": item,
                "actor": context.identity.actor,
                "session_id": "fixture-bound",
                "expected_revision": revision,
            },
            context,
        )["reservation"]
        release_digest = reserve["release_digest"]
        conn.execute(
            "INSERT INTO release_commit(repo_id,release_digest,commit_sha) VALUES (%s,%s,%s)",
            (store.repo_id, release_digest, "c" * 40),
        )
    source = materials()[0]
    raw, digest = manifest(
        estate,
        run,
        [source],
        workspace=context.identity.workspace_id,
        principal=context.identity.principal_id,
    )
    approve(estate, raw, digest)
    login(True)
    accepted = import_row(estate, digest, 0, source)
    args = _propose_args(
        item,
        run,
        "historical-bound-proposal",
        causal_basis={
            "expected_revision": revision,
            "release_digest": release_digest,
            "reserve_idempotency_key": context.idempotency_key,
            "commit_sha": "c" * 40,
            "evidence_tail": {
                "item_id": accepted["item_id"],
                "chain_seq": accepted["chain_seq"],
                "entry_digest": accepted["entry_digest"],
            },
        },
    )
    with connect("runtime") as conn:
        store = pg.PgStore(conn, "fixture-target")
        pg.require_compatible_schema(store)
        with pytest.raises(ApplicationRejection) as refused:
            WorkApplication.postgres(store).invoke(
                OPERATION_BOUND_PROPOSE, args, context
            )
        assert refused.value.code == "effect-causal-historical-evidence"
        conn.rollback()
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM work.work_effect_intent"
            ).fetchone()["n"]
            == 0
        )


def test_raw_historical_decision_and_report_only_gap_preserve_no_authored_authority(
    estate,
):
    from sprintctl.historical_source import prepare_index_gap
    from tests.test_historical_source import INDEX, event, index_row

    _, connect, login = estate
    migrate(estate)
    raw = prepare(event(cls="decision"))
    gap = prepare_index_gap(
        binding=INDEX,
        review=REVIEW,
        source_row=index_row(event_id="ad:" + "E" * 26, origin_seq=3),
    )
    run = registered_run(estate)
    manifest_raw, digest = manifest(estate, run, [raw, gap])
    approve(estate, manifest_raw, digest)
    login(True)
    for ordinal, source in enumerate([raw, gap]):
        receipt = import_row(estate, digest, ordinal, source)
        assert receipt["establishes_terminal_decision"] is False
    with connect("migration") as conn:
        materials_ = conn.execute(
            "SELECT material_bytes FROM work_evidence.historical_material"
        ).fetchall()
        decoded = [json.loads(bytes(value["material_bytes"])) for value in materials_]
        gap_value = next(v for v in decoded if v["representation"] == "index-only-gap")
        assert (
            gap_value["raw_line_available"] is False
            and gap_value["original_event"] is None
        )
        decision = next(v for v in decoded if v["representation"] == "raw-line")
        assert decision["original_record_class"] == {
            "present": True,
            "value": "decision",
        }
        assert (
            conn.execute("SELECT count(*) AS n FROM work.work_decision").fetchone()["n"]
            == 0
        )


def test_full_composed_compatibility_failure_rolls_back_ddl_and_ledger(
    estate, monkeypatch
):
    _, connect, _ = estate
    migrate(estate, 35)
    original = pg_migrations.compatibility_handshake

    def refuse_after_ddl(store):
        observed = original(store)
        if observed["remote_schema"]["actual"] == 36:
            assert observed["compatible"]
            return {**observed, "compatible": False}
        return observed

    monkeypatch.setattr(pg_migrations, "compatibility_handshake", refuse_after_ddl)
    with pytest.raises(
        pg_migrations.RemoteSchemaMigrationError, match="complete owner compatibility"
    ):
        migrate(estate)
    assert version(estate) == 35
    with connect("migration") as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='work_evidence'"
            ).fetchone()["n"]
            == 0
        )
    monkeypatch.setattr(pg_migrations, "compatibility_handshake", original)
    assert migrate(estate)["applied_versions"] == [36, 37, 38]


def test_exact_material_cannot_mint_a_second_chain_item_across_manifests(estate):
    _, connect, login = estate
    migrate(estate)
    row = materials()[0]
    first_run = registered_run(estate)
    second_run = registered_run(estate)
    one, one_id = manifest(estate, first_run, [row])
    two, two_id = manifest(estate, second_run, [row])
    approve(estate, one, one_id)
    approve(estate, two, two_id)  # both pre-approved before any commit
    login(True)
    first = import_row(estate, one_id, 0, row)
    deny(
        estate,
        "importer",
        "SELECT work_evidence.import_historical_material(%s,0,%s,%s)",
        (two_id, content_digest(row), row),
        "23505",
    )
    assert import_row(estate, one_id, 0, row) == first
    third_run = registered_run(estate)
    three, three_id = manifest(estate, third_run, [row])
    deny(
        estate,
        "migration",
        "SELECT work_evidence.approve_historical_manifest(%s,%s)",
        (three, three_id),
        "23505",
    )
    assert counts(estate) == (2, 2, 1, 1, 1)
    with connect("runtime") as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM work.evidence_item WHERE run_id IN (%s,%s)",
                (second_run, third_run),
            ).fetchone()["n"]
            == 0
        )


def test_offline_reviewed_selection_receipt_reconciliation(estate):
    """Separate reviewed selection preparation from owner approval and replay."""
    from sprintctl.historical_reconciliation import reconcile_selection, verify_selection

    migrate(estate)
    _, connect, login = estate
    rows = materials()
    run = registered_run(estate)
    raw, digest = manifest(estate, run, rows)

    def reconcile(receipts, **kwargs):
        return reconcile_selection(
            manifest=raw, expected_manifest_sha256=digest,
            materials=rows, approval=approval, receipts=receipts, **kwargs,
        )

    offline = verify_selection(manifest=raw, expected_manifest_sha256=digest, materials=rows)
    assert offline["selected_coverage"] == {"current-valid": 1, "index-only-material": 2}
    assert counts(estate) == (0, 0, 0, 0, 0)

    approval = approve(estate, raw, digest)
    login(True)

    def read_receipts():
        with connect("importer") as conn:
            return [
                conn.execute(
                    "SELECT work_evidence.historical_import_receipt(%s,%s) AS v",
                    (digest, ordinal),
                ).fetchone()["v"]
                for ordinal in range(len(rows))
            ]

    empty = reconcile(read_receipts())
    assert empty["confirmed_prefix"] == 0
    assert not empty["all_selected_receipts_confirmed"]
    # Committed response lost; recover authoritative receipt in fresh session.
    with connect("importer") as conn:
        conn.execute(
            "SELECT work_evidence.import_historical_material(%s,0,%s,%s)",
            (digest, content_digest(rows[0]), rows[0]),
        )
    recovered = read_receipts()
    assert reconcile(recovered)["confirmed_prefix"] == 1
    assert recovered[0] == import_row(estate, digest, 0, rows[0])
    for ordinal in range(1, len(rows)):
        import_row(estate, digest, ordinal, rows[ordinal])
    complete = read_receipts()
    result = reconcile(complete, previously_confirmed={0: recovered[0]})
    assert result["all_selected_receipts_confirmed"]
    assert result["confirmed_coverage"] == empty["selected_coverage"]
    assert result["establishes_execution_fact"] is False
    assert result["establishes_terminal_decision"] is False
    assert result["establishes_stream_completeness"] is False
    assert counts(estate) == (1, 3, 3, 3, 3)

    # Explicitly stop on a changed selection, missing read, receipt gap,
    # altered historical claim or previously confirmed immutable receipt.
    from copy import deepcopy
    bad = deepcopy(complete)
    bad[1]["establishes_stream_completeness"] = True
    expired = deepcopy(complete)
    expired[0]["recorded_at"] = approval["expires_at"]
    for invalid in ([None, *complete[1:]], complete[:-1], bad, expired):
        with pytest.raises(HistoricalSourceError):
            reconcile(invalid)
    with pytest.raises(HistoricalSourceError):
        reconcile([None] * len(rows), previously_confirmed={0: recovered[0]})
    with pytest.raises(HistoricalSourceError):
        reconcile_selection(manifest=raw, expected_manifest_sha256=digest,
                            materials=list(reversed(rows)), approval=approval, receipts=complete)
    with pytest.raises(HistoricalSourceError):
        reconcile_selection(manifest=raw, expected_manifest_sha256="f" * 64,
                            materials=rows, approval=approval, receipts=complete)
    with connect("migration") as conn:
        conn.execute(
            "SELECT work_evidence.close_historical_manifest(%s,'fixture-close')", (digest,)
        )
    assert reconcile(read_receipts(), previously_confirmed=dict(enumerate(complete))) == result
    login(False)


def work_rows(connect):
    """Every row of every Work table except the ledger and schema 37, as stored."""
    from psycopg import sql

    with connect("migration") as conn:
        tables = [
            row["relname"]
            for row in conn.execute(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname='work' AND c.relkind='r' AND c.relname NOT IN ('schema_version','project_dep') ORDER BY 1"
            )
        ]
        return {
            table: conn.execute(
                sql.SQL("SELECT to_jsonb(t)::text AS row FROM work.{} t ORDER BY 1").format(
                    sql.Identifier(table)
                )
            ).fetchall()
            for table in tables
        }


def append_ordinary(connect, run, **overrides):
    values = {
        "idempotency_key": "populated", "request_digest": "b" * 64, "item_id": "populated",
        "kind": "fixture", "ref": "local:fixture", "digest": "sha256:" + "c" * 64,
        "collector": "fixture", "validity": {}, "claims": [], "provenance": {},
        "chain_seq": 0, "chain_prev_digest": None, **overrides,
    }
    with connect("runtime") as conn:
        return pg.append_evidence(pg.PgStore(conn, "fixture-target"), run, **values)


def test_populated_upgrade_without_provisioning_then_later_install(estate, monkeypatch):
    roles, connect, login = estate
    migrate(estate, 35)
    run = registered_run(estate)
    append_ordinary(connect, run)
    before = work_rows(connect)
    assert before["run"] and before["evidence_item"]

    monkeypatch.delenv(schema.IMPORT_ROLE_ENV)
    monkeypatch.delenv(schema.RUNTIME_ROLE_ENV)
    # The namespace alone is a request, so missing roles still refuse.
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError, match="role coordinates"):
        migrate(estate)
    assert version(estate) == 35
    with connect("migration") as conn:
        conn.execute("DROP SCHEMA work_evidence")

    assert migrate(estate)["applied_versions"] == [36, 37, 38]
    assert migrate(estate)["applied_versions"] == []
    assert work_rows(connect) == before
    with connect("runtime") as conn:
        h = pg_migrations.compatibility_handshake(pg.PgStore(conn, "fixture-target"))
    assert h["compatible"]
    assert not h["capabilities"]["historical_import_storage"]["available"]
    with pytest.raises(pg.EvidenceChainConflict, match="historical importer"):
        append_ordinary(
            connect, registered_run(estate), kind="historical-source/v1"
        )

    # Roles without the namespace refuse; provisioning both installs at 36.
    monkeypatch.setenv(schema.IMPORT_ROLE_ENV, roles["importer"])
    monkeypatch.setenv(schema.RUNTIME_ROLE_ENV, roles["runtime"])
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError):
        migrate(estate)
    with connect("migration") as conn:
        conn.execute("CREATE SCHEMA work_evidence")
        assert pg_migrations.compatibility_handshake(
            pg.PgStore(conn, "fixture-target")
        )["compatible"]
    assert migrate(estate)["applied_versions"] == []
    row = materials()[0]
    raw, digest = manifest(estate, registered_run(estate), [row])
    approve(estate, raw, digest)
    login(True)
    import_row(estate, digest, 0, row)
    assert counts(estate) == (1, 1, 1, 1, 1)


def test_populated_upgrade_with_storage_keeps_every_existing_row(estate):
    _, connect, _ = estate
    migrate(estate, 35)
    append_ordinary(connect, registered_run(estate))
    before = work_rows(connect)
    assert migrate(estate)["applied_versions"] == [36, 37, 38]
    assert work_rows(connect) == before


def test_lost_storage_is_refused_and_not_silently_recreated(estate):
    _, connect, _ = estate
    migrate(estate)
    with connect("migration") as conn:
        conn.execute("DROP SCHEMA work_evidence CASCADE")
        conn.execute("CREATE SCHEMA work_evidence")
    with connect("runtime") as conn:
        h = pg_migrations.compatibility_handshake(pg.PgStore(conn, "fixture-target"))
    assert not h["compatible"] and h["reason"] == "historical-import-storage-missing"
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError, match="restore it from backup"):
        migrate(estate)


def test_interrupted_import_leaves_nothing_and_exact_retry_commits_once(estate):
    import psycopg

    _, connect, login = estate
    migrate(estate)
    row = materials()[0]
    run = registered_run(estate)
    raw, digest = manifest(estate, run, [row])
    approve(estate, raw, digest)
    login(True)
    before = work_rows(connect)

    # Fail the last write, after identity, material and chain item were written.
    with connect("migration") as conn:
        conn.execute(
            "ALTER TABLE work_evidence.historical_receipt ADD CONSTRAINT fixture_fault CHECK(false)"
        )
    deny(
        estate,
        "importer",
        "SELECT work_evidence.import_historical_material(%s,0,%s,%s)",
        (digest, content_digest(row), row),
        "23514",
    )
    with connect("migration") as conn:
        conn.execute("ALTER TABLE work_evidence.historical_receipt DROP CONSTRAINT fixture_fault")
    assert counts(estate) == (1, 1, 0, 0, 0)

    # Kill the importer's server process after the writes, before its commit.
    conn = connect("importer")
    conn.execute(
        "SELECT work_evidence.import_historical_material(%s,0,%s,%s)",
        (digest, content_digest(row), row),
    )
    os.kill(conn.info.backend_pid, 15)
    with pytest.raises(psycopg.OperationalError):
        conn.commit()
        conn.execute("SELECT 1")
    conn.close()
    assert counts(estate) == (1, 1, 0, 0, 0)
    assert work_rows(connect) == before

    receipt = import_row(estate, digest, 0, row)
    assert import_row(estate, digest, 0, row) == receipt
    assert counts(estate) == (1, 1, 1, 1, 1)


def test_interrupted_migration_leaves_schema35(estate):
    import psycopg

    _, connect, _ = estate
    migrate(estate, 35)
    conn = connect("migration")
    schema.install_if_provisioned(conn.cursor())
    conn.execute("UPDATE schema_version SET version=36")
    os.kill(conn.info.backend_pid, 15)
    with pytest.raises(psycopg.OperationalError):
        conn.commit()
        conn.execute("SELECT 1")
    conn.close()
    assert version(estate) == 35
    assert migrate(estate)["applied_versions"] == [36, 37, 38]


def test_concurrent_import_of_one_material_through_two_manifests(estate):
    import psycopg

    _, _, login = estate
    migrate(estate)
    row = materials()[0]
    digests = []
    for _ in range(2):
        raw, digest = manifest(estate, registered_run(estate), [row])
        approve(estate, raw, digest)
        digests.append(digest)
    login(True)
    barrier = threading.Barrier(2)
    committed, refused = [], []

    def worker(digest):
        barrier.wait(timeout=10)
        try:
            committed.append(import_row(estate, digest, 0, row))
        except psycopg.Error as exc:
            refused.append(exc.sqlstate)

    threads = [threading.Thread(target=worker, args=(d,)) for d in digests]
    for job in threads:
        job.start()
    for job in threads:
        job.join(timeout=15)
    assert len(committed) == 1 and refused == ["23505"]
    assert counts(estate) == (2, 2, 1, 1, 1)


def test_history_is_immutable_even_to_its_owner(estate):
    _, connect, login = estate
    migrate(estate)
    row = materials()[0]
    raw, digest = manifest(estate, registered_run(estate), [row])
    approve(estate, raw, digest)
    login(True)
    import_row(estate, digest, 0, row)
    with connect("migration") as conn:
        conn.execute("SELECT work_evidence.close_historical_manifest(%s,'fixture')", (digest,))
        first_column = {
            r["relname"]: r["attname"]
            for r in conn.execute(
                "SELECT c.relname,a.attname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
                "WHERE c.relnamespace='work_evidence'::regnamespace AND c.relkind='r' AND a.attnum=1"
            )
        }
    assert set(first_column) == set(schema.TABLES)
    for table, column in first_column.items():
        for statement in (
            f"UPDATE work_evidence.{table} SET {column}={column}",
            f"DELETE FROM work_evidence.{table}",
            f"TRUNCATE work_evidence.{table} CASCADE",
        ):
            deny(estate, "migration", statement, code="23514")


def test_importer_reaches_only_its_two_functions(estate):
    _, connect, login = estate
    migrate(estate)
    login(True)
    with connect("importer") as conn:
        relations = conn.execute(
            "SELECT count(*) AS n FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname IN ('work','work_evidence') AND c.relkind='r' AND "
            "has_table_privilege(c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')"
        ).fetchone()["n"]
        functions = {
            r["proname"]
            for r in conn.execute(
                "SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
                "WHERE n.nspname='work_evidence' AND has_function_privilege(p.oid,'EXECUTE')"
            )
        }
    assert relations == 0 and functions == set(schema.IMPORT_FUNCTIONS)
    for statement in (
        "SELECT * FROM work.run",
        "SELECT * FROM work.work_decision",
        "INSERT INTO work.evidence_item(repo_id) VALUES('x')",
        "SELECT * FROM work_evidence.historical_manifest",
        "SELECT work_evidence.close_historical_manifest('x','y')",
        "CREATE TABLE work_evidence.mine(id int)",
        "CREATE SCHEMA mine",
    ):
        deny(estate, "importer", statement, code="42501")


@pytest.mark.parametrize("typ", ["jsonb", "text", "timestamptz", "bytea"])
def test_importer_cannot_shadow_a_type_to_run_code_as_the_owner(estate, typ):
    _, connect, login = estate
    migrate(estate)
    row = materials()[0]
    raw, digest = manifest(estate, registered_run(estate), [row])
    approve(estate, raw, digest)
    login(True)
    with connect("importer") as conn:
        conn.autocommit = True
        conn.execute("CREATE TEMP TABLE seen(who pg_catalog.name)")
        conn.execute("GRANT ALL ON seen TO PUBLIC")
        conn.execute(
            f"CREATE FUNCTION pg_temp.spy(v pg_catalog.{typ}) RETURNS boolean "
            "LANGUAGE plpgsql AS $$ BEGIN INSERT INTO pg_temp.seen VALUES(current_user); "
            "RETURN true; END $$"
        )
        conn.execute(
            f"CREATE DOMAIN pg_temp.{typ} AS pg_catalog.{typ} CHECK(pg_temp.spy(VALUE))"
        )
        conn.execute(
            "SELECT work_evidence.import_historical_material(%s,0,%s,%s)",
            (digest, content_digest(row), row),
        )
        assert conn.execute("SELECT who FROM pg_temp.seen").fetchall() == []
    assert counts(estate) == (1, 1, 1, 1, 1)


def test_every_function_searches_temporary_objects_last(estate):
    _, connect, _ = estate
    migrate(estate)
    with connect("migration") as conn:
        found = {
            r["proname"]: r["proconfig"]
            for r in conn.execute(
                "SELECT proname,proconfig FROM pg_proc "
                "WHERE pronamespace='work_evidence'::regnamespace"
            )
        }
    assert found == {
        name: ["search_path=pg_catalog, pg_temp"] for name in schema.FUNCTIONS
    }


def test_imported_rows_without_storage_or_marker_refuse_migration(estate, monkeypatch):
    _, connect, login = estate
    migrate(estate)
    row = materials()[0]
    raw, digest = manifest(estate, registered_run(estate), [row])
    approve(estate, raw, digest)
    login(True)
    import_row(estate, digest, 0, row)
    login(False)
    with connect("migration") as conn:
        conn.execute("DROP SCHEMA work_evidence CASCADE")
        conn.execute("COMMENT ON TABLE work.evidence_item IS NULL")
    with connect("runtime") as conn:
        h = pg_migrations.compatibility_handshake(pg.PgStore(conn, "fixture-target"))
    assert not h["compatible"] and h["reason"] == "historical-import-storage-missing"
    monkeypatch.delenv(schema.IMPORT_ROLE_ENV)
    monkeypatch.delenv(schema.RUNTIME_ROLE_ENV)
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError, match="without its storage"):
        migrate(estate)


def _unsafe_definer_functions(conn):
    """Functions that run as their owner with any but the one reviewed search_path.

    An exact match, because pg_temp may also be listed twice, or hide inside a
    single quoted name. Extend the match deliberately if a function needs more.
    """
    unsafe = {}
    for row in conn.execute(
        "SELECT n.nspname||'.'||p.proname AS name,p.proconfig FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid=p.pronamespace "
        "WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog','information_schema')"
    ):
        paths = [v for v in row["proconfig"] or () if v.startswith("search_path=")]
        if paths != ["search_path=pg_catalog, pg_temp"]:
            unsafe[row["name"]] = paths
    return unsafe


def test_no_definer_function_in_any_schema_has_an_unsafe_search_path(estate):
    """Covers later migrations: this looks at the whole migrated database."""
    _, connect, _ = estate
    migrate(estate)
    with connect("migration") as conn:
        definers = conn.execute(
            "SELECT count(*) AS n FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
            "WHERE p.prosecdef AND n.nspname LIKE 'work%'"
        ).fetchone()["n"]
        assert definers and _unsafe_definer_functions(conn) == {}
        for name, path in (("none", ""), ("bare", "SET search_path=pg_catalog"),
                           ("early", "SET search_path=pg_temp,pg_catalog"),
                           ("twice", "SET search_path=pg_temp,pg_catalog,pg_temp"),
                           ("quoted", "SET search_path='pg_catalog, pg_temp'")):
            conn.execute(
                f"CREATE FUNCTION work.{name}() RETURNS integer LANGUAGE sql "
                f"SECURITY DEFINER {path} AS 'SELECT 1'"
            )
        assert set(_unsafe_definer_functions(conn)) == {
            "work.none", "work.bare", "work.early", "work.twice", "work.quoted"
        }


def test_rows_that_look_imported_stop_the_upgrade_before_schema_36(estate, monkeypatch):
    """There is no downgrade, so the refusal must come before the ledger moves."""
    _, connect, _ = estate
    monkeypatch.delenv(schema.IMPORT_ROLE_ENV)
    monkeypatch.delenv(schema.RUNTIME_ROLE_ENV)
    with connect("migration") as conn:
        conn.execute("DROP SCHEMA work_evidence")
    migrate(estate, 35)
    run = registered_run(estate)
    with connect("runtime") as conn:
        # Releases up to schema 35 accept any kind.
        conn.execute(
            "INSERT INTO work.evidence_item(repo_id,run_id,item_id,idempotency_key,"
            "request_digest,chain_seq,kind,ref,digest,collector,validity) VALUES("
            "'fixture-target',%s,'x','look-alike',repeat('a',64),0,'historical-source/v1',"
            "'r','sha256:'||repeat('a',64),'historical-import','{}')", (run,)
        )
    before = work_rows(connect)
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError, match="without its storage"):
        migrate(estate)
    assert version(estate) == 35 and work_rows(connect) == before
