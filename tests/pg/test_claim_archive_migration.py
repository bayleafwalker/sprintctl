"""Schema 8 to current on a populated database: claim rows survive as audit only."""
import uuid

import pytest

from sprintctl import pg
from tests.pg._shared import _PG_URL, PG_MARKS, assert_disposable_connection, dict_row, psycopg

pytestmark = PG_MARKS

REPOS = ("itest-claim-archive-a", "itest-claim-archive-b")
KEPT_COLUMNS = (
    "repo_id, id, work_item_id, agent, claim_type, exclusive, created_at, expires_at, "
    "heartbeat, branch, commit_sha, runtime_session_id, hostname, pid, status, lease_epoch"
)


def _insert_claim(cur, repo_id, item_id, agent, *, status, epoch):
    cur.execute(
        "INSERT INTO claim (repo_id, work_item_id, agent, expires_at, claim_token, status, "
        "lease_epoch, branch, commit_sha, runtime_session_id, hostname, pid) "
        "VALUES (%s, %s, %s, '2026-07-01T00:00:00Z', %s, %s, %s, 'feature/x', 'abc123', 's-1', 'host', 42)",
        (repo_id, item_id, agent, f"token-{uuid.uuid4().hex}", status, epoch),
    )


@pytest.fixture
def schema8():
    """A database as schema 8 left it, with work and claims from two repositories."""
    conn = psycopg.connect(_PG_URL, row_factory=dict_row)
    assert_disposable_connection(conn)
    name = "claim_archive_" + uuid.uuid4().hex
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{name}"')
            cur.execute(f'SET search_path TO "{name}"')
            cur.execute(pg.PG_DDL)
            for version in range(2, 9):
                getattr(pg, f"_apply_schema_version_{version}")(cur)
            cur.execute("UPDATE schema_version SET version = 8")
            for repo_id in REPOS:
                cur.execute(
                    "INSERT INTO sprint (repo_id, aggregate_uuid, name, status) "
                    "VALUES (%s, gen_random_uuid(), 'legacy', 'active') RETURNING id",
                    (repo_id,),
                )
                sprint_id = cur.fetchone()["id"]
                cur.execute(
                    "INSERT INTO track (repo_id, sprint_id, name) VALUES (%s, %s, 'legacy') RETURNING id",
                    (repo_id, sprint_id),
                )
                track_id = cur.fetchone()["id"]
                for number in range(3):
                    cur.execute(
                        "INSERT INTO work_item (repo_id, aggregate_uuid, sprint_id, track_id, title) "
                        "VALUES (%s, gen_random_uuid(), %s, %s, %s) RETURNING id",
                        (repo_id, sprint_id, track_id, f"item {number}"),
                    )
                    item_id = cur.fetchone()["id"]
                    _insert_claim(cur, repo_id, item_id, f"old-{number}", status="expired", epoch=1)
                    _insert_claim(cur, repo_id, item_id, f"live-{number}", status="active", epoch=2)
        conn.commit()
        yield conn, name
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SET search_path TO public")
            cur.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
        conn.commit()
        conn.close()


def _rows(conn, relation, columns=KEPT_COLUMNS):
    with conn.cursor() as cur:
        cur.execute(f"SELECT {columns} FROM {relation} ORDER BY repo_id, id")
        return cur.fetchall()


@pytest.mark.parametrize("already_archived", [False, True], ids=["from-8", "from-9-with-a-later-claim"])
def test_populated_upgrade_keeps_every_claim_row_and_no_token(schema8, already_archived):
    conn, name = schema8
    if already_archived:
        with conn.cursor() as cur:
            pg._apply_schema_version_9(cur)
            cur.execute("UPDATE schema_version SET version = 9")
            cur.execute("SELECT id FROM work_item WHERE repo_id = %s LIMIT 1", (REPOS[0],))
            _insert_claim(cur, REPOS[0], cur.fetchone()["id"], "straggler", status="active", epoch=3)
        conn.commit()
    claims = _rows(conn, "claim")
    items = _rows(conn, "work_item", "repo_id, id, title, status")
    assert len(claims) == 12 + already_archived

    store = pg.PgStore(conn, REPOS[0])
    pg.migrate_schema(store)
    assert pg.migrate_schema(store)["applied_versions"] == []

    with conn.cursor() as cur:
        cur.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND column_name IN ('claim_token', 'lease_epoch')",
            (name,),
        )
        secret_era = {(row["table_name"], row["column_name"]) for row in cur.fetchall()}
        cur.execute("SELECT to_regclass('claim') AS live, count(claim_token) AS tokens FROM claim_history")
        assert cur.fetchone() == {"live": None, "tokens": 0}
    assert _rows(conn, "claim_history") == claims
    assert _rows(conn, "work_item", "repo_id, id, title, status") == items
    # Audit relations only: nothing that coordinates work carries either column.
    assert secret_era == {
        ("claim_history", "claim_token"),
        ("claim_history", "lease_epoch"),
        ("terminal_recovery_ledger", "lease_epoch"),
    }
