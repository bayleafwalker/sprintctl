"""PostgreSQL integration tests: remote-backfill --append, its check and its undo.

The source has the first schema's tables, as a database that was left behind
before decisions existed. The destination is a second schema at the oldest
version a migration can stop at, and at the current one.
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest
from click.testing import CliRunner

from sprintctl import history_append
from tests.pg._shared import (
    PG_MARKS, _PG_URL, assert_disposable_connection, cli, contracts, dict_row, json, pg, pg_migrations,
    psycopg, uuid,
)

pytestmark = PG_MARKS

REPO = "old-repo"
OTHER = "other-repo"
OLD = "2020-01-02T03:04:05.678901+00:00"


def _url(schema):
    return f"{_PG_URL}{'&' if '?' in _PG_URL else '?'}options=-csearch_path%3D{schema}"


@pytest.fixture
def schemas():
    admin = psycopg.connect(_PG_URL, row_factory=dict_row, autocommit=True)
    assert_disposable_connection(admin)
    names, connections = [], []

    def make(label):
        name = f"append_{label}_{uuid.uuid4().hex[:12]}"
        admin.execute(f'CREATE SCHEMA "{name}"')
        names.append(name)
        return name

    def connect(name):
        conn = psycopg.connect(_url(name), row_factory=dict_row)
        connections.append(conn)
        return conn

    yield make, connect
    for conn in connections:
        conn.close()
    for name in names:
        admin.execute(f'DROP SCHEMA "{name}" CASCADE')
    admin.close()


def _sprint(cur, repo, number, name, status="planned"):
    cur.execute(
        "INSERT INTO sprint (repo_id, id, name, goal, status, created_at, aggregate_uuid) "
        "OVERRIDING SYSTEM VALUE VALUES (%s, %s, %s, 'g', %s, %s, %s)",
        (repo, number, name, status, OLD, str(uuid.uuid4())),
    )
    cur.execute(
        "INSERT INTO track (repo_id, id, sprint_id, name, created_at) "
        "OVERRIDING SYSTEM VALUE VALUES (%s, %s, %s, 'eng', %s)", (repo, number, number, OLD))


def _item(cur, repo, number, sprint, status):
    cur.execute(
        "INSERT INTO work_item (repo_id, id, sprint_id, track_id, title, description, status, priority, "
        "created_at, updated_at, aggregate_uuid) OVERRIDING SYSTEM VALUE "
        "VALUES (%s, %s, %s, %s, %s, '[1,  2] kept as text', %s, 3, %s, %s, %s)",
        (repo, number, sprint, sprint, f"item {number}", status, OLD, OLD, str(uuid.uuid4())),
    )


def _event(cur, repo, number, sprint, item, kind, payload):
    cur.execute(
        "INSERT INTO event (repo_id, id, sprint_id, work_item_id, source_type, actor, event_type, payload, "
        "created_at) OVERRIDING SYSTEM VALUE VALUES (%s, %s, %s, %s, 'actor', 'someone', %s, %s, %s)",
        (repo, number, sprint, item, kind, json.dumps(payload), OLD),
    )


def _fill_source(conn):
    with conn.cursor() as cur:
        cur.execute(pg.PG_DDL)
        _sprint(cur, REPO, 7, "old backlog")
        _sprint(cur, REPO, 9, "old closed", "closed")
        _sprint(cur, OTHER, 8, "not asked for")
        _item(cur, REPO, 11, 7, "pending")
        _item(cur, REPO, 12, 7, "done")
        _item(cur, REPO, 13, 9, "done")
        _item(cur, OTHER, 14, 8, "pending")
        _event(cur, REPO, 21, 7, 11, "backlog-refinement", {"summary": "refined", "nested": {"b": [1, None]}})
        _event(cur, REPO, 22, 9, None, "sprint-close-boundary",
               {"previous_status": "active", "status": "closed"})
        cur.execute(
            "INSERT INTO ref (repo_id, id, work_item_id, ref_type, url, label, created_at) "
            "OVERRIDING SYSTEM VALUE VALUES (%s, 31, 11, 'doc', 'docs/a.md', 'plan', %s)", (REPO, OLD))
        cur.execute(
            "INSERT INTO dep (repo_id, id, item_id, blocked_item_id, created_at) "
            "OVERRIDING SYSTEM VALUE VALUES (%s, 41, 12, 11, %s)", (REPO, OLD))
        cur.execute(
            "INSERT INTO claim (repo_id, id, work_item_id, agent, created_at, expires_at, heartbeat, claim_token, "
            "status) OVERRIDING SYSTEM VALUE VALUES (%s, 51, 12, 'holder', %s, %s, %s, 'old-token', 'expired')",
            (REPO, OLD, OLD, OLD))
        cur.execute("INSERT INTO ingest_repo_cursor VALUES (%s, 3)", (REPO,))
    conn.commit()


SOURCE_COUNTS = {"sprint": 2, "track": 2, "work_item": 3, "event": 2, "ref": 1, "dep": 1, "claim_history": 1}


class World:
    def __init__(self, make, connect, version):
        self.source, self.dest = make("src"), make("dst")
        self.source_conn, self.conn = connect(self.source), connect(self.dest)
        self._connect = connect
        self.store = self.new_store()
        pg_migrations.migrate_schema(self.store, target_version=version)
        # The repository has been in use since it moved, next to another one.
        # Its ids overlap those of the source.
        for repo in (OTHER, REPO):
            store = pg.PgStore(self.conn, repo)
            for n in range(8):
                sprint = pg.create_sprint(store, f"current {n}", "G", status="planned")
                track = pg.get_or_create_track(store, sprint, "eng")
                item = pg.create_work_item(store, sprint, track, f"current item {n}")
                pg.create_event(store, sprint, "a", "note", source_type="actor", work_item_id=item,
                                payload={"summary": "current"})
        self.current_item = item
        _fill_source(self.source_conn)

    def new_store(self):
        return pg.PgStore(self._connect(self.dest), REPO)

    def run(self, *args, ok=True):
        result = CliRunner().invoke(cli, [
            "remote-backfill", "--repo-id", REPO, "--source-url", _url(self.source),
            "--url", _url(self.dest), "--yes", "--json", *args])
        assert (result.exit_code == 0) is ok, result.output
        return json.loads(result.output) if ok else result.output

    def query(self, sql, *params):
        rows = self.conn.execute(sql, params).fetchall()
        self.conn.rollback()
        return rows

    def everything(self):
        """Every row of every table of the destination."""
        tables = self.query("SELECT table_name FROM information_schema.tables "
                            "WHERE table_schema = current_schema() ORDER BY 1")
        return {t["table_name"]: sorted(
            str(sorted(row.items())) for row in self.query(f'SELECT * FROM "{t["table_name"]}"')) for t in tables}

    def sequences(self):
        return self.query("SELECT sequencename, last_value FROM pg_sequences "
                          "WHERE schemaname = current_schema() ORDER BY 1")

    def item(self, old):
        [row] = self.query(
            "SELECT i.* FROM work_item i JOIN event e ON e.repo_id = i.repo_id AND e.work_item_id = i.id "
            "WHERE e.event_type = %s AND (e.payload->>'source_item_id')::int = %s",
            contracts.ITEM_APPENDED_EVENT_TYPE, old)
        return row


@pytest.fixture(params=[35, 38])
def world(request, schemas):
    return World(*schemas, request.param)


@pytest.fixture
def current(schemas):
    return World(*schemas, 38)


def test_dry_run_counts_every_kind_and_writes_nothing(world):
    before, sequences = world.everything(), world.sequences()
    report = world.run("--append", "--dry-run")
    assert {k: v for k, v in report["source_counts"].items() if v} == SOURCE_COUNTS
    assert report["not_copied"] == {"ingest_repo_cursor": 1}
    assert (report["state"], report["can_be_undone"], report["dry_run"]) == ("ready", True, True)
    assert world.everything() == before
    assert world.sequences() == sequences


def test_append_keeps_content_dates_and_origin_beside_current_rows(world):
    before = world.everything()
    source_before = [world.source_conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall()
                     for t in ("sprint", "work_item", "event", "claim")]
    world.source_conn.rollback()
    report = world.run("--append")
    assert {k: v for k, v in report["appended"].items() if v} == SOURCE_COUNTS
    assert report["origin_events"] == 3
    assert report["open_items"] == {"11": world.item(11)["id"]}

    after = world.everything()
    for table, rows in before.items():
        assert set(rows) <= set(after[table]), f"{table}: a row that was there has changed"
    added = {t: len(after[t]) - len(before[t]) for t in after if len(after[t]) != len(before[t])}
    assert added == {**SOURCE_COUNTS, "event": 2 + 3 + 1}

    source = {r["id"]: r for r in world.source_conn.execute("SELECT * FROM work_item WHERE repo_id = %s", (REPO,))}
    world.source_conn.rollback()
    for old, row in source.items():
        new = world.item(old)
        assert new["id"] != old and new["legacy"] is True and new["terminal_decision_id"] is None
        for column in ("title", "description", "status", "priority", "created_at", "updated_at", "aggregate_uuid"):
            assert new[column] == row[column]
    pending, blocker = world.item(11), world.item(12)
    [dep] = world.query("SELECT * FROM dep WHERE repo_id = %s", REPO)
    assert (dep["item_id"], dep["blocked_item_id"]) == (blocker["id"], pending["id"])
    [ref] = world.query("SELECT * FROM ref WHERE repo_id = %s", REPO)
    assert (ref["work_item_id"], ref["url"], ref["label"]) == (pending["id"], "docs/a.md", "plan")
    [claim] = world.query("SELECT * FROM claim_history")
    assert (claim["work_item_id"], claim["agent"], claim["claim_token"]) == (blocker["id"], "holder", None)
    [boundary] = world.query("SELECT * FROM event WHERE event_type = 'sprint-close-boundary-imported'")
    assert boundary["payload"]["source_event_id"] == 22
    assert world.query("SELECT count(*) AS n FROM work_item WHERE repo_id = %s", OTHER) == [{"n": 8}]
    assert "old-token" not in str(after)

    assert source_before == [world.source_conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall()
                             for t in ("sprint", "work_item", "event", "claim")]


def test_repeat_writes_nothing_and_the_check_matches_every_row(world):
    first = world.run("--append")
    after = world.everything()
    again = world.run("--append")
    assert (again["state"], again["import_id"]) == ("already-appended", first["import_id"])
    assert again["open_items"] == first["open_items"]
    assert world.run("--append", "--dry-run")["state"] == "already-appended"
    checked = world.run("--verify-append", first["import_id"])
    assert checked["checked"] == SOURCE_COUNTS
    assert (checked["matched"], checked["differences"]) == (sum(SOURCE_COUNTS.values()), [])
    assert world.everything() == after


def test_undo_restores_the_database_exactly(world):
    before = world.everything()
    report = world.run("--append")
    after = world.everything()
    planned = world.run("--undo-append", report["import_id"], "--dry-run")
    assert planned["state"] == "would-undo" and world.everything() == after
    undone = world.run("--undo-append", report["import_id"])
    assert undone["removed"] == {**SOURCE_COUNTS, "event": 6}
    assert world.everything() == before
    assert "no append" in world.run("--undo-append", report["import_id"], ok=False)
    # The way is free for another try.
    assert world.run("--append")["state"] == "appended"


def test_an_export_file_stands_in_for_the_source(world, tmp_path):
    path = tmp_path / "history.json"
    export = ["remote-backfill", "--repo-id", REPO, "--source-url", _url(world.source), "--json", "--export-file"]
    written = CliRunner().invoke(cli, [*export, str(path)])
    assert written.exit_code == 0, written.output
    assert json.loads(written.output)["not_copied"] == {"ingest_repo_cursor": 1}
    assert path.stat().st_mode & 0o777 == 0o600
    assert "old-token" not in path.read_text() and "old-token" not in written.output
    again = CliRunner().invoke(cli, [*export, str(path)])
    assert again.exit_code == 1 and "was not changed" in again.output

    def run(*args, file=path):
        return CliRunner().invoke(cli, ["remote-backfill", "--repo-id", REPO, "--url", _url(world.dest),
                                        "--source-file", str(file), "--yes", "--json", *args])

    before = world.everything()
    damaged = tmp_path / "damaged.json"
    damaged.write_text(path.read_text().replace("item 11", "item 1l"))
    assert "damaged" in run("--append", file=damaged).output
    assert world.everything() == before
    report = json.loads(run("--append").output)
    # The file and the database are the same source, whichever is used next.
    assert world.run("--append")["import_id"] == report["import_id"]
    for checked in (json.loads(run("--verify-append", report["import_id"]).output),
                    world.run("--verify-append", report["import_id"])):
        assert (checked["checked"], checked["differences"]) == (SOURCE_COUNTS, [])
    world.run("--undo-append", report["import_id"])
    assert world.everything() == before


def test_a_source_table_that_cannot_be_read_is_named(current):
    """A role without the right does not see the table in information_schema at all."""
    role = f"reader_{uuid.uuid4().hex[:8]}"
    conn = current.source_conn
    try:
        conn.execute(f"CREATE ROLE {role}")
    except psycopg.errors.InsufficientPrivilege:
        conn.rollback()
        pytest.skip("the test role may not create roles")
    conn.execute(f'GRANT USAGE ON SCHEMA "{current.source}" TO {role}')
    conn.execute(f'GRANT SELECT ON ALL TABLES IN SCHEMA "{current.source}" TO {role}')
    conn.execute("CREATE TABLE locked_away (repo_id text)")
    conn.execute(f"SET LOCAL ROLE {role}")
    assert pg.uncopied_row_counts(conn, REPO) == {"ingest_repo_cursor": 1, "locked_away": None}
    conn.rollback()


def test_undo_still_works_after_a_migration(schemas):
    world = World(*schemas, 35)
    report = world.run("--append")
    pg_migrations.migrate_schema(world.store)
    before = world.everything()
    world.run("--undo-append", report["import_id"])
    assert len(world.everything()["work_item"]) == len(before["work_item"]) - 3


def test_an_appended_pending_item_can_be_closed_with_a_reason(world):
    report = world.run("--append")
    item = world.item(11)["id"]
    pg.record_decision(world.store, item, "withdraw", actor="owner", rationale="Overtaken by later work")
    assert world.item(11)["status"] == "done"
    after = world.everything()
    assert "changed since" in world.run("--undo-append", report["import_id"], ok=False)
    assert world.everything() == after


@pytest.mark.parametrize("change", ["event", "ref", "title", "moved-in", "deleted"])
def test_undo_refuses_once_anything_was_touched(current, change):
    report = current.run("--append")
    item = current.item(11)
    store = current.store
    if change == "event":
        pg.create_event(store, item["sprint_id"], "a", "note", source_type="actor", work_item_id=item["id"],
                        payload={"summary": "later"})
    elif change == "ref":
        pg.add_ref(store, item["id"], "doc", "docs/later.md")
    elif change == "title":
        store.conn.execute("UPDATE work_item SET title = 'later' WHERE id = %s", (item["id"],))
    elif change == "moved-in":
        store.conn.execute("UPDATE work_item SET sprint_id = %s, track_id = %s WHERE id = %s",
                           (item["sprint_id"], item["track_id"], current.current_item))
    else:
        store.conn.execute("DELETE FROM ref WHERE work_item_id = %s", (item["id"],))
    store.conn.commit()
    after = current.everything()
    assert "changed since" in current.run("--undo-append", report["import_id"], ok=False)
    assert current.everything() == after


def test_undo_keeps_what_the_repository_did_meanwhile(world):
    report = world.run("--append")
    store = world.store
    sprint = pg.create_sprint(store, "later", "G", status="planned")
    item = pg.create_work_item(store, sprint, pg.get_or_create_track(store, sprint, "eng"), "later item")
    pg.add_ref(store, item, "doc", "docs/later.md")
    pg.record_decision(store, world.current_item, "withdraw", actor="owner", rationale="No longer needed")
    world.run("--undo-append", report["import_id"])
    titles = [r["title"] for r in world.query("SELECT title FROM work_item WHERE repo_id = %s", REPO)]
    assert sorted(titles) == sorted([f"current item {n}" for n in range(8)] + ["later item"])
    assert len(world.query("SELECT 1 FROM ref WHERE repo_id = %s", REPO)) == 1
    assert len(world.query("SELECT 1 FROM work_decision WHERE repo_id = %s", REPO)) == 1


def test_undo_refuses_while_another_table_names_an_appended_item(current):
    report = current.run("--append")
    [other] = current.query("SELECT id FROM work_item WHERE repo_id = %s ORDER BY id LIMIT 1", OTHER)
    current.conn.execute(
        "INSERT INTO project_dep (project_id, repo_id, blocked_item_id, blocker_repo_id, blocker_item_id, created_by) "
        "VALUES (%s, %s, %s, %s, %s, 'a')", ("p", REPO, current.item(11)["id"], OTHER, other["id"]))
    current.conn.commit()
    after = current.everything()
    assert "project_dep (1)" in current.run("--undo-append", report["import_id"], ok=False)
    assert current.everything() == after


def test_the_check_names_a_changed_and_a_missing_row(current):
    report = current.run("--append")
    current.conn.execute("UPDATE work_item SET title = 'edited' WHERE id = %s", (current.item(11)["id"],))
    current.conn.execute("DELETE FROM ref WHERE repo_id = %s", (REPO,))
    current.conn.commit()
    result = CliRunner().invoke(cli, [
        "remote-backfill", "--repo-id", REPO, "--source-url", _url(current.source), "--url", _url(current.dest),
        "--json", "--verify-append", report["import_id"]])
    assert result.exit_code == 1
    differences = json.loads(result.output)["differences"]
    assert [(d["table"], d["source_id"], d["problem"], d.get("columns")) for d in differences] == [
        ("work_item", 11, "different", ["title"]), ("ref", 31, "missing", None)]


def test_a_source_that_changed_or_is_partly_there_is_refused(current):
    report = current.run("--append")
    after = current.everything()
    with current.source_conn.cursor() as cur:
        _item(cur, REPO, 15, 7, "pending")
    current.source_conn.commit()
    assert "5 of 6" in current.run("--append", ok=False)
    assert "not the one that was appended" in current.run("--verify-append", report["import_id"], ok=False)
    assert current.everything() == after


def test_plain_and_replacing_copies_still_protect_current_rows(current):
    before = current.everything()
    assert "--append" in current.run(ok=False)
    assert current.everything() == before


@pytest.mark.parametrize("fault", ["parent", "uuid", "payload", "none"])
def test_a_source_that_cannot_be_copied_safely_is_refused(current, fault):
    conn = current.source_conn
    if fault == "parent":
        # Item 1 exists in the destination under this repository, as another item.
        conn.execute("ALTER TABLE ref DROP CONSTRAINT ref_repo_id_work_item_id_fkey")
        [low] = current.query("SELECT min(id) AS id FROM work_item WHERE repo_id = %s", REPO)
        conn.execute("UPDATE ref SET work_item_id = %s", (low["id"],))
        expected = "names work_item"
    elif fault == "uuid":
        conn.execute("ALTER TABLE work_item ALTER COLUMN aggregate_uuid DROP NOT NULL")
        conn.execute("UPDATE work_item SET aggregate_uuid = NULL WHERE id = 11")
        expected = "has no aggregate_uuid"
    elif fault == "payload":
        conn.execute("UPDATE event SET payload = '{}' WHERE id = 22")
        expected = "event 22 cannot be stored"
    else:
        conn.execute("DELETE FROM sprint WHERE repo_id = %s", (REPO,))
        expected = "no sprints found"
    conn.commit()
    before = current.everything()
    assert expected in current.run("--append", "--dry-run", ok=False)
    assert expected in current.run("--append", ok=False)
    assert current.everything() == before


def test_a_failure_before_the_commit_leaves_nothing(current, monkeypatch):
    before = current.everything()

    def fail(*_args, **_kwargs):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(history_append, "_footprint", fail)
    records = pg.export_from_postgres(current.source_conn, REPO)
    with pytest.raises(RuntimeError):
        history_append.append(current.store, records)
    assert current.everything() == before


def test_a_process_killed_halfway_leaves_nothing_and_can_be_repeated(current):
    before = current.everything()
    blocker = current.new_store().conn
    # Reads pass, so the append gets as far as its first dependency and waits there.
    blocker.execute("LOCK TABLE dep IN SHARE ROW EXCLUSIVE MODE")
    waiting = ("SELECT a.pid FROM pg_locks l JOIN pg_stat_activity a USING (pid) "
               "WHERE NOT l.granted AND l.relation = 'dep'::regclass")

    def until(reached, what):
        deadline = time.monotonic() + 60
        while not reached():
            assert time.monotonic() < deadline, what
            time.sleep(0.05)

    process = subprocess.Popen(
        [sys.executable, "-c", "from sprintctl.cli import cli; cli()", "remote-backfill", "--repo-id", REPO,
         "--source-url", _url(current.source), "--url", _url(current.dest), "--append", "--yes"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        until(lambda: current.query(waiting) or process.poll() is not None, "the append never reached dep")
        [backend] = current.query(waiting)
    finally:
        process.kill()
        process.wait(30)
    blocker.rollback()
    until(lambda: not current.query("SELECT 1 FROM pg_stat_activity WHERE pid = %s", backend["pid"]),
          "the server kept the session of the killed process")
    assert current.everything() == before
    assert current.run("--append")["state"] == "appended"


def test_a_row_stored_differently_stops_the_append(current, monkeypatch):
    before, real = current.everything(), pg._import_row

    def wrong(cur, table, repo_id, data, **kwargs):
        if table == "work_item":
            data = {**data, "title": "wrong"}
        return real(cur, table, repo_id, data, **kwargs)

    monkeypatch.setattr(pg, "_import_row", wrong)
    assert "differ from the source: work_item 11 is different (title)" in current.run("--append", ok=False)
    assert current.everything() == before


def test_two_appends_at_once_store_one_copy(current):
    records = pg.export_from_postgres(current.source_conn, REPO)
    stores = [current.new_store(), current.new_store()]
    start, states = threading.Barrier(2), []

    def work(store):
        start.wait()
        states.append(history_append.append(store, records)["state"])

    threads = [threading.Thread(target=work, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(states) == ["already-appended", "appended"]
    assert len(current.query("SELECT 1 FROM work_item WHERE repo_id = %s", REPO)) == 8 + 3


def test_an_id_taken_by_an_open_transaction_is_never_given_twice(current):
    other = pg.PgStore(current.new_store().conn, OTHER)
    [parent] = current.query("SELECT sprint_id, track_id FROM work_item WHERE repo_id = %s LIMIT 1", OTHER)
    insert = ("INSERT INTO work_item (repo_id, sprint_id, track_id, title, aggregate_uuid) "
              "VALUES (%s, %s, %s, 'open', %s) RETURNING id")
    taken = [other.conn.execute(insert, (OTHER, parent["sprint_id"], parent["track_id"], str(uuid.uuid4())))
             .fetchone()["id"] for _ in range(20)]
    current.run("--append")
    assert not {current.item(old)["id"] for old in (11, 12, 13)} & set(taken)
    other.conn.commit()
    after = other.conn.execute(
        insert, (OTHER, parent["sprint_id"], parent["track_id"], str(uuid.uuid4()))).fetchone()["id"]
    other.conn.rollback()
    assert after > max(taken)


def test_a_sequence_behind_its_rows_is_refused(current):
    current.conn.execute("SELECT setval(pg_get_serial_sequence('work_item', 'id'), 1)")
    current.conn.commit()
    before = current.everything()
    assert "sequence of work_item is behind" in current.run("--append", ok=False)
    assert current.everything() == before


def test_a_plain_copy_carries_old_claims_and_reports_what_it_leaves(schemas):
    make, connect = schemas
    source, dest = make("src"), make("dst")
    source_conn, conn = connect(source), connect(dest)
    _fill_source(source_conn)
    pg_migrations.migrate_schema(pg.PgStore(conn, REPO))
    result = CliRunner().invoke(cli, ["remote-backfill", "--repo-id", REPO, "--source-url", _url(source),
                                     "--url", _url(dest), "--yes", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["parity"]["claim_history"] == {"source": 1, "destination": 1}
    assert report["not_copied"] == {"ingest_repo_cursor": 1}
    [claim] = conn.execute("SELECT agent, claim_token FROM claim_history").fetchall()
    assert claim == {"agent": "holder", "claim_token": None}
