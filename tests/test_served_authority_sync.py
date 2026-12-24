"""Tests for served-mode ``authority sync`` (#1195 Group C).

``vuoro_client`` is not installed in this environment (see the module
docstring in ``tests/test_served.py``), so these CLI-level tests monkeypatch
``sprintctl.cli._served.batch_apply`` directly rather than faking the
transport layer -- the same pattern ``tests/test_served_lifecycle_routes.py``
uses for the other served routes.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest

import sprintctl.cli as cli_module
from sprintctl import outbox
from sprintctl.cli import cli

_requires_312 = pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason=(
        "served mode requires Python 3.12+; this test exercises behavior only "
        "reachable past that version gate"
    ),
)


def _configure_served_repo(tmp_path, monkeypatch) -> None:
    (tmp_path / ".git").mkdir()
    marker_dir = tmp_path / ".sprintctl"
    marker_dir.mkdir()
    (marker_dir / "backend.json").write_text(
        json.dumps({"backend": "served", "repo_id": tmp_path.name}),
        encoding="utf-8",
    )
    (tmp_path / "sprintctl.dispatch.json").write_text(
        json.dumps({"schema_version": 1, "repo_id": str(uuid4())}),
        encoding="utf-8",
    )
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "schema_version": "vuoro-client-profile/v1",
                "id": "workstation-vuoro-shared",
                "target": {
                    "environment_id": "vuoro-shared",
                    "environment_class": "production",
                    "endpoint": "https://vuoro-shared.example/",
                },
                "credential_ref": "file:~/.config/vuoro/credentials/workstation",
                "production_endpoint_denied": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SPRINTCTL_BACKEND", "served")
    monkeypatch.setenv("SPRINTCTL_VUORO_PROFILE", str(profile_path))
    monkeypatch.delenv("SPRINTCTL_URL", raising=False)


def _rollout_paths(tmp_path):
    return cli_module._authority_config.authority_command_paths(cwd=tmp_path)


def _open_producer(tmp_path):
    return outbox.open_outbox(_rollout_paths(tmp_path).outbox_path)


def _append_observation(tmp_path, *, event_type="note.recorded", actor="worker", payload=None):
    producer = _open_producer(tmp_path)
    try:
        return outbox.append_observation(
            producer,
            event_type=event_type,
            actor=actor,
            payload=payload or {"text": "hello"},
        )
    finally:
        producer.close()


def _mint_command(tmp_path, *, record_type, refs, payload, basis_revision="rev-1", actor="worker"):
    rollout_paths = _rollout_paths(tmp_path)
    return cli_module._mint_authority_command_record(
        record_type=record_type,
        actor=actor,
        refs=refs,
        payload=payload,
        basis_revision=basis_revision,
        outbox_path=rollout_paths.outbox_path,
    )


def _item_refs(item_id):
    return {
        "repo_id": str(uuid4()),
        "aggregate_type": "item",
        "aggregate_uuid": str(uuid4()),
        "aggregate_id": item_id,
    }


def _sprint_refs(sprint_id):
    return {
        "repo_id": str(uuid4()),
        "aggregate_type": "sprint",
        "aggregate_uuid": str(uuid4()),
        "aggregate_id": sprint_id,
    }


def _retired_claim_record() -> outbox.OutboxRecord:
    """A pre-retirement immutable outbox row, not a mintable command."""
    return outbox.OutboxRecord(
        origin_stream_id=str(uuid4()),
        origin_seq=1,
        event_id=str(uuid4()),
        schema_version=1,
        record_class=outbox.AUTHORITY_COMMAND,
        event_type="claim.renew",
        actor="historical-worker",
        runtime_session_id=None,
        occurred_at="2026-07-14T12:00:00Z",
        basis_revision="revision:1",
        correlation_id=None,
        causation_id=None,
        payload={},
        payload_sha256="0" * 64,
        created_at="2026-07-14T12:00:00Z",
    )


def _ingest_result(record) -> dict:
    return {
        "kind": "record",
        "event_id": record.event_id,
        "event_type": record.event_type,
        "ingest_offset": 1,
        "duplicate": False,
    }


def _decision_result(record, *, outcome="accepted", reason_code=None, reason_detail=None, effect=None) -> dict:
    return {
        "kind": "decision",
        "event_id": record.event_id,
        "request_event_id": record.event_id,
        "decision_event_id": str(uuid4()),
        "decision_ingest_offset": 1,
        "decision_type": record.event_type,
        "outcome": outcome,
        "reason_code": reason_code,
        "reason_detail": reason_detail,
        "effect": effect or {},
        "duplicate": False,
    }


# ---------------------------------------------------------------------------
# Observation-only batch flush
# ---------------------------------------------------------------------------


@_requires_312
def test_served_authority_sync_flushes_observation_only_batch(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    record = _append_observation(tmp_path)

    captured = {}

    def fake_batch_apply(profile, *, repo_id=None, records, idempotency_key):
        captured["records"] = records
        captured["idempotency_key"] = idempotency_key
        return {"repo_id": "repo-x", "results": [_ingest_result(record)]}

    monkeypatch.setattr(cli_module._served, "batch_apply", fake_batch_apply)

    result = runner.invoke(cli, ["authority", "sync", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["uploaded_observation_count"] == 1
    assert payload["decisions"] == []
    assert payload["pending_command_event_ids"] == []
    assert payload["unsupported_command_event_ids"] == []

    assert len(captured["records"]) == 1
    assert captured["records"][0]["event_id"] == record.event_id
    expected_key = cli_module._application.batch_idempotency_key([record])
    assert captured["idempotency_key"] == expected_key


@_requires_312
def test_served_authority_reconcile_uses_served_decision_as_local_receipt(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    command = _mint_command(
        tmp_path,
        record_type="item.done",
        refs=_item_refs(4),
        payload={"to_status": "done"},
    )

    monkeypatch.setattr(
        cli_module._served, "read_records",
        lambda *args, **kwargs: {"records": [{"ingest_offset": 12, "record": cli_module._served_record_argument(command)}]},
    )
    monkeypatch.setattr(
        cli_module._served, "read_decisions",
        lambda *args, **kwargs: {"decisions": [_decision_result(command, outcome="rejected")]},
    )

    result = runner.invoke(cli, ["authority", "reconcile", "--apply", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["served_authoritative"] is True
    assert payload["applied_confirmed"] == 1
    assert cli_module._authority_config.is_terminal_authority_decision(
        _rollout_paths(tmp_path), event_id=command.event_id
    )


@_requires_312
def test_served_authority_reconcile_reports_retired_claim_rows_without_replay(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    retired = _retired_claim_record()
    monkeypatch.setattr(cli_module._outbox, "list_records", lambda _producer: [retired])
    monkeypatch.setattr(
        cli_module._served, "read_records", lambda *args, **kwargs: {"records": []}
    )
    monkeypatch.setattr(
        cli_module._served, "read_decisions", lambda *args, **kwargs: {"decisions": []}
    )

    result = runner.invoke(cli, ["authority", "reconcile", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["pending_after_served_high_water"] == []
    assert payload["conflicts"] == [{
        "event_id": retired.event_id,
        "origin_seq": retired.origin_seq,
        "reason": "stream-blocked",
    }]
    assert [(row["event_id"], row["event_type"]) for row in payload["retired"]] == [
        (retired.event_id, "claim.renew")
    ]

    applied = runner.invoke(cli, ["authority", "reconcile", "--apply", "--json"])
    assert applied.exit_code == 0, applied.output
    assert not cli_module._authority_config.is_terminal_authority_decision(
        _rollout_paths(tmp_path), event_id=retired.event_id
    )


@_requires_312
def test_served_authority_reconcile_quarantines_only_old_absent_records(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    first = _mint_command(
        tmp_path, record_type="item.done", refs=_item_refs(4), payload={"to_status": "done"}
    )
    second = _mint_command(
        tmp_path, record_type="item.done", refs=_item_refs(5), payload={"to_status": "done"}
    )
    remote = cli_module._served_record_argument(second)
    monkeypatch.setattr(
        cli_module._served, "read_records",
        lambda *args, **kwargs: {"records": [{"ingest_offset": 12, "record": remote}]},
    )
    monkeypatch.setattr(
        cli_module._served, "read_decisions",
        lambda *args, **kwargs: {"decisions": [_decision_result(second)]},
    )

    result = runner.invoke(cli, ["authority", "reconcile", "--apply", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["applied_absent"] == 1
    assert payload["applied_confirmed"] == 1
    assert cli_module._authority_config.is_terminal_authority_decision(
        _rollout_paths(tmp_path), event_id=first.event_id
    )


@_requires_312
def test_served_authority_reconcile_quarantines_cursor_only_historic_records(
    runner, tmp_path, monkeypatch
):
    """Cursor evidence is sufficient when the served ledger omits old rows."""
    _configure_served_repo(tmp_path, monkeypatch)
    first = _mint_command(
        tmp_path, record_type="item.done", refs=_item_refs(4), payload={"to_status": "done"}
    )
    second = _mint_command(
        tmp_path, record_type="item.done", refs=_item_refs(5), payload={"to_status": "done"}
    )
    monkeypatch.setattr(
        cli_module._served, "read_records",
        lambda *args, **kwargs: {
            "records": [],
            "stream_high_water": {first.origin_stream_id: second.origin_seq},
        },
    )
    monkeypatch.setattr(
        cli_module._served, "read_decisions", lambda *args, **kwargs: {"decisions": []}
    )

    result = runner.invoke(cli, ["authority", "reconcile", "--apply", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["remote_stream_high_water"] == {first.origin_stream_id: 2}
    assert payload["applied_absent"] == 2
    assert payload["pending_after_served_high_water"] == []
    assert cli_module._authority_config.is_terminal_authority_decision(
        _rollout_paths(tmp_path), event_id=first.event_id
    )
    assert cli_module._authority_config.is_terminal_authority_decision(
        _rollout_paths(tmp_path), event_id=second.event_id
    )

    # The immutable rows remain for audit, but terminal local receipts must
    # not be surfaced as a future pending replay candidate.
    rerun = runner.invoke(cli, ["authority", "reconcile", "--json"])
    assert rerun.exit_code == 0, rerun.output
    rerun_payload = json.loads(rerun.output)
    assert rerun_payload["pending_after_served_high_water"] == []
    assert rerun_payload["absent_from_served_ledger"] == []


def test_authority_quarantine_is_local_only_and_requires_apply(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    command = _mint_command(
        tmp_path, record_type="item.done", refs=_item_refs(4), payload={"to_status": "done"}
    )
    argv = [
        "authority", "quarantine", "--stream-id", command.origin_stream_id,
        "--reason", "served audit has no authoritative disposition", "--json",
    ]
    preview = runner.invoke(cli, argv)
    assert preview.exit_code == 0, preview.output
    assert json.loads(preview.output)["applied"] is False
    assert not cli_module._authority_config.is_terminal_authority_decision(
        _rollout_paths(tmp_path), event_id=command.event_id
    )

    applied = runner.invoke(cli, [
        *argv[:-1], "--apply", "--acknowledge-undelivered",
        json.loads(preview.output)["acknowledgement"], "--json",
    ])
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output)["local_only"] is True
    assert cli_module._authority_config.is_terminal_authority_decision(
        _rollout_paths(tmp_path), event_id=command.event_id
    )


def test_authority_rollover_archives_only_a_fully_terminal_stream(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    command = _mint_command(
        tmp_path, record_type="item.done", refs=_item_refs(4), payload={"to_status": "done"}
    )
    paths = _rollout_paths(tmp_path)
    cli_module._authority_config.mark_terminal_authority_decision(
        paths, event_id=command.event_id, outcome="quarantined-divergent-stream",
        quarantine_reason="test terminal recovery",
    )
    argv = ["authority", "rollover", "--reason", "test stream exhausted", "--json"]
    preview = runner.invoke(cli, argv)
    assert preview.exit_code == 0, preview.output
    assert json.loads(preview.output)["applied"] is False
    applied = runner.invoke(cli, [
        *argv[:-1], "--apply", "--acknowledge-undelivered",
        json.loads(preview.output)["acknowledgement"], "--json",
    ])
    assert applied.exit_code == 0, applied.output
    payload = json.loads(applied.output)
    assert payload["applied"] is True
    assert Path(payload["archive_path"]).is_file()
    producer = outbox.open_outbox(paths.outbox_path)
    try:
        assert outbox.list_records(producer) == []
    finally:
        producer.close()


# ---------------------------------------------------------------------------
# decision.record (no served operation yet) routed to "unsupported"
# ---------------------------------------------------------------------------


@_requires_312
def test_served_authority_sync_routes_decision_record_to_unsupported(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    unsupported = _mint_command(
        tmp_path,
        record_type="decision.record",
        refs=_item_refs(2),
        payload={"kind": "withdraw", "rationale": "no longer needed"},
    )
    # A regular command after the unsupported record must still be sent --
    # unlike a credential gap, an unsupported record does not block anything.
    followup = _mint_command(
        tmp_path,
        record_type="item.transition",
        refs=_item_refs(3),
        payload={"to_status": "active"},
    )

    captured = {}

    def fake_batch_apply(profile, *, repo_id=None, records, idempotency_key):
        captured["records"] = records
        return {
            "repo_id": "repo-x",
            "results": [_decision_result(followup)],
        }

    monkeypatch.setattr(cli_module._served, "batch_apply", fake_batch_apply)

    result = runner.invoke(cli, ["authority", "sync", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["unsupported_command_event_ids"] == [unsupported.event_id]
    assert payload["pending_command_event_ids"] == []
    assert len(payload["decisions"]) == 1
    assert payload["decisions"][0]["event_id"] == followup.event_id

    # The unsupported record was never sent to the server.
    assert [r["event_id"] for r in captured["records"]] == [followup.event_id]


@_requires_312
def test_served_authority_sync_text_output_reports_unsupported(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    unsupported = _mint_command(
        tmp_path,
        record_type="decision.record",
        refs=_item_refs(2),
        payload={"kind": "withdraw", "rationale": "no longer needed"},
    )
    monkeypatch.setattr(
        cli_module._served,
        "batch_apply",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("should not be called: nothing left to send")
        ),
    )

    result = runner.invoke(cli, ["authority", "sync"])
    assert result.exit_code == 0, result.output
    assert "1 unsupported" in result.output
    assert "not supported over the served batch operation" in result.output
    assert unsupported.event_id in result.output
    assert f"Context: repo={tmp_path.name} (source=marker) backend=served" in result.output


@_requires_312
def test_served_authority_sync_skips_a_terminal_rejection_and_replays_followup(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    rejected = _mint_command(
        tmp_path,
        record_type="item.transition",
        refs=_item_refs(4),
        payload={"to_status": "active"},
        actor="wrong-actor",
    )
    followup = _mint_command(
        tmp_path,
        record_type="item.transition",
        refs=_item_refs(5),
        payload={"to_status": "active"},
    )
    cli_module._authority_config.mark_terminal_authority_decision(
        _rollout_paths(tmp_path), event_id=rejected.event_id, outcome="rejected"
    )
    captured = {}

    def fake_batch_apply(profile, *, repo_id=None, records, idempotency_key):
        captured["event_ids"] = [record["event_id"] for record in records]
        return {"repo_id": "repo-x", "results": [_decision_result(followup)]}

    monkeypatch.setattr(cli_module._served, "batch_apply", fake_batch_apply)

    result = runner.invoke(cli, ["authority", "sync"])
    assert result.exit_code == 0, result.output
    assert captured["event_ids"] == [followup.event_id]
    assert cli_module._authority_config.is_terminal_authority_decision(
        _rollout_paths(tmp_path), event_id=followup.event_id
    )


# ---------------------------------------------------------------------------
# Batch-size chunking
# ---------------------------------------------------------------------------


@_requires_312
def test_served_authority_sync_splits_batches_by_batch_size_with_separate_keys(
    runner, tmp_path, monkeypatch
):
    _configure_served_repo(tmp_path, monkeypatch)
    records = [
        _append_observation(tmp_path, payload={"n": i}) for i in range(3)
    ]

    calls = []

    def fake_batch_apply(profile, *, repo_id=None, records, idempotency_key):
        calls.append((list(records), idempotency_key))
        return {
            "repo_id": "repo-x",
            "results": [{"kind": "record", "event_id": r["event_id"], "event_type": r["event_type"], "ingest_offset": 1, "duplicate": False} for r in records],
        }

    monkeypatch.setattr(cli_module._served, "batch_apply", fake_batch_apply)

    result = runner.invoke(cli, ["authority", "sync", "--batch-size", "2", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["uploaded_observation_count"] == 3

    assert len(calls) == 2
    first_records, first_key = calls[0]
    second_records, second_key = calls[1]
    assert len(first_records) == 2
    assert len(second_records) == 1
    assert first_key != second_key
    assert first_key == cli_module._application.batch_idempotency_key(records[:2])
    assert second_key == cli_module._application.batch_idempotency_key(records[2:])


# ---------------------------------------------------------------------------
# served mode does not require enforce mode
# ---------------------------------------------------------------------------


@_requires_312
@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
def test_served_authority_sync_does_not_require_enforce_mode(
    runner, tmp_path, monkeypatch, mode
):
    _configure_served_repo(tmp_path, monkeypatch)
    if mode != "off":
        cli_module._authority_config.set_authority_command_mode(mode, cwd=tmp_path)

    monkeypatch.setattr(
        cli_module._served,
        "batch_apply",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("should not be called: empty outbox")
        ),
    )

    result = runner.invoke(cli, ["authority", "sync", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    # The fixture's fake .git is no real checkout: nothing is harvested.
    assert payload.pop("release_trailers")["status"] == "skipped"
    assert payload == {
        "uploaded_observation_count": 0,
        "decisions": [],
        "pending_command_event_ids": [],
        "unsupported_command_event_ids": [],
        "pending_evidence_request_ids": [],
        "pending_reserve_request_ids": [],
        "pending_proposal_request_ids": [],
    }


def test_local_authority_sync_still_requires_enforce_mode(runner, tmp_path, monkeypatch):
    """Confirms the served gate above does not weaken the local/remote path."""
    monkeypatch.delenv("SPRINTCTL_BACKEND", raising=False)
    (tmp_path / ".git").mkdir()
    result = runner.invoke(cli, ["authority", "sync"])
    assert result.exit_code != 0
    assert "authority sync requires enforce mode" in result.output


@_requires_312
def test_served_authority_reconcile_rejection_reaches_the_operator_as_a_cli_error(
    runner, tmp_path, monkeypatch
):
    """A served refusal during the audit must not reach the operator raw.

    ``authority reconcile`` read the served ledger through ``_served`` directly
    instead of ``_run_served``, so a rejected invocation -- the served authority
    refusing the audit for this identity -- left the CLI with no operator
    message at all and propagated ``InvocationRejectedError`` out of the command
    callback as a traceback.  Every other served failure renders as one
    ``Error: served ... failed: ...`` line.
    """

    class _Rejected(Exception):
        __module__ = "vuoro_client.errors"

    _configure_served_repo(tmp_path, monkeypatch)
    _mint_command(
        tmp_path,
        record_type="item.done",
        refs=_item_refs(4),
        payload={"to_status": "done"},
    )

    def _reject(*_args, **_kwargs):
        raise _Rejected(
            "not-authorized: authority audit is not available to this identity"
        )

    monkeypatch.setattr(cli_module._served, "read_records", _reject)

    result = runner.invoke(cli, ["authority", "reconcile", "--json"])

    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert isinstance(result.exception, SystemExit)
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert lines == [
        "Error: served authority reconcile failed: not-authorized: "
        "authority audit is not available to this identity"
    ]


@_requires_312
def test_served_authority_reconcile_decision_rejection_is_a_cli_error(
    runner, tmp_path, monkeypatch
):
    """The decision page read shares the record page read's failure surface."""

    class _Rejected(Exception):
        __module__ = "vuoro_client.errors"

    _configure_served_repo(tmp_path, monkeypatch)
    command = _mint_command(
        tmp_path,
        record_type="item.done",
        refs=_item_refs(4),
        payload={"to_status": "done"},
    )

    monkeypatch.setattr(
        cli_module._served, "read_records",
        lambda *args, **kwargs: {
            "records": [
                {
                    "ingest_offset": 12,
                    "record": cli_module._served_record_argument(command),
                }
            ],
        },
    )

    def _reject(*_args, **_kwargs):
        raise _Rejected("not-authorized: decision ledger is not readable")

    monkeypatch.setattr(cli_module._served, "read_decisions", _reject)

    result = runner.invoke(cli, ["authority", "reconcile", "--json"])

    assert result.exit_code == 1
    assert "Traceback" not in result.output
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert lines == [
        "Error: served authority reconcile failed: "
        "not-authorized: decision ledger is not readable"
    ]
