"""sprintctl#2095 and #2075 on SQLite and in the CLI."""
from __future__ import annotations

import json
import sys

import pytest

from sprintctl import db, served
from sprintctl.cli import cli
from tests._dispatch_contract import HOLD, DispatchCases, World
from tests.test_project_dep_cli import served_cli  # noqa: F401
from tests.test_work_application import _application

_requires_312 = pytest.mark.skipif(sys.version_info < (3, 12), reason="served mode requires Python 3.12+")


@pytest.fixture
def world(conn, active_sprint):
    return World(db, conn, active_sprint["id"], _application(store=conn, backend=db))


class TestSqliteDispatch(DispatchCases):
    pass


def test_local_commands_set_show_and_clear_a_hold(runner, world):
    item = world.item("Gated")

    def run(*args, code=0):
        result = runner.invoke(cli, list(args))
        assert result.exit_code == code, result.output
        return result.output

    def write(payload, code=0):
        return run("event", "add", "--sprint-id", str(world.sprint_id), "--type", HOLD, "--actor", "alice",
                   "--item-id", str(item), "--payload", json.dumps(payload), code=code)

    write({"action": "set", "kind": "do-not-dispatch", "summary": "Wait for the cutover"})
    [row] = json.loads(run("next-work", "--json"))
    line = f"#{item} Gated: Wait for the cutover (do-not-dispatch, {row['reasons'][0]['source']})"
    assert f"Not admissible for dispatch: {line}" in run("next-work")
    explained = run("next-work", "--explain")
    assert "Ready but not admissible for dispatch (1):" in explained and line in explained
    assert "takes action, kind, summary" in write({"action": "set", "summary": "x"}, code=1)
    write({"action": "clear", "hold_id": row["reasons"][0]["hold_id"], "summary": "Done"})
    assert "Not admissible" not in run("next-work")


def test_sprint_export_and_import_keep_holds_and_clears(runner, world, tmp_path):
    item = world.item()
    kept, ended = world.set(item, "Kept"), world.set(item, "Ended")
    world.clear(item, ended["hold_id"])
    path = tmp_path / "sprint.json"
    assert runner.invoke(cli, ["export", "--sprint-id", str(world.sprint_id), "--output", str(path)]).exit_code == 0
    result = runner.invoke(cli, ["import", "--file", str(path)])
    assert result.exit_code == 0, result.output
    copy = max(row["id"] for row in db.list_work_items(world.store))
    sprint = db.get_work_item(world.store, copy)["sprint_id"]
    assert copy != item
    [reason] = world.row(copy, sprint_id=sprint)["reasons"]
    assert (reason["summary"], reason["hold_id"]) == ("Kept", kept["hold_id"])


REASON = {"kind": "do-not-dispatch", "source": "event:7", "summary": "Wait"}


def _explained(world):
    return world.invoke("work.read.next-work-explain", {"sprint_id": world.sprint_id})


@_requires_312
def test_served_project_explain_prints_each_repository(served_cli, world):  # noqa: F811
    world.set(world.item("Gated"))
    result = {
        "project_id": "p", "ready_items": [], "repositories": [
            {"origin_repo": "outctl", "status": "ok", "next_work": _explained(world)},
            {"origin_repo": "vuoro", "status": "unavailable", "message": "no sprint"},
        ],
    }
    responses = {"project_next_work_explain": result}
    text = served_cli(responses, "next-work", "--project", "--explain")
    assert "=== outctl ===" in text and "Ready but not admissible for dispatch (1):" in text
    assert "=== vuoro ===\n  Unavailable: no sprint" in text
    assert json.loads(served_cli(responses, "next-work", "--project", "--explain", "--json")) == json.loads(
        json.dumps(result))
    assert served_cli.calls[0] == ("project_next_work_explain", {"sprint_id": None})


@_requires_312
def test_served_text_names_denials_and_accepts_an_older_server(served_cli):  # noqa: F811
    row = {"id": 41, "title": "Adopt it", "track_name": "eng", "priority": None, "assignee": None}
    denied = {**row, "graph_ready": True, "dispatch_admissible": False, "reasons": [REASON]}
    for ready, expected in ((denied, True), (row, False)):
        entry = {"sprint": {"id": 3, "name": "Work"}, "ready_items": [ready]}
        project = {"project_id": "p", "ready_items": [], "repositories": [{"origin_repo": "outctl", **entry}]}
        for text in (
            served_cli({"read_next_work": entry, "read_context": {"active_reservations": []}}, "next-work"),
            served_cli({"project_next_work": project}, "next-work", "--project"),
        ):
            assert ("#41 Adopt it: Wait (do-not-dispatch, event:7)" in text) is expected


@_requires_312
def test_project_explain_from_an_older_server_fails_closed(runner, tmp_path, monkeypatch):
    from tests.test_served_routes import _configure_served_repo

    _configure_served_repo(tmp_path, monkeypatch)
    older = {"project_id": "p", "ready_items": [], "repositories": [{"origin_repo": "outctl", "status": "ok"}]}
    monkeypatch.setattr(served, "project_next_work_explain", lambda _profile, **_: older)
    result = runner.invoke(cli, ["next-work", "--project", "--explain", "--json"])
    assert result.exit_code != 0
    assert "served-operation-unavailable" in result.output and "older than this command" in result.output
