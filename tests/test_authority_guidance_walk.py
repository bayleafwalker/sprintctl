"""The printed recovery guidance must end, from every stuck state."""

from __future__ import annotations

import json
import sys

import pytest

import sprintctl.cli as cli_module
from sprintctl.cli import cli

from tests._authority_guidance_walk import (
    STUCK_STATES, FakeServer, _records, assert_stream_works, walk,
)
from tests.test_authority_recovery import _local_records
from tests.test_authority_retired_records import ITEM_STATUS
from tests.test_served_authority_sync import _configure_served_repo

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 12), reason="served mode requires Python 3.12+"
)


@pytest.mark.parametrize("start", [["authority", "reconcile"], ITEM_STATUS], ids=["audit", "status"])
@pytest.mark.parametrize("state", STUCK_STATES)
def test_following_the_printed_guidance_unblocks_the_stream(
    runner, tmp_path, monkeypatch, state, start
):
    _configure_served_repo(tmp_path, monkeypatch)
    kinds, high_water, held = STUCK_STATES[state]
    server = FakeServer()
    server.preload(_records(tmp_path, *kinds), high_water, held)
    server.install(monkeypatch)

    walk(runner, ["sprintctl", *start])

    note = assert_stream_works(runner, tmp_path)
    assert note.event_id in [r["event_id"] for r in server.ledger]
    result = runner.invoke(cli, ITEM_STATUS)
    assert result.exit_code == 0, result.output


def test_sync_and_reconcile_name_an_observation_by_another_actor(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    note, foreign, _last = _records(tmp_path, "note", "foreign-note", "note")
    server = FakeServer()
    server.install(monkeypatch)

    result = runner.invoke(cli, ["authority", "sync", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["foreign_actor_event_ids"] == [foreign.event_id]
    assert [r["event_id"] for r in server.ledger] == [note.event_id]

    [blocker] = json.loads(
        runner.invoke(cli, ["authority", "reconcile", "--json"]).stdout
    )["stream_blockers"]
    assert (blocker["origin_seq"], blocker["state"]) == (2, "foreign-actor")
    assert "recorded as 'somebody-else'" in blocker["description"]

    result = runner.invoke(cli, ITEM_STATUS)
    assert "no new request was recorded" in result.output
    assert "somebody-else" in result.output


def test_an_observation_delivered_under_an_earlier_identity_is_no_blocker(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    records = _records(tmp_path, "foreign-note", "note")
    server = FakeServer()
    server.preload(records, 1, [0])
    server.install(monkeypatch)

    result = runner.invoke(cli, ["authority", "sync", "--json"])
    assert result.exit_code == 0, result.output
    assert "foreign_actor_event_ids" not in json.loads(result.stdout)
    assert [r["event_id"] for r in server.ledger] == [r.event_id for r in records]


def test_plain_sync_delivers_everything_before_a_stuck_record(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    records = _records(tmp_path, "note", "move", "note", "claim.renew", "note")
    server = FakeServer()
    server.install(monkeypatch)

    result = runner.invoke(cli, ["authority", "sync", "--json"])

    assert result.exit_code == 1
    assert [r["event_id"] for r in server.ledger] == [r.event_id for r in records[:3]]
    payload = json.loads(result.stdout)
    assert payload["stream_blocked"] is True
    assert payload["uploaded_observation_count"] == 2
    assert f"blocked at sequence 4 (retired claim.renew request {records[3].event_id})" in result.output
    assert cli_module._authority_config.is_terminal_authority_decision(
        cli_module._authority_config.authority_command_paths(cwd=tmp_path),
        event_id=records[1].event_id,
    ), "a decision is kept even though the pass stopped later"
    assert len(_local_records(tmp_path)) == 5
