"""Recovery of a stuck authority stream must name what it leaves behind.

Every outbox and served ledger here is synthetic.
"""

from __future__ import annotations

import json
import shlex
import sys
import threading
from pathlib import Path

import pytest

import sprintctl.cli as cli_module
from sprintctl import outbox, reserve_intake
from sprintctl.cli import cli

from tests.test_authority_retired_records import (
    ITEM_STATUS,
    SPRINT_STATUS,
    _append_historical,
    _append_note,
    _gap,
    _receipt_exists,
    _reconcile,
    _serve,
    _serve_status_change,
    _transition,
)
from tests.test_served_authority_sync import (
    _configure_served_repo,
    _decision_result,
    _mint_command,
    _item_refs,
    _open_producer,
    _rollout_paths,
)

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 12), reason="served mode requires Python 3.12+"
)

ACK = "--acknowledge-undelivered"


def _local_records(tmp_path):
    producer = _open_producer(tmp_path)
    try:
        return outbox.list_records(producer)
    finally:
        producer.close()


def _quarantine(runner, stream_id, *flags):
    return runner.invoke(
        cli, ["authority", "quarantine", "--stream-id", stream_id, "--reason", "test", *flags]
    )


def _rollover(runner, *flags):
    return runner.invoke(cli, ["authority", "rollover", "--reason", "test", *flags])


def _digest(dry_run):
    """Return the digest from the apply command a dry run prints."""
    [command] = [line for line in dry_run.output.splitlines() if ACK in line]
    return shlex.split(command)[-1]


def _assert_lists(output, *records):
    for record in records:
        assert f"sequence {record.origin_seq}: {record.event_type} {record.event_id}" in output


def test_every_recovery_step_lists_what_it_leaves_behind_and_needs_acknowledgement(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    move = _transition(tmp_path, 2)
    note = _append_note(tmp_path)
    _serve(monkeypatch)

    advice = runner.invoke(cli, ["authority", "reconcile"])
    assert advice.exit_code == 0, advice.output
    _assert_lists(advice.output, renew, move, note)
    assert "item #2 -> active, " in advice.output
    assert "s old" in advice.output
    assert "will not be sent" in advice.output
    assert "sprintctl item status --id 2 --status active" in advice.output
    assert advice.output.index("will not be sent") < advice.output.index("authority quarantine")

    dry = _quarantine(runner, renew.origin_stream_id)
    assert dry.exit_code == 0, dry.output
    _assert_lists(dry.output, renew, move, note)

    refused = _quarantine(runner, renew.origin_stream_id, "--apply")
    assert refused.exit_code == 1
    assert ACK in refused.output
    _assert_lists(refused.output, renew, move, note)
    assert not _receipt_exists(tmp_path, renew)
    assert not _receipt_exists(tmp_path, move)

    applied = _quarantine(runner, renew.origin_stream_id, "--apply", ACK, _digest(dry))
    assert applied.exit_code == 0, applied.output
    _assert_lists(applied.output, renew, move, note)

    dry = _rollover(runner)
    assert dry.exit_code == 0, dry.output
    _assert_lists(dry.output, renew, move, note)
    refused = _rollover(runner, "--apply")
    assert refused.exit_code == 1
    assert ACK in refused.output
    assert len(_local_records(tmp_path)) == 3
    applied = _rollover(runner, "--apply", ACK, _digest(dry))
    assert applied.exit_code == 0, applied.output
    _assert_lists(applied.output, renew, move, note)
    assert ".quarantined.db" in applied.output
    assert _local_records(tmp_path) == []


def test_recovery_json_gives_the_undelivered_rows_as_data(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    move = _transition(tmp_path, 2)
    _serve(monkeypatch)
    for payload in (
        _reconcile(runner),
        json.loads(_quarantine(runner, renew.origin_stream_id, "--json").output),
    ):
        assert [(r["origin_seq"], r["target"], r["valid"]) for r in payload["undelivered"]] == [
            (1, None, False), (2, "item #2 -> active", True)
        ]
        assert payload["undelivered"][1]["event_id"] == move.event_id
        assert payload["undelivered"][1]["age_seconds"] >= 0


def test_only_retired_rows_need_no_acknowledgement(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    applied = _quarantine(runner, renew.origin_stream_id, "--apply")
    assert applied.exit_code == 0, applied.output
    _assert_lists(applied.output, renew)
    assert "cannot be reissued" in applied.output
    assert _rollover(runner, "--apply").exit_code == 0


def test_delivered_rows_are_not_listed(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    _append_note(tmp_path)
    accepted = _transition(tmp_path, 1)
    cli_module._authority_config.mark_terminal_authority_decision(
        _rollout_paths(tmp_path), event_id=accepted.event_id, outcome="accepted"
    )
    applied = _rollover(runner, "--apply")
    assert applied.exit_code == 0, applied.output
    assert "no proof of delivery" not in applied.output


def test_rollover_keeps_pending_native_requests_queued(runner, tmp_path, monkeypatch):
    """They share the outbox file but not its stream, so closing it strands none."""
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    assert _quarantine(runner, renew.origin_stream_id, "--apply").exit_code == 0
    path = _rollout_paths(tmp_path).outbox_path
    producer = _open_producer(tmp_path)
    try:
        reserve_intake._init(producer)
        producer.execute(
            "INSERT INTO native_reserve_request VALUES ('request-1',x'7b7d','s',x'7b7d','b','{}','{}','k')"
        )
        producer.commit()
    finally:
        producer.close()
    result = _rollover(runner, "--apply")
    assert result.exit_code == 0, result.output
    producer = outbox.open_outbox(path)
    try:
        assert producer.execute("SELECT request_id FROM native_reserve_request").fetchone()[0] == "request-1"
    finally:
        producer.close()


def test_unknown_type_is_named_as_the_blocker(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    unknown = _append_historical(tmp_path, "claim.invented")
    _transition(tmp_path, 2)
    _serve(monkeypatch)
    output = runner.invoke(cli, ["authority", "reconcile"]).output
    assert f"local-event-type-unclassified ({unknown.event_id})" in output
    assert f"blocked at sequence 1 (unknown claim.invented request {unknown.event_id})" in output
    assert f"sprintctl authority quarantine --stream-id {unknown.origin_stream_id}" in output


def test_unsent_observation_before_a_retired_row_is_named_first(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    note = _append_note(tmp_path)
    renew = _append_historical(tmp_path, "claim.renew")
    _serve(monkeypatch)
    output = runner.invoke(cli, ["authority", "reconcile"]).output
    assert f"blocked at sequence 1 (unsent note.recorded observation {note.event_id})" in output
    assert f"sequence 2 can never be sent (retired claim.renew request {renew.event_id})" in output
    assert "sprintctl authority sync --json" in output
    assert "authority quarantine" not in output, "sync comes first"
    [blocker] = _reconcile(runner)["stream_blockers"]
    assert (blocker["origin_seq"], blocker["undeliverable_seq"]) == (1, 2)


@pytest.mark.parametrize("argv", [ITEM_STATUS, SPRINT_STATUS])
def test_quarantined_stream_points_to_rollover_and_mints_nothing(
    runner, tmp_path, monkeypatch, argv
):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    assert _quarantine(runner, renew.origin_stream_id, "--apply").exit_code == 0
    _serve_status_change(monkeypatch, _gap(1))
    _serve(monkeypatch)  # A served cursor of 0, and no write is allowed.

    result = runner.invoke(cli, argv)
    assert result.exit_code == 1
    assert f"blocked at sequence 1 (quarantined claim.renew request {renew.event_id})" in result.output
    assert "sprintctl authority rollover" in result.output
    _assert_lists(result.output, renew)
    assert "no new request was recorded" in result.output
    assert [r.event_id for r in _local_records(tmp_path)] == [renew.event_id]

    report = runner.invoke(cli, ["authority", "reconcile"]).output
    assert "quarantined claim.renew" in report
    assert "sprintctl authority rollover" in report
    assert "authority quarantine --stream-id" not in report
    assert _reconcile(runner)["conflicts"][0]["reason"] == "stream-blocked"
    assert _rollover(runner, "--apply").exit_code == 0


@pytest.mark.parametrize("argv", [ITEM_STATUS, SPRINT_STATUS])
def test_stuck_stream_is_refused_before_minting_and_points_to_the_audit(
    runner, tmp_path, monkeypatch, argv
):
    """Quarantine is advised only by reconcile, which lists what it strands."""
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    _serve_status_change(monkeypatch, _gap(1))
    _serve(monkeypatch)
    result = runner.invoke(cli, argv)
    assert result.exit_code == 1
    assert "sprintctl authority reconcile --json" in result.output
    assert "authority quarantine" not in result.output
    assert [r.event_id for r in _local_records(tmp_path)] == [renew.event_id]


def test_stuck_rows_below_the_served_cursor_do_not_stop_a_status_change(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    sent = _serve_status_change(monkeypatch, lambda record: TimeoutError("late"))
    monkeypatch.setattr(
        cli_module._served, "read_records",
        lambda *a, **k: {"records": [], "stream_high_water": {renew.origin_stream_id: 1}},
    )
    result = runner.invoke(cli, ITEM_STATUS)
    assert [record["origin_seq"] for record in sent] == [2]
    assert "Retry this exact command" in result.output


def test_a_request_settled_by_another_session_is_a_retry_not_a_recovery(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    other = _transition(tmp_path, 2)

    def error(record):
        cli_module._authority_config.mark_terminal_authority_decision(
            _rollout_paths(tmp_path), event_id=other.event_id, outcome="accepted"
        )
        return _gap(1)(record)

    _serve_status_change(monkeypatch, error)
    result = runner.invoke(cli, ITEM_STATUS)
    assert "Retry this exact command" in result.output
    assert "rollover" not in result.output


@pytest.mark.parametrize("message", [
    "origin stream 'OTHER' expected sequence 1, received 2",
    "expected sequence " + "9" * 5000 + ", received 2",
    "expected sequence 1, received " + "2" * 5000,
])
def test_a_foreign_or_malformed_gap_is_not_ours(runner, tmp_path, monkeypatch, message):
    _configure_served_repo(tmp_path, monkeypatch)
    _append_historical(tmp_path, "claim.renew")
    _serve_status_change(monkeypatch, lambda record: RuntimeError(message))
    result = runner.invoke(cli, ITEM_STATUS)
    assert isinstance(result.exception, SystemExit)
    assert "blocked at sequence" not in result.output
    assert "Retry this exact command" in result.output


@pytest.mark.parametrize("change", [
    {"record_class": "remote-decision"},
    {"record_class": "observation"},
    {"event_type": "item.transitioned"},
    {"event_type": "item.transitioned", "record_class": "remote-decision"},
    {"event_type": ["item.transition"]},
])
def test_served_record_of_another_class_is_a_mismatch(runner, tmp_path, monkeypatch, change):
    _configure_served_repo(tmp_path, monkeypatch)
    command = _transition(tmp_path, 1)
    _serve(
        monkeypatch, records=[{**cli_module._served_record_argument(command), **change}],
        decisions=[_decision_result(command)],
    )
    assert [row["reason"] for row in _reconcile(runner)["conflicts"]] == [
        "semantic-record-mismatch"
    ]


def test_type_sync_never_sends_keeps_conflicts_non_empty(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    decision = _mint_command(
        tmp_path, record_type="decision.record", refs=_item_refs(2),
        payload={"kind": "withdraw", "rationale": "not needed"},
    )
    _transition(tmp_path, 3)
    _serve(monkeypatch)
    payload = _reconcile(runner)
    assert payload["conflicts"] == [
        {"event_id": decision.event_id, "origin_seq": 1, "reason": "stream-blocked"}
    ]
    assert "item decide --id 2 --kind withdraw" in payload["undelivered"][0]["reissue"]


def test_ordinary_pending_work_is_not_a_conflict(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    _transition(tmp_path, 1)
    _serve(monkeypatch)
    payload = _reconcile(runner)
    assert payload["conflicts"] == []
    assert payload["undelivered"] == []
    assert payload["stream_blockers"][0]["blocked"] is False


def test_recovery_advice_settles_served_decisions_first(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    settled = _transition(tmp_path, 1)
    renew = _append_historical(tmp_path, "claim.renew")
    _serve(
        monkeypatch, records=[cli_module._served_record_argument(settled)],
        decisions=[_decision_result(settled)],
    )
    payload = _reconcile(runner)
    assert payload["stream_blockers"][0]["next_commands"][0] == "sprintctl authority reconcile --apply"
    assert [row["event_id"] for row in payload["undelivered"]] == [renew.event_id]


def test_apply_help_does_not_promise_a_clean_audit(runner):
    text = " ".join(runner.invoke(cli, ["authority", "reconcile", "--help"]).output.split())
    assert "clean audit" not in text
    assert "Refused if a command conflicts" in text


def test_request_admitted_while_the_ledger_is_read_is_not_marked_absent(
    runner, tmp_path, monkeypatch
):
    """The cursor may cover a record committed just after its page was read."""
    _configure_served_repo(tmp_path, monkeypatch)
    command = _transition(tmp_path, 1)
    calls = []

    def read_records(*args, after_offset=0, **kwargs):
        calls.append(after_offset)
        records = [] if len(calls) == 1 else [
            {"ingest_offset": 1, "record": cli_module._served_record_argument(command)}
        ]
        return {"records": records, "stream_high_water": {command.origin_stream_id: 1}}

    _serve(monkeypatch, decisions=[_decision_result(command)])
    monkeypatch.setattr(cli_module._served, "read_records", read_records)
    payload = _reconcile(runner, "--apply")
    assert payload["absent_from_served_ledger"] == []
    assert payload["applied_confirmed"] == 1
    assert cli_module._authority_config.terminal_authority_outcome(
        _rollout_paths(tmp_path), event_id=command.event_id
    ) == "accepted"


def test_acknowledgement_covers_only_the_rows_that_were_shown(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    _transition(tmp_path, 2)
    shown = _digest(_quarantine(runner, renew.origin_stream_id))
    late = _transition(tmp_path, 77)

    refused = _quarantine(runner, renew.origin_stream_id, "--apply", ACK, shown)
    assert refused.exit_code == 1
    assert "not the ones that were acknowledged" in refused.output
    _assert_lists(refused.output, late)
    assert not _receipt_exists(tmp_path, renew)

    current = _digest(_quarantine(runner, renew.origin_stream_id))
    assert _rollover(runner, "--apply", ACK, current).exit_code == 1, "still pending"
    assert _quarantine(runner, renew.origin_stream_id, "--apply", ACK, current).exit_code == 0
    shown = _digest(_rollover(runner))
    assert shown != current
    late_note = _append_note(tmp_path)
    refused = _rollover(runner, "--apply", ACK, shown)
    assert refused.exit_code == 1
    _assert_lists(refused.output, late_note)
    assert len(_local_records(tmp_path)) == 4


def test_quarantine_holds_the_producer_lock_while_it_writes(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    config = cli_module._authority_config
    mark = config.mark_terminal_authority_decision
    late = []
    thread = threading.Thread(target=lambda: late.append(_append_note(tmp_path)))

    def mark_with_a_waiting_producer(*args, **kwargs):
        thread.start()
        thread.join(0.3)
        assert late == [], "the append must wait for the lock"
        return mark(*args, **kwargs)

    monkeypatch.setattr(config, "mark_terminal_authority_decision", mark_with_a_waiting_producer)
    result = _quarantine(runner, renew.origin_stream_id, "--apply")
    thread.join(20)
    assert result.exit_code == 0, (result.output, result.exception)
    assert late[0].origin_seq == 2


def test_row_appended_before_the_rollover_lock_is_not_lost(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    assert _quarantine(runner, renew.origin_stream_id, "--apply").exit_code == 0
    config = cli_module._authority_config
    archive = config.archive_terminal_authority_outbox

    def archive_after_append(*args, **kwargs):
        _transition(tmp_path, 5)
        return archive(*args, **kwargs)

    monkeypatch.setattr(config, "archive_terminal_authority_outbox", archive_after_append)
    result = _rollover(runner, "--apply")
    assert result.exit_code == 1
    assert "pending commands" in result.output
    assert [r.origin_seq for r in _local_records(tmp_path)] == [1, 2]


def test_producer_waiting_during_rollover_joins_the_new_stream(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    assert _quarantine(runner, renew.origin_stream_id, "--apply").exit_code == 0
    fresh = outbox.start_fresh_stream
    late = []
    thread = threading.Thread(target=lambda: late.append(_append_note(tmp_path)))

    def fresh_with_a_waiting_producer(conn):
        thread.start()
        thread.join(0.3)
        assert late == [], "the append must wait for the lock"
        fresh(conn)

    monkeypatch.setattr(outbox, "start_fresh_stream", fresh_with_a_waiting_producer)
    result = _rollover(runner, "--apply", "--json")
    thread.join(20)
    assert result.exit_code == 0, (result.output, result.exception)
    assert late[0].origin_seq == 1
    assert late[0].origin_stream_id != renew.origin_stream_id
    assert [r.event_id for r in _local_records(tmp_path)] == [late[0].event_id]
    archived = outbox.open_outbox(Path(json.loads(result.output)["archive_path"]))
    try:
        assert [r.event_id for r in outbox.list_records(archived)] == [renew.event_id]
    finally:
        archived.close()


def test_interrupted_rollover_can_be_repeated(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    assert _quarantine(runner, renew.origin_stream_id, "--apply").exit_code == 0

    def crash(conn):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "start_fresh_stream", crash)
        assert _rollover(runner, "--apply").exit_code == 1
    assert len(_local_records(tmp_path)) == 1
    assert _rollover(runner, "--apply").exit_code == 0
    assert _local_records(tmp_path) == []


def test_accepted_request_is_not_offered_for_reissue(runner, tmp_path, monkeypatch):
    """An unknown type refuses --apply, so the accepted row keeps no receipt."""
    _configure_served_repo(tmp_path, monkeypatch)
    accepted = _transition(tmp_path, 1)
    unknown = _append_historical(tmp_path, "claim.invented")
    _serve(
        monkeypatch, records=[cli_module._served_record_argument(accepted)],
        decisions=[_decision_result(accepted)],
    )
    assert runner.invoke(cli, ["authority", "reconcile", "--apply"]).exit_code == 1
    row = _reconcile(runner)["undelivered"][0]
    assert (row["event_id"], row["delivery"]) == (accepted.event_id, "accepted")
    assert "do not reissue" in row["reissue"]

    offline = _quarantine(runner, unknown.origin_stream_id).output
    assert "may already have been accepted" in offline
    assert "sprintctl item show --id 1" in offline
    assert "sprintctl authority reconcile --json" in offline


def test_observation_the_ledger_lost_is_listed(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    note = _append_note(tmp_path)
    _transition(tmp_path, 2)
    renew = _append_historical(tmp_path, "claim.renew")
    _serve(monkeypatch, high_water={renew.origin_stream_id: 2})

    payload = _reconcile(runner)
    [missing] = payload["observations_missing_from_served_ledger"]
    assert (missing["event_id"], missing["delivery"]) == (note.event_id, "missing-from-ledger")
    assert note.event_id in [row["event_id"] for row in payload["undelivered"]]
    text = runner.invoke(cli, ["authority", "reconcile", "--apply"]).output
    assert "below the served cursor but not in its ledger" in text
    _assert_lists(text, note)
    # The absent receipt proves nothing about the note, so recovery lists it too.
    _assert_lists(_quarantine(runner, renew.origin_stream_id).output, note)


@pytest.mark.parametrize("argv", [ITEM_STATUS, SPRINT_STATUS])
def test_unreadable_cursor_is_reported_and_retries_reuse_one_request(
    runner, tmp_path, monkeypatch, argv
):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    assert _quarantine(runner, renew.origin_stream_id, "--apply").exit_code == 0
    sent = _serve_status_change(monkeypatch, lambda record: TimeoutError("late"))
    aggregate = "9c5b94b1-35ad-49bb-b118-8e8fc24abf80"
    monkeypatch.setattr(
        cli_module._served, "read_sprints",
        lambda *a, **k: {"sprints": [{"id": 7, "status": "planned", "aggregate_uuid": aggregate}]},
    )

    def unreadable(*args, **kwargs):
        raise TimeoutError("cursor")

    monkeypatch.setattr(cli_module._served, "read_records", unreadable)
    for _attempt in range(3):
        result = runner.invoke(cli, argv)
        assert result.exit_code == 1
        assert "served cursor could not be read (the server did not answer in time (TimeoutError))" in result.output
        assert "sequence 1 (claim.renew) can never be sent" in result.output
    assert len({record["event_id"] for record in sent}) == 1
    assert len(_local_records(tmp_path)) == 2


def test_decided_sprint_request_is_settled_and_not_reused(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    _serve_status_change(monkeypatch, None)
    aggregate = "9c5b94b1-35ad-49bb-b118-8e8fc24abf80"
    monkeypatch.setattr(
        cli_module._served, "read_sprints",
        lambda *a, **k: {"sprints": [{"id": 7, "status": "planned", "aggregate_uuid": aggregate}]},
    )
    sent = []

    def reject(*args, record, **kwargs):
        sent.append(record["event_id"])
        return {"outcome": "rejected", "reason_code": "no", "reason_detail": "not yet"}

    monkeypatch.setattr(cli_module._served, "lifecycle_arbitrate", reject)
    for _attempt in range(2):
        assert runner.invoke(cli, SPRINT_STATUS).exit_code == 1
    assert len(set(sent)) == 2
