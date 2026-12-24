"""sprintctl#2095 and #2075 on SQLite and in the CLI."""
from __future__ import annotations

import ast
import inspect
import json
import sys
from pathlib import Path

import pytest

from sprintctl import db, dispatchcore, served, workitemcore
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


@pytest.mark.parametrize("case, kind, says", [
    ("undocumented", "document-ready-item", "Only a document is missing"),
    ("undocumented-beside-stopped", "document-ready-item", "Only a document is missing"),
    ("held", "no-action", "(do-not-dispatch)"),
    ("held-beside-stopped", "resolve-blocker", "(do-not-dispatch)"),
    ("mixed", "start-ready-item", "Ready work is available now."),
])
def test_local_commands_give_one_next_action_with_its_reason(runner, world, case, kind, says):
    if "undocumented" in case or case == "mixed":
        world.item("Bare", shaped=False)
    if case.startswith("held") or case == "mixed":
        world.set(world.item("Held"))
    if case == "mixed":
        clean = world.item("Clean")
    if case.endswith("stopped"):
        closed, stopped = world.item("Closed"), world.item("Stopped")
        world.api.add_dep(world.store, closed, stopped)
        world.api.record_decision(world.store, closed, "withdraw", actor="owner", rationale="Not needed")

    def run(*args):
        result = runner.invoke(cli, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    surfaces = (("next-work", "--explain"), ("usage", "--context"), ("session", "resume"))
    actions = [json.loads(run(*surface, "--json"))["next_action"] for surface in surfaces]
    assert actions[0] == actions[1] == actions[2]
    [action] = actions[:1]
    assert action["kind"] == kind and says in action["reason"]
    assert case != "mixed" or action["item_id"] == clean
    for surface in surfaces:
        text = run(*surface)
        assert f"[{kind}]  {action['summary']}" in text and f"Reason: {action['reason']}" in text
        if case != "mixed":
            assert "start-ready-item" not in text
    status = run("status")
    suggested = [line for line in status.splitlines() if "reservation reserve" in line]
    if case == "mixed":
        assert len(suggested) == 1 and f"--item-id {clean} " in f"{suggested[0]} "
    else:
        assert not suggested


@pytest.mark.parametrize("first", ["stale-reservation", "unreserved-active-work"])
def test_status_names_no_held_item_when_something_else_comes_first(runner, world, first):
    held = world.item("Held")
    world.set(held)
    busy = world.item("Busy")
    if first == "stale-reservation":
        world.api.reserve(world.store, busy, actor="old", session_id="s-old")
        world.store.execute("UPDATE reservation SET last_activity_at='2026-01-01T00:00:00Z'")
    else:
        world.store.execute("UPDATE work_item SET status='active' WHERE id=?", (busy,))
    world.store.commit()
    result = runner.invoke(cli, ["status"])
    assert result.exit_code == 0, result.output
    assert "needs you (" in result.output and f"#{held} Held" in result.output
    assert "reservation reserve" not in result.output


@_requires_312
def test_served_commands_print_the_reason_of_the_next_action(served_cli, world):  # noqa: F811
    world.item("Bare", shaped=False)
    arguments = {"sprint_id": world.sprint_id}
    responses = {
        "read_context": world.invoke("work.read.context", arguments),
        "read_next_work_explain": world.invoke("work.read.next-work-explain", arguments),
    }
    for surface in (("next-work", "--explain"), ("usage", "--context")):
        text = served_cli(responses, *surface)
        assert "[document-ready-item]" in text and "Reason: Only a document is missing" in text
    # A server older than the reason line sends an action without one.
    older = {**responses["read_context"], "next_action": {"kind": "no-action", "summary": "Nothing."}}
    assert "Reason:" not in served_cli({"read_context": older}, "usage", "--context")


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


def _refusal_codes(module, *entries):
    """Every refusal code raised by ``entries`` and the module functions they call."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    codes, seen, todo = set(), set(), list(entries)
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        for node in ast.walk(functions[name]):
            if isinstance(node, ast.Name) and node.id in functions:
                todo.append(node.id)
            value = None
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("LeaseRefused", "_RejectedCommand"):
                value = node.args[0]
            elif isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == "reason_code":
                value = node.value
            if isinstance(value, ast.Constant):
                codes.add(value.value)
            else:
                # Any other expression hides a code from this check.
                assert value is None or ast.unparse(value) == "rejection.reason_code", ast.unparse(value)
    return codes - {None}


def test_every_refusal_of_a_start_is_a_reason_or_a_documented_omission():
    """A new code in either gate fails here until dispatchcore says what it means."""
    pytest.importorskip("psycopg")
    from sprintctl import authority, pg

    activate, claim = dispatchcore.START_AUTHORITIES
    raised = {
        claim: _refusal_codes(pg, "acquire_lease"),
        activate: _refusal_codes(authority, "arbitrate_command"),
    }
    assert {route: set(codes) for route, codes in dispatchcore.START_REFUSALS.items()} == raised
    assert {"maintenance-active", "work-awaiting-verification", "verification-unsupported"} <= raised[claim]
    guide = (Path(__file__).parents[1] / "docs/guides/project-scope.md").read_text(encoding="utf-8")
    for codes in dispatchcore.START_REFUSALS.values():
        for code, kinds in codes.items():
            for kind in kinds or (code,):
                assert f"`{kind}`" in guide, (code, kind)


def test_the_direct_status_writer_refuses_a_start_only_for_blockers():
    """It has no codes, so its refusals of an activation are counted."""
    source = inspect.getsource(workitemcore._set_work_item_status_locked)
    [branch] = [
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.If) and ast.unparse(node.test) == "new_status == 'active'"
    ]
    assert sum(isinstance(node, ast.Raise) for node in ast.walk(branch)) == 1
    # Not found, stale revision, illegal transition, and two about --reason.
    assert sum(isinstance(node, ast.Raise) for node in ast.walk(ast.parse(source))) == 1 + 5
