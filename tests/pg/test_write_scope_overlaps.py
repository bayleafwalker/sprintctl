"""PostgreSQL: the write-scope overlap report sees one repository and writes nothing."""
import uuid
from dataclasses import replace

import pytest

from sprintctl import pg, write_scope
from sprintctl.work_application import WorkApplication
from tests.pg._shared import PG_MARKS, _PG_URL, dict_row, psycopg
from tests.test_served_decisions import Env
from tests.test_write_scope_overlap import OverlapReportContract, _report

pytestmark = PG_MARKS


def _env(store):
    def new_item(status="active"):
        sprint = pg.create_sprint(store, f"Scopes {uuid.uuid4().hex}", status="active")
        track = pg.get_or_create_track(store, sprint, "main")
        item = pg.create_work_item(store, sprint, track, "Ship")
        pg.set_work_item_status(store, item, status)
        return item

    return Env(app=WorkApplication.postgres(store), backend=pg, store=store,
               new_item=new_item, legacy_item=None)


@pytest.fixture
def scoped(store, pg_test_scope):
    """A store for a repository of its own in the shared database."""
    return lambda label: replace(store, repo_id=pg_test_scope(label))


@pytest.fixture
def env(scoped):
    return _env(scoped("overlap"))


class TestPostgresOverlapReport(OverlapReportContract):
    def _insert_without_release(self, env, item):
        with env.store.conn.cursor() as cur:
            cur.execute("SELECT set_config('sprintctl.legacy_import', 'on', true)")
            cur.execute("INSERT INTO reservation(repo_id, work_item_id, session_id, actor, role) "
                        "VALUES (%s, %s, 'old-session', 'old', 'execution')", (env.store.repo_id, item))
        env.store.conn.commit()

    def test_two_repositories_never_see_each_other(self, scoped):
        first, second = _env(scoped("first")), _env(scoped("second"))
        mine = [self._reserve(first, first.new_item(), scope=["src"])["id"] for _ in range(2)]
        theirs = [self._reserve(second, second.new_item(), scope=["src"])["id"] for _ in range(2)]
        hidden = self._reserve(second, second.new_item())["id"]
        for env, ids, unknown in ((first, mine, []), (second, theirs, [hidden])):
            result = _report(env)
            assert [[row["id"] for row in found["reservations"]] for found in result["overlaps"]] == [ids]
            assert [row["id"] for row in result["unknown_scope"]] == unknown
            assert result["reservations_compared"] == 2

    def test_no_transaction_is_open_while_scopes_are_compared(self, env, monkeypatch):
        self._reserve(env, env.new_item(), scope=["src"])
        env.store.conn.commit()
        compare, seen = write_scope.overlap_report, []

        def watched(rows, **kwargs):
            seen.append(env.store.conn.info.transaction_status.name)
            return compare(rows, **kwargs)

        monkeypatch.setattr(write_scope, "overlap_report", watched)
        pg.write_scope_overlaps(env.store, home=env.store.repo_id)
        assert seen == ["IDLE"]

    def test_the_report_works_on_a_read_only_session(self, env):
        for _ in range(2):
            self._reserve(env, env.new_item(), scope=["src"])
        env.store.conn.commit()
        conn = psycopg.connect(_PG_URL, row_factory=dict_row, options="-c default_transaction_read_only=on")
        try:
            reader = replace(env.store, conn=conn)
            assert len(pg.write_scope_overlaps(reader, home=reader.repo_id)["overlaps"]) == 1
        finally:
            conn.close()
