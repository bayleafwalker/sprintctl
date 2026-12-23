from contextlib import closing, contextmanager
import json

import pytest

from sprintctl import db
from sprintctl.cli import cli
from tests._dep_removal_contract import DependencyRemovalCases, RemovalDriver


@pytest.fixture
def removal_driver(conn, db_path, active_sprint):
    @contextmanager
    def independent():
        with closing(db.get_connection(db_path)) as other:
            yield other

    return RemovalDriver(db, conn, active_sprint["id"], independent)


class TestSqliteDependencyRemoval(DependencyRemovalCases):
    pass


@pytest.mark.parametrize("options,actor", [([], "actor"), (["--actor", "alex"], "alex")])
def test_cli_records_the_actor(runner, removal_driver, options, actor):
    d = removal_driver
    blocker, dependent = d.items(2)
    dep = db.add_dep(d.store, blocker, dependent)
    result = runner.invoke(cli, ["item", "dep", "remove", "--id", str(dependent), "--dep-id", str(dep), *options])
    assert result.exit_code == 0, result.output
    [event] = d.events()
    assert event["actor"] == actor
    shown = runner.invoke(cli, ["event", "list", "--sprint-id", str(d.sprint), "--json"])
    assert "dep-removed" in {row["event_type"] for row in json.loads(shown.output)}
