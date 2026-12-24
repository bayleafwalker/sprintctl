"""``sprintctl repo list``: the served inventory of repositories a caller may read."""

import json
import sys
from types import SimpleNamespace

import pytest

from sprintctl import cli as cli_module
from sprintctl import served
from sprintctl.cli import cli
from sprintctl.work_application import ApplicationRejection, WorkApplication
from tests.test_served_routes import _configure_served_repo


def _app(stored):
    return WorkApplication(
        repo_id="alpha", store=SimpleNamespace(conn=None), backend=SimpleNamespace(list_repos=lambda conn: stored),
        ingest_records=lambda r: [], arbitrate_command=lambda *a, **k: None,
        list_records=lambda a, l: [], list_decisions=lambda a, l: [],
    )


def _context(allowed=None):
    identity = SimpleNamespace(actor="reader")
    if allowed is not None:
        identity.authorizes_repo = lambda repo_id: repo_id in allowed
    return SimpleNamespace(identity=identity, repo_id="alpha")


def test_only_authorized_repositories_are_returned_and_others_leave_no_trace():
    result = _app(["alpha", "beta", "hidden"]).invoke("work.read.repositories", {}, _context({"alpha", "beta"}))
    assert result == {"repo_id": "alpha", "repositories": [{"repo_id": "alpha"}, {"repo_id": "beta"}]}
    # The answer is the same whether or not the other repository exists.
    assert result == _app(["alpha", "beta"]).invoke("work.read.repositories", {}, _context({"alpha", "beta"}))


def test_an_identity_without_repository_authorization_is_refused():
    with pytest.raises(ApplicationRejection) as refused:
        _app(["alpha", "hidden"]).invoke("work.read.repositories", {}, _context())
    assert (refused.value.code, refused.value.http_status) == ("repository-authorization-required", 403)
    assert "hidden" not in refused.value.message


@pytest.mark.skipif(sys.version_info < (3, 12), reason="served mode requires Python 3.12+")
def test_cli_lists_the_served_inventory_without_opening_a_store(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(cli_module, "_get_store", lambda _obj: pytest.fail("opened a store"))
    asked = []

    def read(_profile, *, repo_id):
        asked.append(repo_id)
        return {"repo_id": repo_id, "repositories": [{"repo_id": "alpha"}, {"repo_id": "beta"}]}

    monkeypatch.setattr(served, "read_repositories", read)
    as_json = runner.invoke(cli, ["repo", "list", "--json"])
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.stdout)
    assert payload["repositories"] == [{"repo_id": "alpha"}, {"repo_id": "beta"}]
    assert payload["resolved_context"]["backend"] == "served"
    assert runner.invoke(cli, ["repo", "list"]).stdout == "alpha\nbeta\n"
    assert asked == ["served-guard-test"] * 2


def test_local_backend_is_refused_with_the_served_alternative(runner, conn):
    result = runner.invoke(cli, ["repo", "list", "--json"])
    assert result.exit_code == 1 and result.stdout == ""
    assert "SPRINTCTL_BACKEND=served" in result.stderr
