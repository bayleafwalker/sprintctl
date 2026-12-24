"""sprintctl#2215: the CLI for dependencies between repositories of a project."""
from __future__ import annotations

import json
import sys

import pytest

import sprintctl.cli as cli_module
from sprintctl import blockers, depcore, served
from sprintctl.cli import cli
from tests.test_served import _profile, fake_vuoro_client  # noqa: F401
from tests.test_served_routes import _configure_served_repo

_requires_312 = pytest.mark.skipif(sys.version_info < (3, 12), reason="served mode requires Python 3.12+")

BLOCKER = {
    "project_dep_id": 9, "visible": True, "resolved": False, "ref": "agentops#2152",
    "title": "Release the harness", "status": "pending", "resolution": None,
}
HIDDEN = {"project_dep_id": 10, "visible": False, "resolved": False, "ref": None}


@pytest.fixture
def served_cli(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    calls = []

    def run(result, *args):
        def respond(name):
            return lambda _profile, **arguments: calls.append((name, arguments)) or result[name]

        for name in result:
            monkeypatch.setattr(cli_module._served, name, respond(name))
        outcome = runner.invoke(cli, list(args))
        assert outcome.exit_code == 0, outcome.output
        return outcome.output

    run.calls = calls
    return run


@pytest.mark.parametrize("args", [
    ("add", "--project", "--id", "a#1", "--blocks-item-id", "b#2"),
    ("list", "--project"),
    ("remove", "--project", "--id", "b#2", "--dep-id", "1"),
])
def test_local_store_refuses_project_dependencies(runner, db_path, args):
    result = runner.invoke(cli, ["item", "dep", *args])
    assert result.exit_code == 1
    assert "need the served PostgreSQL authority" in result.output


def test_two_repositories_without_project_are_refused_with_the_option(runner, db_path):
    result = runner.invoke(
        cli, ["item", "dep", "add", "--id", "agentops#2152", "--blocks-item-id", "outctl#2155"]
    )
    assert result.exit_code == 1
    assert "repo scope mismatch" in result.output and "--project" in result.output


@_requires_312
def test_add_list_and_remove_name_both_repositories(served_cli):
    edge = {"project_dep_id": 9, "blocker": "agentops#2152", "blocked": "served-guard-test#41"}
    out = served_cli({"project_dep_add": {**edge, "created": True}}, "item", "dep", "add", "--project",
                     "--id", "agentops#2152", "--blocks-item-id", "41")
    assert out == "Project dep #9: item agentops#2152 blocks item served-guard-test#41\n"
    listing = {
        "dependencies": [
            {"project_dep_id": 9, "resolved": False, "blocker": BLOCKER, "blocked": {"ref": "outctl#2155"}},
            {"project_dep_id": 10, "resolved": True, "blocker": HIDDEN, "blocked": {"ref": "outctl#2155"}},
        ],
        "truncated": True,
    }
    out = served_cli({"project_deps": listing}, "item", "dep", "list", "--project").splitlines()
    assert out[0] == "agentops#2152 blocks outctl#2155  [unresolved]  (project dep #9)"
    assert out[1] == "(not visible) blocks outctl#2155  [resolved]  (project dep #10)"
    assert "More dependencies exist" in out[2]
    out = served_cli({"project_dep_remove": edge}, "item", "dep", "remove", "--project",
                     "--id", "41", "--dep-id", "9")
    assert "served-guard-test#41 no longer waits on agentops#2152" in out
    out = served_cli({"project_dep_remove": {**edge, "blocker": None}}, "item", "dep", "remove", "--project",
                     "--id", "41", "--dep-id", "9")
    assert "served-guard-test#41 no longer waits on an item in a repository you cannot read" in out
    assert served_cli.calls == [
        ("project_dep_add", {"blocker": "agentops#2152", "blocked": "served-guard-test#41"}),
        ("project_deps", {"item": None}),
        *[("project_dep_remove", {"item": "served-guard-test#41", "project_dep_id": 9})] * 2,
    ]


@_requires_312
def test_reads_name_visible_blockers_and_admit_hidden_ones(served_cli):
    deps = {"blocked_by": [], "blocks": [], "remote_blocked_by": [BLOCKER, HIDDEN], "remote_blocks": []}
    listed = served_cli({"read_item": {"deps": deps}}, "item", "dep", "list", "--id", "41")
    assert "blocked by: agentops#2152  [pending]  Release the harness  (project dep #9)" in listed
    assert "an item in a repository you cannot read  [unresolved]  (project dep #10)" in listed
    assert json.loads(served_cli({"read_item": {"deps": deps}}, "item", "dep", "list", "--id", "41", "--json")) == deps

    waiting = [{"id": 41, "title": "Adopt it", "unresolved_remote_blockers": [BLOCKER, HIDDEN]}]
    sprint = {"id": 3, "name": "Work"}
    line = "Not ready: #41 Adopt it waits on agentops#2152, an item in a repository you cannot read"
    entry = {"sprint": sprint, "ready_items": [], "waiting_on_other_repositories": waiting}
    assert line in served_cli({"read_next_work": entry}, "next-work")
    project = {"project_id": "p", "ready_items": [], "repositories": [{"origin_repo": "outctl", **entry}]}
    assert line in served_cli({"project_next_work": project}, "next-work", "--project")


def test_client_sends_one_key_per_write(fake_vuoro_client):  # noqa: F811
    added = served.project_dep_add(_profile(), blocker="a#1", blocked="b#2")
    key = added["arguments"].pop("idempotency_key")
    assert added == {"operation": "work.project.dep.add-v1", "arguments": {"blocker": "a#1", "blocked": "b#2"}}
    assert fake_vuoro_client.instances[-1].invocations[0][2] == {"idempotency_key": key}
    assert served.project_dep_remove(_profile(), item="b#2", project_dep_id=9)["arguments"]["idempotency_key"] != key


def test_refusal_text_counts_remote_blockers_without_naming_them():
    edge = {
        "id": 9, "blocked_item_id": 41, "blocker_repo_id": "agentops", "item_id": 2152,
        "blocker_title": "Release the harness", "blocker_status": "done", "blocker_resolution": "withdrawn",
    }
    text = blockers.blocker_ids([edge])
    assert "1 in other repositories" in text and "agentops" not in text and "2152" not in text
    assert depcore.remote_blocker_view(edge)["ref"] == "agentops#2152"
