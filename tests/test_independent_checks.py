"""What a local store does with work that needs independent checks: it refuses."""
import json

import pytest

from sprintctl import db, independent_checks, releases

SEPARATED = {"verification_profile": "identity-separated", "evidence_obligations": ["tests"]}


@pytest.fixture
def item(tmp_path):
    conn = db.get_connection(tmp_path / "local.db")
    db.init_db(conn)
    sprint = db.create_sprint(conn, "S", "G", "2026-01-01", "2026-12-31", "active")
    yield conn, db.create_work_item(conn, sprint, db.get_or_create_track(conn, sprint, "t"), "work")
    conn.close()


def test_the_contract_is_valid_and_kept_as_written():
    assert releases.normalize_acceptance_contract(SEPARATED) == SEPARATED
    with pytest.raises(ValueError, match="not enforced yet"):
        releases.normalize_acceptance_contract({"verification_profile": "role-separated"})


def test_a_local_store_does_not_promise_independent_checks(item):
    conn, item_id = item
    with pytest.raises(ValueError, match="authenticates nobody"):
        db.reserve(conn, item_id, actor="a", session_id="s", role="execution", acceptance_contract=SEPARATED)
    assert db.list_releases(conn, item_id) == []


def test_a_local_store_refuses_to_accept_imported_work_that_needs_them(item):
    conn, item_id = item
    conn.execute(
        "INSERT INTO work_release(work_item_id, item_revision, revise_count, release_digest, "
        "acceptance_contract, context_refs, actor) VALUES (?, ?, 0, ?, ?, '[]', 'a')",
        (item_id, f"item:{'0' * 8}-0000-0000-0000-{'0' * 12}@description:v0@sha256:{'a' * 64}@revise:0",
         "a" * 64, json.dumps(SEPARATED)),
    )
    conn.commit()
    with pytest.raises(db.InvalidTransition, match="independent checks"):
        db.record_decision(conn, item_id, "accept", actor="a")
    assert db.get_work_item(conn, item_id)["status"] != "done"
    db.record_decision(conn, item_id, "withdraw", actor="a", rationale="not needed")


@pytest.mark.parametrize("one,other,same", [
    ("github:1:0", "github:1:9", True), ("github:1:0", "github:2:0", False),
    ("github:1:0", "gitlab:1:0", False), ("worker-a", "worker-a", True), ("worker-a", "worker-b", False),
])
def test_a_new_sign_in_is_the_same_subject(one, other, same):
    assert (independent_checks.subject(one) == independent_checks.subject(other)) is same


def _cli(*args):
    from click.testing import CliRunner

    from sprintctl.cli import cli
    return CliRunner().invoke(cli, ["reservation", "reserve", "--item-id", "1", *args])


def test_the_command_sends_the_contract(monkeypatch):
    from tests.test_reservations import _served_reservation_cli

    _identity, sent = _served_reservation_cli(monkeypatch)
    basis = "item:00000000-0000-4000-8000-000000000000@description:v0@sha256:" + "0" * 64
    checks = ["--independent-check", "workers", "--independent-check", "tests"]
    result = _cli("--expected-revision", basis, *checks)
    assert result.exit_code == 0, result.output
    assert json.dumps({
        "evidence_obligations": ["tests", "workers"], "review_required": True,
        "verification_profile": "identity-separated",
    }, sort_keys=True) in json.dumps(sent, default=str, sort_keys=True)
    refused = _cli(*checks)
    assert refused.exit_code == 2 and "--independent-check requires --expected-revision" in refused.output
