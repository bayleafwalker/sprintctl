from contextlib import contextmanager
from dataclasses import replace

import pytest

from tests._dep_removal_contract import DependencyRemovalCases, RemovalDriver
from tests.pg._shared import PG_MARKS, _PG_URL, assert_disposable_connection, dict_row, pg, psycopg
from tests.pg.test_work_lease import A, _app

pytestmark = PG_MARKS


@pytest.fixture
def removal_driver(store):
    @contextmanager
    def independent():
        with psycopg.connect(_PG_URL, row_factory=dict_row) as connection:
            assert_disposable_connection(connection)
            yield replace(store, conn=connection)

    return RemovalDriver(pg, store, pg.create_sprint(store, "removal", status="active"), independent)


class TestPostgresDependencyRemoval(DependencyRemovalCases):
    pass


def test_served_removal_records_the_authenticated_actor(removal_driver):
    d = removal_driver
    blocker, dependent = d.items(2)
    dep = pg.add_dep(d.store, blocker, dependent)
    result = _app(d.store).invoke("work.item.dep.remove", {"item_id": dependent, "dep_id": dep}, A)
    assert result == {"repo_id": d.store.repo_id, "item_id": dependent, "dep_id": dep}
    [event] = d.events()
    assert event["actor"] == A.identity.actor
