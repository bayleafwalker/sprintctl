"""Retired record types left in an old outbox, seen by reconcile and status.

Every outbox here is synthetic.  Retired rows are written through the real
append path with the type temporarily classified, which is how the installed
version that still knew the type stored them.
"""

from __future__ import annotations

import hashlib
import json
import sys
from uuid import uuid4

import pytest

import sprintctl.cli as cli_module
from sprintctl import contracts, outbox
from sprintctl.cli import cli

from tests.test_served_authority_sync import (
    _configure_served_repo,
    _decision_result,
    _item_refs,
    _mint_command,
    _open_producer,
    _rollout_paths,
)

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 12), reason="served mode requires Python 3.12+"
)

RETIRED_TYPES = (
    "claim.acquire", "claim.renew", "claim.handoff", "claim.release",
    "claim.granted", "claim.renewed", "claim.handed-off", "claim.released",
    "claim.expired", "claim.denied",
    "item.done-from-claim", "item.done-from-claim.completed",
    "capability-receipt.accept", "capability-receipt.accepted",
)


def _append(producer, record_class, record_type):
    return outbox._append_fields(
        producer, record_class=record_class, event_type=record_type,
        actor="historical-worker", payload={"record_type": record_type},
        runtime_session_id=None, basis_revision=None, correlation_id=None,
        causation_id=None, occurred_at=None, event_id=None,
    )


def _append_historical(tmp_path, record_type, *, observation=False):
    record_class = (
        contracts.RecordClass.OBSERVATION if observation else contracts.RecordClass.AUTHORITY_COMMAND
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(
            contracts.SPRINTCTL_RECORD_TYPE_CLASSES,
            record_type,
            record_class,
        )
        producer = _open_producer(tmp_path)
        try:
            return _append(producer, record_class.value, record_type)
        finally:
            producer.close()


def _transition(tmp_path, item_id, to_status="active"):
    return _mint_command(
        tmp_path, record_type="item.transition", refs=_item_refs(item_id),
        payload={"to_status": to_status},
    )


def _serve(monkeypatch, *, records=(), decisions=(), high_water=None):
    monkeypatch.setattr(
        cli_module._served, "read_records",
        lambda *args, **kwargs: {
            "records": [
                {"ingest_offset": offset, "record": value}
                for offset, value in enumerate(records, start=1)
            ],
            "stream_high_water": high_water or {},
        },
    )
    monkeypatch.setattr(
        cli_module._served, "read_decisions",
        lambda *args, **kwargs: {"decisions": list(decisions)},
    )

    monkeypatch.setattr(
        cli_module._served, "identity_current", lambda *args, **kwargs: {"actor": "worker"}
    )

    def refuse_write(*args, **kwargs):
        raise AssertionError("reconcile must never send a record")

    monkeypatch.setattr(cli_module._served, "batch_apply", refuse_write)
    monkeypatch.setattr(cli_module._served, "lifecycle_arbitrate", refuse_write)


def _reconcile(runner, *flags):
    result = runner.invoke(cli, ["authority", "reconcile", *flags, "--json"])
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.output)


def _files(tmp_path):
    return {
        str(path.relative_to(tmp_path)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in tmp_path.rglob("*")
        if path.is_file() and not path.name.endswith(("-wal", "-shm"))
    }


def _receipt_exists(tmp_path, record):
    return cli_module._authority_config.is_terminal_authority_decision(
        _rollout_paths(tmp_path), event_id=record.event_id
    )


def test_reconcile_completes_on_an_outbox_mixing_retired_and_current_types(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    settled = _transition(tmp_path, 1)
    renew = _append_historical(tmp_path, "claim.renew")
    release = _append_historical(tmp_path, "claim.release")
    pending = [_transition(tmp_path, item_id) for item_id in (2, 3, 4)]
    _serve(
        monkeypatch,
        records=[cli_module._served_record_argument(settled)],
        decisions=[_decision_result(settled)],
        high_water={settled.origin_stream_id: settled.origin_seq},
    )

    before = _files(tmp_path)
    audit = _reconcile(runner)
    assert _files(tmp_path) == before, "a dry run must write nothing"

    expected_retired = [
        {
            "event_id": record.event_id,
            "origin_stream_id": record.origin_stream_id,
            "origin_seq": record.origin_seq,
            "event_type": record.event_type,
            "served_position": "after-served-high-water",
            "blocks_stream": blocks,
        }
        for record, blocks in ((renew, True), (release, False))
    ]
    assert audit["retired"] == expected_retired
    assert audit["conflicts"] == [{
        "event_id": renew.event_id, "origin_seq": 2, "reason": "stream-blocked",
    }]
    assert [row["event_id"] for row in audit["confirmed"]] == [settled.event_id]
    assert [row["event_id"] for row in audit["pending_after_served_high_water"]] == [
        record.event_id for record in pending
    ]

    applied = _reconcile(runner, "--apply")
    assert applied["retired"] == expected_retired
    assert (applied["applied_confirmed"], applied["applied_absent"]) == (1, 0)
    assert _receipt_exists(tmp_path, settled)
    for record in (renew, release, *pending):
        assert not _receipt_exists(tmp_path, record)


def test_retired_record_is_never_reported_as_accepted_even_when_served_accepted_it(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    absent = _append_historical(tmp_path, "claim.renew")
    present = _append_historical(tmp_path, "claim.release")
    _serve(
        monkeypatch,
        records=[cli_module._served_record_argument(present)],
        decisions=[_decision_result(present)],
    )

    payload = _reconcile(runner, "--apply")

    assert [(row["event_id"], row["served_position"], row["blocks_stream"])
            for row in payload["retired"]] == [
        (absent.event_id, "below-served-high-water", False),
        (present.event_id, "in-served-ledger", False),
    ]
    for key in ("confirmed", "absent_from_served_ledger",
                "pending_after_served_high_water", "conflicts"):
        assert payload[key] == []
    assert not _receipt_exists(tmp_path, absent)
    assert not _receipt_exists(tmp_path, present)


def test_reconcile_text_output_names_each_retired_record(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    renew = _append_historical(tmp_path, "claim.renew")
    _serve(monkeypatch)

    result = runner.invoke(cli, ["authority", "reconcile"])

    assert result.exit_code == 0, result.output
    assert "1 retired" in result.output
    assert f"sequence 1: retired claim.renew ({renew.event_id})" in result.output
    assert "is blocked at sequence 1" in result.output
    assert "authority quarantine" in result.output


def test_never_valid_type_stays_a_conflict_distinct_from_retired(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    unknown = _append_historical(tmp_path, "claim.invented")
    retired = _append_historical(tmp_path, "claim.renew")
    _serve(monkeypatch)

    payload = _reconcile(runner)

    assert [row["event_id"] for row in payload["retired"]] == [retired.event_id]
    assert payload["conflicts"] == [{
        "event_id": unknown.event_id,
        "origin_seq": unknown.origin_seq,
        "reason": "local-event-type-unclassified",
    }]
    applied = runner.invoke(cli, ["authority", "reconcile", "--apply", "--json"])
    assert applied.exit_code == 1
    assert "no local receipts were written" in applied.output


def test_served_record_with_a_retired_type_is_a_mismatch_not_a_traceback(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    current = _transition(tmp_path, 1)
    served = {**cli_module._served_record_argument(current), "event_type": "claim.renew"}
    _serve(monkeypatch, records=[served], decisions=[_decision_result(current)])

    payload = _reconcile(runner)

    assert payload["confirmed"] == []
    assert [row["reason"] for row in payload["conflicts"]] == ["semantic-record-mismatch"]


def test_current_records_keep_their_digest_check_beside_retired_ones(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    _append_historical(tmp_path, "claim.renew")
    current = _transition(tmp_path, 1)
    served = {**cli_module._served_record_argument(current), "actor": "somebody-else"}
    _serve(monkeypatch, records=[served], decisions=[_decision_result(current)])

    payload = _reconcile(runner)
    assert [(row["event_id"], row["reason"]) for row in payload["conflicts"]] == [
        (current.event_id, "semantic-record-mismatch")
    ]
    applied = runner.invoke(cli, ["authority", "reconcile", "--apply", "--json"])
    assert applied.exit_code == 1
    assert not _receipt_exists(tmp_path, current)


@pytest.mark.parametrize("record_type", RETIRED_TYPES)
def test_retired_types_are_refused_for_new_writes_with_their_own_error(
    tmp_path, monkeypatch, record_type
):
    _configure_served_repo(tmp_path, monkeypatch)
    assert record_type not in contracts.SPRINTCTL_RECORD_TYPE_CLASSES
    producer = _open_producer(tmp_path)
    try:
        for record_class in (outbox.AUTHORITY_COMMAND, outbox.OBSERVATION):
            with pytest.raises(contracts.RetiredRecordTypeError, match="retired"):
                _append(producer, record_class, record_type)
        assert outbox.list_records(producer) == []
    finally:
        producer.close()


def test_never_valid_type_does_not_raise_the_retired_error():
    with pytest.raises(ValueError, match="not classified") as caught:
        contracts.record_class_for_type("claim.invented")
    assert not isinstance(caught.value, contracts.RetiredRecordTypeError)


def test_sync_never_sends_a_retired_record(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    retired = _append_historical(tmp_path, "claim.renew")
    current = _transition(tmp_path, 1)
    sent = []

    def fake_batch_apply(profile, *, repo_id=None, records, idempotency_key):
        sent.extend(record["event_id"] for record in records)
        return {"results": [_decision_result(current)]}

    monkeypatch.setattr(cli_module._served, "batch_apply", fake_batch_apply)
    result = runner.invoke(cli, ["authority", "sync", "--json"])
    assert result.exit_code == 0, result.output
    assert sent == [current.event_id]
    assert json.loads(result.output)["unsupported_command_event_ids"] == [retired.event_id]


def _serve_status_change(monkeypatch, error):
    """Serve the reads a status change needs, then fail its arbitration."""
    monkeypatch.setattr(
        cli_module._served, "read_item",
        lambda *args, **kwargs: {"item": {
            "id": 9, "status": "pending", "aggregate_uuid": str(uuid4()),
        }},
    )
    monkeypatch.setattr(
        cli_module._served, "read_sprints",
        lambda *args, **kwargs: {"sprints": [{
            "id": 7, "status": "planned", "aggregate_uuid": str(uuid4()),
        }]},
    )
    monkeypatch.setattr(
        cli_module._served, "identity_current", lambda *args, **kwargs: {"actor": "worker"}
    )
    # No cursor evidence: these tests exercise the authority's own answer.
    monkeypatch.setattr(cli_module._served, "read_records", lambda *args, **kwargs: {})
    sent = []

    def arbitrate(*args, record, **kwargs):
        sent.append(record)
        raise error(record)

    monkeypatch.setattr(cli_module._served, "lifecycle_arbitrate", arbitrate)
    return sent


def _gap(expected):
    return lambda record: RuntimeError(
        f"origin stream {record['origin_stream_id']!r} expected sequence {expected}, "
        f"received {record['origin_seq']}"
    )


ITEM_STATUS = ["item", "status", "--id", "9", "--status", "active"]
SPRINT_STATUS = ["sprint", "status", "--id", "7", "--status", "active"]


@pytest.mark.parametrize("argv", [ITEM_STATUS, SPRINT_STATUS])
def test_status_change_names_the_retired_request_blocking_the_stream(
    runner, tmp_path, monkeypatch, argv
):
    _configure_served_repo(tmp_path, monkeypatch)
    blocker = _append_historical(tmp_path, "claim.renew")
    _transition(tmp_path, 2)
    sent = _serve_status_change(monkeypatch, _gap(1))

    result = runner.invoke(cli, argv)

    assert result.exit_code == 1
    assert [record["origin_seq"] for record in sent] == [3]
    assert f"blocked at sequence 1 (retired claim.renew request {blocker.event_id})" in result.output
    assert "sprintctl authority reconcile --json" in result.output
    assert "Retry this exact command" not in result.output


@pytest.mark.parametrize("append, described, command", [
    (lambda path: _transition(path, 2), "unsent item.transition request",
     "sprintctl authority reconcile --json"),
    (lambda path: _append_note(path), "unsent note.recorded observation",
     "sprintctl authority sync --json"),
])
def test_status_change_names_a_current_record_blocking_the_stream(
    runner, tmp_path, monkeypatch, append, described, command
):
    _configure_served_repo(tmp_path, monkeypatch)
    blocker = append(tmp_path)
    _serve_status_change(monkeypatch, _gap(1))

    result = runner.invoke(cli, ITEM_STATUS)

    assert result.exit_code == 1
    assert f"blocked at sequence 1 ({described} {blocker.event_id})" in result.output
    assert command in result.output


def _append_note(tmp_path, actor="worker"):
    producer = _open_producer(tmp_path)
    try:
        return outbox.append_observation(
            producer, event_type="note.recorded", actor=actor, payload={"text": "x"}
        )
    finally:
        producer.close()


@pytest.mark.parametrize("error", [
    lambda record: TimeoutError("request timed out"),
    # A gap reported for some other record says nothing about this request.
    lambda record: RuntimeError("expected sequence 1, received 99"),
])
def test_status_change_still_advises_retry_when_the_stream_is_not_blocked(
    runner, tmp_path, monkeypatch, error
):
    _configure_served_repo(tmp_path, monkeypatch)
    _append_historical(tmp_path, "claim.renew")
    _serve_status_change(monkeypatch, error)

    result = runner.invoke(cli, ITEM_STATUS)

    assert result.exit_code == 1
    assert "Retry this exact command" in result.output
    assert "blocked at sequence" not in result.output
