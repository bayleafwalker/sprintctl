"""The authority doctor and rollover must name every condition and the way out of it.

Every outbox and served ledger here is synthetic.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import errno
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import stat
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from uuid import uuid4

import pytest

from sprintctl import (
    authority_config, authority_doctor as doctor, evidence_intake, outbox, projection_reads,
    proposal_intake, reserve_intake,
)
from sprintctl.cli import cli
from sprintctl.vuoro_credentials import CredentialResolutionError

from tests.test_authority_recovery import ACK, _digest, _quarantine, _rollover
from tests.test_authority_retired_records import (
    _append_historical, _append_note, _reconcile, _serve, _transition,
)
from tests.test_authority_rollover_races import _event_ids, closed  # noqa: F401 - fixture
from tests.test_served_authority_sync import (
    _append_observation, _configure_served_repo, _decision_result, _rollout_paths,
)

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 12), reason="served mode requires Python 3.12+"
)
GRANTS = {"work.lifecycle.arbitrate": "work:lifecycle", "work.batch.apply": "work:batch"}


def _owner(monkeypatch, records, high_water, *, authorities=("work:batch", "work:lifecycle", "work:read"),
           required=GRANTS):
    identity = {"actor": "owner"}
    if authorities is not None:
        identity["authorities"] = authorities if isinstance(authorities, str) else list(authorities)
    monkeypatch.setattr(doctor.served, "identity_current", lambda *a, repo_id: {"repo_id": repo_id, **identity})
    monkeypatch.setattr(doctor.served, "required_authorities", lambda *a: dict(required))
    monkeypatch.setattr(doctor.served, "read_records", lambda *a, repo_id, **k: {
        "repo_id": repo_id,
        "records": [{"ingest_offset": n, "record": r if isinstance(r, dict) else asdict(r)}
                    for n, r in enumerate(records, 1)],
        "stream_high_water": high_water,
    })


# --- retired records -------------------------------------------------------

@pytest.fixture
def mixed(tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    records = [_append_note(tmp_path), _append_historical(tmp_path, "claim.renew"), _append_note(tmp_path)]
    return _rollout_paths(tmp_path), records, records[0].origin_stream_id


def test_retired_records_are_reported_and_the_stream_is_still_judged(mixed, monkeypatch):
    paths, records, stream = mixed
    _owner(monkeypatch, records, {stream: 3})
    checks = doctor.diagnose(paths, None, repo_id="repo", check_permissions=False)["checks"]
    assert checks["local_sequence"]["status"] == "pass"
    assert checks["local_sequence"]["retired_record_count"] == 1
    assert checks["local_sequence"]["retired_records"] == [
        {"origin_seq": 2, "event_id": records[1].event_id, "event_type": "claim.renew"}]
    assert checks["server_sequence"]["reason"] == "server-client-committed-prefix-aligned"
    assert checks["server_sequence"]["compared_records"] == 3
    assert checks["stream_quarantine"]["status"] == "pass"


def test_an_undelivered_retired_record_is_named_as_the_blocker(mixed, monkeypatch):
    paths, records, stream = mixed
    _owner(monkeypatch, records[:1], {stream: 1})
    check = doctor.diagnose(paths, None, repo_id="repo")["checks"]["server_sequence"]
    assert (check["status"], check["reason"]) == ("fail", "retired-record-blocks-stream")
    assert check["blocking_record"]["origin_seq"] == 2
    assert check["next_command"] == "sprintctl authority reconcile --json"
    assert any("sequence 2 (claim.renew)" in line for line in doctor.render_details(check))


def test_a_changed_retired_record_is_divergence(mixed, monkeypatch):
    paths, records, stream = mixed
    changed = [records[0], {**asdict(records[1]), "actor": "someone-else"}, records[2]]
    _owner(monkeypatch, changed, {stream: 3})
    check = doctor.diagnose(paths, None, repo_id="repo")["checks"]["server_sequence"]
    assert (check["status"], check["reason"]) == ("fail", "server-client-record-divergence")


def test_a_gap_beside_retired_records_still_fails(mixed):
    paths, _, _ = mixed
    with sqlite3.connect(paths.outbox_path) as conn:
        conn.execute("UPDATE outbox_stream SET next_origin_seq=9")
    assert doctor.local_snapshot(paths.outbox_path)["reason"] == "local-sequence-gap-or-mismatch"


def test_a_type_that_was_never_valid_stays_unknown(tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    _append_historical(tmp_path, "never.valid")
    assert doctor.local_snapshot(_rollout_paths(tmp_path).outbox_path)["status"] == "unknown"


# --- authorization of the command operations ---------------------------------

@pytest.mark.parametrize("authorities, required, status, reason", [
    (("work:read", "work:lifecycle", "work:batch"), GRANTS, "pass", "owner-reported-authorities-cover-commands"),
    (("work:read", "work:batch"), GRANTS, "fail", "command-authority-missing"),
    ((), GRANTS, "fail", "command-authority-missing"),
    (None, GRANTS, "unknown", "owner-does-not-report-authorities"),
    ("work:lifecycle work:batch", GRANTS, "unknown", "owner-does-not-report-authorities"),
    ((1, "work:batch"), GRANTS, "unknown", "owner-does-not-report-authorities"),
    (("work:batch",), {"work.batch.apply": "work:batch"}, "fail", "command-operation-not-served"),
    (("work:batch",), {**GRANTS, "work.lifecycle.arbitrate": None}, "unknown", "required-authority-not-published"),
])
def test_command_authorization_needs_the_owner_to_report_the_grant(
    mixed, monkeypatch, authorities, required, status, reason
):
    paths, records, stream = mixed
    _owner(monkeypatch, records, {stream: 3}, authorities=authorities, required=required)
    report = doctor.diagnose(paths, None, repo_id="repo")
    check = report["checks"]["command_authorization"]
    assert (check["status"], check["reason"]) == (status, reason)
    if status != "pass":
        assert report["status"] != "pass"
    if reason == "command-authority-missing":
        assert "work.lifecycle.arbitrate needs work:lifecycle" in doctor.render_details(check)


def test_unreadable_catalog_leaves_authorization_unknown(mixed, monkeypatch):
    paths, records, stream = mixed
    _owner(monkeypatch, records, {stream: 3})

    def unavailable(*args):
        raise TimeoutError("private detail")

    monkeypatch.setattr(doctor.served, "required_authorities", unavailable)
    report = doctor.diagnose(paths, None, repo_id="repo")
    assert report["checks"]["command_authorization"]["status"] == "unknown"
    assert "private detail" not in json.dumps(report)


@pytest.mark.parametrize("identity, expected", [
    (SimpleNamespace(actor="a", authorities=frozenset({"work:read", "work:batch"})), ["work:batch", "work:read"]),
    (SimpleNamespace(actor="a", authorities=frozenset()), []),
    (SimpleNamespace(actor="a"), None),
    (SimpleNamespace(actor="a", authorities=frozenset({"work:read"}), delegation=object()), None),
])
def test_the_owner_reports_its_callers_authorities_or_nothing(conn, identity, expected):
    import jsonschema
    from sprintctl import db
    from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS
    from tests.test_work_application import _application

    app = _application(store=conn, backend=db)
    result = app._identity_current({}, SimpleNamespace(identity=identity))
    assert result.get("authorities") == expected
    [contract] = [c for c in WORK_OPERATION_CONTRACTS if c.name == "work.identity.current"]
    jsonschema.validate(result, contract.result_schema)


# --- local and served damage ---------------------------------------------------

@pytest.mark.parametrize("target, mode, wanted", [("file", 0o644, "600"), ("directory", 0o755, "700")])
@pytest.mark.parametrize("command", [
    ["authority", "reconcile"], ["authority", "status"], ["authority", "sync"],
    ["authority", "rollover", "--reason", "test"],
    ["item", "status", "--id", "42", "--status", "active"],
])
def test_a_loose_receipt_is_a_stated_condition(
    runner, tmp_path, monkeypatch, command, target, mode, wanted
):
    _configure_served_repo(tmp_path, monkeypatch)
    record = _transition(tmp_path, 42)
    paths = _rollout_paths(tmp_path)
    authority_config.mark_terminal_authority_decision(paths, event_id=record.event_id, outcome="accepted")
    path = paths.terminal_dir if target == "directory" else paths.terminal_dir / f"{record.event_id}.json"
    path.chmod(mode)
    result = runner.invoke(cli, command)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "unsafe permissions" in result.output
    assert f"chmod {wanted} {path}" in result.output
    assert stat.S_IMODE(path.stat().st_mode) == mode


def _damage_local(path, event_id, column="payload_sha256", value="0" * 64):
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER IF EXISTS outbox_record_is_immutable_update")
        conn.execute(f"UPDATE outbox_record SET {column}=? WHERE event_id=?", (value, event_id))


def test_a_damaged_served_record_has_one_way_out(runner, tmp_path, monkeypatch):
    """Reconcile and the doctor give the same step, and neither sends you to the other."""
    _configure_served_repo(tmp_path, monkeypatch)
    record = _transition(tmp_path, 42)
    remote = {**asdict(record), "payload_sha256": "0" * 64}
    _serve(monkeypatch, records=[remote], decisions=[_decision_result(record)],
           high_water={record.origin_stream_id: 1})
    [conflict] = _reconcile(runner)["conflicts"]
    assert conflict["reason"] == "served-record-invalid"
    assert conflict["next_step"] in runner.invoke(cli, ["authority", "reconcile"]).output
    refused = runner.invoke(cli, ["authority", "reconcile", "--apply"])
    assert refused.exit_code == 1 and "no local receipts were written" in refused.output

    _owner(monkeypatch, [remote], {record.origin_stream_id: 1})
    check = doctor.diagnose(_rollout_paths(tmp_path), None, repo_id="repo")["checks"]["server_sequence"]
    assert (check["status"], check["reason"]) == ("fail", "server-record-integrity-invalid")
    assert check["next_step"] == conflict["next_step"]
    assert "ingest offset 1" in check["next_step"] and "operator" in check["next_step"]
    for step in (check, conflict):
        assert "next_command" not in step and "sprintctl authority" not in step["next_step"]


@pytest.mark.parametrize("column, value", [
    ("payload_sha256", "0" * 64), ("actor", ""), ("actor", "someone-else"), ("event_type", "item.done"),
])
def test_a_damaged_local_copy_of_a_decided_command_is_settled_not_reissued(
    runner, tmp_path, monkeypatch, column, value
):
    _configure_served_repo(tmp_path, monkeypatch)
    records = [_transition(tmp_path, 41), _transition(tmp_path, 42)]
    stream, paths = records[0].origin_stream_id, _rollout_paths(tmp_path)
    _damage_local(paths.outbox_path, records[1].event_id, column, value)
    _serve(monkeypatch, records=[asdict(r) for r in records],
           decisions=[_decision_result(r) for r in records], high_water={stream: 2})
    report = _reconcile(runner)
    assert report["conflicts"] == [] and report["undelivered"] == []
    [whole, damaged] = report["confirmed"]
    assert whole["event_id"] == records[0].event_id and "local_damage" not in whole
    assert (damaged["event_id"], damaged["outcome"]) == (records[1].event_id, "accepted")
    assert damaged["local_damage"]
    assert damaged["next_commands"][0] == "sprintctl authority reconcile --apply"
    text = runner.invoke(cli, ["authority", "reconcile"]).output
    assert f"the server accepted {records[1].event_id}" in text
    assert "Do not issue it again" in text and "item status" not in text and "quarantine" not in text
    # The advice works: both commands are settled, and closing the stream needs no acknowledgement.
    assert runner.invoke(cli, ["authority", "reconcile", "--apply"]).exit_code == 0
    result = _rollover(runner, "--apply")
    assert result.exit_code == 0, result.output
    _owner(monkeypatch, records, {stream: 2})
    archived = doctor.diagnose(paths, None, repo_id="repo")["streams"][1]
    assert (archived["status"], archived["not_on_server_count"]) == ("pass", 0)


def test_a_decided_command_in_conflict_is_never_offered_for_reissue(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    accepted = _transition(tmp_path, 41)
    _append_historical(tmp_path, "claim.renew")
    _serve(monkeypatch, records=[{**asdict(accepted), "actor": "someone-else"}], decisions=[_decision_result(accepted)],
           high_water={accepted.origin_stream_id: 1})
    report = _reconcile(runner)
    assert report["conflicts"][0]["reason"] == "semantic-record-mismatch"
    [row] = [r for r in report["undelivered"] if r["event_id"] == accepted.event_id]
    assert row["delivery"] == "accepted" and "do not reissue" in row["reissue"]


def test_closing_a_stream_offline_gives_no_command_to_repeat(runner, tmp_path, monkeypatch):
    """Without the server, any request may have been accepted."""
    _configure_served_repo(tmp_path, monkeypatch)
    record = _transition(tmp_path, 42)
    dry = _quarantine(runner, record.origin_stream_id)
    assert "may already have been accepted" in dry.output
    assert "item status" not in dry.output
    assert _quarantine(runner, record.origin_stream_id, "--apply", ACK, _digest(dry)).exit_code == 0
    assert "item status" not in _rollover(runner).output


@pytest.mark.parametrize("settled, wanted", [(False, "reconcile"), (True, "rollover")])
def test_the_doctor_names_a_damaged_local_record(tmp_path, monkeypatch, settled, wanted):
    _configure_served_repo(tmp_path, monkeypatch)
    record, paths = _transition(tmp_path, 42), _rollout_paths(tmp_path)
    if settled:
        authority_config.mark_terminal_authority_decision(paths, event_id=record.event_id, outcome="accepted")
    _damage_local(paths.outbox_path, record.event_id)
    _owner(monkeypatch, [record], {record.origin_stream_id: 1})
    check = doctor.diagnose(paths, None, repo_id="repo")["checks"]["local_sequence"]
    assert (check["status"], check["reason"]) == ("fail", "local-record-invalid")
    assert (check["origin_seq"], check["event_id"]) == (1, record.event_id)
    assert check["next_command"].startswith(f"sprintctl authority {wanted}")


def test_a_payload_no_command_can_read_has_a_stated_step(tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    record, paths = _transition(tmp_path, 42), _rollout_paths(tmp_path)
    _damage_local(paths.outbox_path, record.event_id, "payload", "{private")
    check = doctor.local_snapshot(paths.outbox_path)
    assert (check["status"], check["reason"], check["origin_seq"]) == ("fail", "local-record-unreadable", 1)
    assert "backup" in check["next_step"] and "private" not in json.dumps(check)


def test_an_unreadable_live_outbox_has_a_next_command(tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    _append_historical(tmp_path, "never.valid")
    check = doctor.local_snapshot(_rollout_paths(tmp_path).outbox_path)
    assert check["reason"] == "outbox-inspection-unavailable"
    assert check["next_command"].startswith("sprintctl authority reconcile")


def test_a_damaged_retired_record_is_damage_not_divergence(mixed, monkeypatch):
    paths, records, stream = mixed
    remote = {**asdict(records[1]), "payload": {"changed": True}}
    _owner(monkeypatch, [records[0], remote, records[2]], {stream: 3})
    check = doctor.diagnose(paths, None, repo_id="repo")["checks"]["server_sequence"]
    assert (check["reason"], check["ingest_offset"]) == ("server-record-integrity-invalid", 2)


def _damaged_stream(tmp_path, monkeypatch, *, column="payload_sha256", value="0" * 64):
    """An observation, a request damaged before it was sent, and another observation."""
    _configure_served_repo(tmp_path, monkeypatch)
    records = [_append_note(tmp_path), _transition(tmp_path, 42), _append_note(tmp_path)]
    _damage_local(_rollout_paths(tmp_path).outbox_path, records[1].event_id, column, value)
    return _rollout_paths(tmp_path), records, records[0].origin_stream_id


def _strict_server(monkeypatch, records=()):
    """A server that admits whole, in-order batches of undamaged records."""
    ledger = [asdict(r) for r in records]

    def apply(*args, records, **kwargs):
        admitted = []
        for raw in records:
            record = outbox.OutboxRecord(**raw)
            if not doctor._payload_intact(record) or not record.actor:
                raise RuntimeError("payload-digest-mismatch: record payload digest does not match")
            expected = sum(r["origin_stream_id"] == record.origin_stream_id for r in ledger + admitted) + 1
            if record.origin_seq > expected:
                raise RuntimeError(f"origin stream '{record.origin_stream_id}' expected sequence "
                                   f"{expected}, received {record.origin_seq}")
            if record.origin_seq == expected:
                admitted.append(raw)
        ledger.extend(admitted)
        return {"results": [{"kind": "record", "event_id": r["event_id"]} for r in records]}

    def serve():
        high_water = {}
        for raw in ledger:
            high_water[raw["origin_stream_id"]] = raw["origin_seq"]
        _serve(monkeypatch, records=ledger, high_water=high_water)
        monkeypatch.setattr(doctor.served, "batch_apply", lambda *a, **k: (apply(*a, **k), serve())[0])

    serve()
    return ledger


@pytest.mark.parametrize("column, value", [
    ("payload_sha256", "0" * 64), ("actor", ""), ("actor", "someone-else"), ("payload", "[]"),
])
def test_a_request_damaged_before_it_was_sent_has_one_path_that_ends(
    runner, tmp_path, monkeypatch, column, value
):
    paths, records, stream = _damaged_stream(tmp_path, monkeypatch, column=column, value=value)
    ledger = _strict_server(monkeypatch)
    bad = records[1].event_id
    # Sync delivers what it can and names the record; it does not fail the same way for ever.
    sync = runner.invoke(cli, ["authority", "sync"])
    assert sync.exit_code == 1 and bad in sync.output and "damaged" in sync.output
    assert [raw["event_id"] for raw in ledger] == [records[0].event_id]
    # Another request is refused before it is recorded, and so is this one.
    monkeypatch.setattr(doctor.served, "read_item", lambda *a, **k: {
        "item": {"id": 7, "status": "pending", "aggregate_uuid": str(uuid4())}})
    for item in ("7", "42"):
        refused = runner.invoke(cli, ["item", "status", "--id", item, "--status", "active"])
        assert refused.exit_code == 1 and bad in refused.output, refused.output
        assert "authority reconcile" in refused.output
    assert len(_records(paths.outbox_path)) == 3

    _owner(monkeypatch, ledger, {stream: 1})
    local = doctor.diagnose(paths, None, repo_id="repo")["checks"]["local_sequence"]
    assert (local["reason"], local["event_id"]) == ("local-record-invalid", bad)
    assert local["next_command"] == "sprintctl authority reconcile --json"
    _strict_server(monkeypatch, [records[0]])
    report = _reconcile(runner)
    [blocker] = report["stream_blockers"]
    assert (blocker["event_id"], blocker["state"]) == (bad, "damaged")
    assert [c.split("--")[0].strip() for c in blocker["next_commands"]] == [
        "sprintctl authority quarantine", "sprintctl authority rollover"]
    assert not any("authority sync" in c for c in blocker["next_commands"])
    [row] = [r for r in report["undelivered"] if r["event_id"] == bad]
    assert row["damaged"] and "item status" not in row["reissue"]
    # The path ends: the stream closes, the doctor passes and a new request is not blocked.
    digest = _digest(_quarantine(runner, stream))
    assert _quarantine(runner, stream, "--apply", ACK, digest).exit_code == 0
    dry = _rollover(runner)
    assert f"sequence 2 ({bad}) is damaged" in dry.output
    assert _rollover(runner, "--apply", ACK, _digest(dry)).exit_code == 0
    fresh = _append_note(tmp_path)
    _owner(monkeypatch, [records[0], fresh], {fresh.origin_stream_id: 1})
    report = doctor.diagnose(paths, None, repo_id="repo", check_permissions=False)
    assert [(r["status"], r["reason"]) for r in report["streams"]] == [
        ("pass", "server-client-committed-prefix-aligned"), ("pass", "archive-complete")]
    assert report["streams"][1]["damaged_sequences"] == [2]
    # Only the damage that was there at the time is excused.
    archive = Path(report["streams"][1]["path"])
    _damage_local(archive, records[2].event_id)
    assert doctor.diagnose(paths, None, repo_id="repo")["streams"][1]["reason"] == "archived-record-damaged"


def test_sync_names_a_damaged_record_with_nothing_after_it(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    record = _transition(tmp_path, 42)
    _damage_local(_rollout_paths(tmp_path).outbox_path, record.event_id)
    _strict_server(monkeypatch)
    result = runner.invoke(cli, ["authority", "sync"])
    assert result.exit_code == 1
    assert record.event_id in result.output and "sequence 1" in result.output
    assert "sprintctl authority reconcile" in result.output


def test_an_intact_record_the_server_would_always_refuse_is_named_too(runner, tmp_path, monkeypatch):
    """It was stored as it is now, so only the server's own validation shows it."""
    _configure_served_repo(tmp_path, monkeypatch)
    _strict_server(monkeypatch)
    record = _append_observation(tmp_path, payload={"schema_version": "sprintctl-item-evidence/v1"})
    result = runner.invoke(cli, ["authority", "sync"])
    assert result.exit_code == 1 and record.event_id in result.output
    [blocker] = _reconcile(runner)["stream_blockers"]
    assert blocker["state"] == "damaged"
    assert blocker["next_commands"] == ["sprintctl authority rollover --reason '<why>'"]


def test_a_damaged_observation_that_was_delivered_does_not_stop_sync(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    records = [_append_note(tmp_path), _append_note(tmp_path)]
    ledger = _strict_server(monkeypatch, records[:1])
    _damage_local(_rollout_paths(tmp_path).outbox_path, records[0].event_id)
    assert runner.invoke(cli, ["authority", "sync"]).exit_code == 0
    assert [raw["event_id"] for raw in ledger] == [r.event_id for r in records]


@pytest.mark.parametrize("change", [
    {"origin_seq": 7}, {"origin_stream_id": "11111111-1111-4111-8111-111111111111"},
])
def test_a_damaged_copy_the_server_holds_at_another_position_is_a_conflict(
    runner, tmp_path, monkeypatch, change
):
    """Its content cannot be compared, so only the position tells it from another record."""
    _configure_served_repo(tmp_path, monkeypatch)
    record = _transition(tmp_path, 42)
    _damage_local(_rollout_paths(tmp_path).outbox_path, record.event_id)
    _serve(monkeypatch, records=[{**asdict(record), **change}], decisions=[_decision_result(record)],
           high_water={record.origin_stream_id: 1})
    report = _reconcile(runner)
    assert report["confirmed"] == []
    assert report["conflicts"][0]["reason"] == "semantic-record-mismatch"
    assert runner.invoke(cli, ["authority", "reconcile", "--apply"]).exit_code == 1


# --- observations the server already has -------------------------------------------

def test_a_delivered_observation_is_listed_and_not_offered_again(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    records = [_append_note(tmp_path), _append_note(tmp_path)]
    stream = records[0].origin_stream_id
    # Rollover alone cannot know, so it says how to find out.
    for row in json.loads(_rollover(runner, "--json").output)["undelivered"]:
        assert row["delivery"] == "unknown"
        assert "may already be on the server" in row["reissue"] and "reconcile" in row["reissue"]
    _serve(monkeypatch, records=[asdict(records[0])], high_water={stream: 1})
    report = _reconcile(runner)
    assert [r["event_id"] for r in report["delivered_observations"]] == [records[0].event_id]
    assert report["applied_delivered_observations"] == 0
    assert records[0].event_id in runner.invoke(cli, ["authority", "reconcile"]).output
    assert len(json.loads(_rollover(runner, "--json").output)["undelivered"]) == 2, "a dry run writes nothing"
    assert _reconcile(runner, "--apply")["applied_delivered_observations"] == 1
    assert [r["event_id"] for r in json.loads(_rollover(runner, "--json").output)["undelivered"]] == [
        records[1].event_id]
    assert _reconcile(runner)["delivered_observations"] == []
    # A later run adds to the proof.
    _serve(monkeypatch, records=[asdict(records[1])], high_water={stream: 2})
    assert _reconcile(runner, "--apply")["applied_delivered_observations"] == 1
    assert _rollover(runner, "--apply").exit_code == 0


def test_a_damaged_observation_is_delivered_only_at_its_own_position(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    record = _append_note(tmp_path)
    _damage_local(_rollout_paths(tmp_path).outbox_path, record.event_id)
    high_water = {record.origin_stream_id: 1}
    _serve(monkeypatch, records=[{**asdict(record), "origin_seq": 7}], high_water=high_water)
    report = _reconcile(runner)
    assert report["delivered_observations"] == []
    assert report["conflicts"][0]["reason"] == "semantic-record-mismatch"
    _serve(monkeypatch, records=[asdict(record)], high_water=high_water)
    assert len(_reconcile(runner)["delivered_observations"]) == 1


@pytest.mark.parametrize("change, reason", [
    ({"actor": "someone-else"}, "semantic-record-mismatch"),
    ({"origin_seq": 7}, "semantic-record-mismatch"),
    ({"payload_sha256": "0" * 64}, "served-record-invalid"),
])
def test_an_observation_the_server_holds_differently_is_not_delivered(
    runner, tmp_path, monkeypatch, change, reason
):
    _configure_served_repo(tmp_path, monkeypatch)
    record = _append_note(tmp_path)
    _serve(monkeypatch, records=[{**asdict(record), **change}], high_water={record.origin_stream_id: 1})
    report = _reconcile(runner, "--apply")
    assert report["delivered_observations"] == []
    [conflict] = report["conflicts"]
    assert (conflict["event_id"], conflict["reason"]) == (record.event_id, reason)
    assert record.event_id in _rollover(runner).output


def test_a_broken_delivery_record_proves_nothing_and_is_replaced(runner, tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    record, paths = _append_note(tmp_path), _rollout_paths(tmp_path)
    _serve(monkeypatch, records=[asdict(record)], high_water={record.origin_stream_id: 1})
    _reconcile(runner, "--apply")
    [path] = paths.state_dir.glob("*.delivered.json")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for content in ("{private", "[]", json.dumps({"origin_stream_id": str(uuid4()), "event_ids": [record.event_id]})):
        path.write_text(content)
        assert record.event_id in _rollover(runner).output
    _reconcile(runner, "--apply")
    assert record.event_id not in _rollover(runner).output
    path.chmod(0o644)
    refused = _rollover(runner)
    assert refused.exit_code == 1 and f"chmod 600 {path}" in refused.output


# --- refused values are not repeated --------------------------------------------------

SECRET = "postgresql://user:pa55-word@host/db"


@pytest.mark.parametrize("module, valid", [
    (authority_config, {"mode": "off", "version": 1}), (projection_reads, {"enabled": False, "version": 1}),
])
@pytest.mark.parametrize("content", [
    lambda valid: {**valid, "version": SECRET}, lambda valid: {**valid, SECRET: 1},
    lambda valid: {SECRET: 1}, lambda valid: {name: SECRET for name in valid}, lambda valid: SECRET,
])
def test_a_refused_config_value_is_not_repeated(tmp_path, module, valid, content):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(content(valid)))
    with pytest.raises(ValueError) as caught:
        module._parse_config(path)
    assert "pa55" not in str(caught.value)


# --- why a served read failed ----------------------------------------------------

class _Refused(RuntimeError):
    def __init__(self, status, code):
        super().__init__("secret-token-in-message")
        self.code, self.status_code = code, status


def _http_refusal(status, code):
    error = RuntimeError("secret-token-in-message")
    error.response = SimpleNamespace(status_code=status, json=lambda: {"error": {"code": code}})
    return error


@pytest.mark.parametrize("operation, check", [
    ("identity_current", "authenticated_identity"), ("required_authorities", "command_authorization"),
    ("read_records", "server_sequence"),
])
@pytest.mark.parametrize("error, status, reason", [
    (ConnectionRefusedError("secret-token-in-message"), "unknown", "server-unreachable"),
    (TimeoutError("secret-token-in-message"), "unknown", "server-unreachable"),
    (_http_refusal(503, None), "unknown", "server-unreachable"),
    (_Refused(401, "identity-revoked"), "fail", "credential-revoked"),
    (_http_refusal(401, "identity-revoked"), "fail", "credential-revoked"),
    (_Refused(401, "identity-required"), "fail", "credential-not-accepted"),
    (_Refused(403, "repo-unauthorized"), "fail", "repository-not-authorized"),
    (_Refused(403, "authority-denied"), "fail", "read-authority-missing"),
    (_Refused(403, "secret-token-in-message"), "fail", "read-authority-missing"),
    (CredentialResolutionError("secret-token-in-message"), "fail", "credential-file-unusable"),
    (RuntimeError("secret-token-in-message"), "unknown", None),
])
def test_each_served_failure_is_told_apart_and_never_quoted(
    runner, mixed, monkeypatch, operation, check, error, status, reason
):
    paths, records, stream = mixed
    _owner(monkeypatch, records, {stream: 3})

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(doctor.served, operation, fail)
    report = doctor.diagnose(paths, None, repo_id="repo")
    row = report["checks"][check]
    assert row["status"] == status
    assert row["reason"] == reason or reason is None and row["reason"].endswith("-unavailable")
    assert row["next_step"]
    text = runner.invoke(cli, ["authority", "doctor", "--served"]).output
    assert row["next_step"] in text
    assert "secret-token" not in json.dumps(report) + text


# --- a verdict for every stream ----------------------------------------------------

def _healthy_after_rollover(closed, tmp_path, monkeypatch, served_ids=()):
    """Roll the stream over, start a clean one, and serve both."""
    old = _records(closed["paths"].outbox_path)
    assert closed["apply"]().exit_code == 0
    new = _append_note(tmp_path)
    served = [r for r in old if r.event_id in served_ids] + [new]
    _owner(monkeypatch, served, {new.origin_stream_id: 1})
    return new


def _records(path):
    conn = outbox.open_outbox(path)
    try:
        return outbox.list_records(conn)
    finally:
        conn.close()


def _judge(closed):
    report = doctor.diagnose(closed["paths"], None, repo_id="repo", check_permissions=False)
    return report, report["checks"]["archived_streams"], report["streams"][1:]


def _run(command):
    subprocess.run(["sh", "-c", command], check=True)


def test_every_stream_has_a_verdict(runner, tmp_path, monkeypatch, closed):  # noqa: F811
    new = _healthy_after_rollover(closed, tmp_path, monkeypatch, served_ids=closed["ids"][:1])
    report, summary, [archive] = _judge(closed)
    assert report["streams"][0] == {
        "role": "current", "path": str(closed["paths"].outbox_path), "stream_id": new.origin_stream_id,
        "status": "pass", "reason": "server-client-committed-prefix-aligned",
    }
    assert summary == {"status": "pass", "reason": "every-archived-stream-complete", "archive_count": 1}
    assert archive == {
        "role": "archive", "path": str(closed["archive"]), "stream_id": closed["archive"].name.split(".")[1],
        "status": "pass", "reason": "archive-complete", "record_count": 3, "not_on_server_count": 2,
    }
    text = runner.invoke(cli, ["authority", "doctor", "--served", "--check-sequence"]).output
    assert "2 of 3 record(s) never reached the server" in text


def _garbage(path):
    path.write_bytes(b"garbage" * 1000)


def _lose_a_row(path):
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER outbox_record_is_immutable_delete")
        conn.execute("DELETE FROM outbox_record WHERE origin_seq=2")


@pytest.mark.parametrize("harm, reason", [
    (_garbage, "archive-unreadable"),
    (lambda path: path.write_bytes(b""), "archive-unreadable"),
    (_lose_a_row, "archive-unreadable"),
    (Path.unlink, "archive-missing"),
    (lambda path: (path.unlink(), path.mkdir()), "archive-not-regular"),
    (lambda path: (path.unlink(), outbox.open_outbox(path).close()), "archive-holds-another-stream"),
    (lambda path: _damage_local(path, _event_ids(path)[2]), "archived-record-damaged"),
])
def test_a_harmed_archive_fails_the_preflight_and_has_a_way_out(
    runner, tmp_path, monkeypatch, closed, harm, reason  # noqa: F811
):
    _healthy_after_rollover(closed, tmp_path, monkeypatch, served_ids=closed["ids"][:2])
    harm(closed["archive"])
    report, summary, [archive] = _judge(closed)
    assert report["status"] == "fail"
    assert (summary["status"], summary["reason"]) == ("fail", "archived-stream-needs-attention")
    assert (archive["status"], archive["reason"]) == ("fail", reason)
    assert report["streams"][0]["status"] == "pass"
    text = runner.invoke(cli, ["authority", "doctor", "--served", "--check-sequence"]).output
    assert reason in text and archive["next_command"] in text
    existed = closed["archive"].exists()
    _run(archive["next_command"])
    assert (closed["paths"].state_dir / "set-aside" / closed["archive"].name).exists() == existed
    assert _judge(closed)[1]["reason"] == "no-archived-stream"


@pytest.mark.parametrize("column, value", [
    ("actor", "someone-else"), ("event_type", "item.noted"), ("occurred_at", "2020-01-01T00:00:00Z"),
    ("runtime_session_id", "another"), ("record_sha256", "0" * 64), ("payload", '{"text":"changed"}'),
])
def test_an_altered_field_of_an_archived_record_is_damage(
    tmp_path, monkeypatch, closed, column, value  # noqa: F811
):
    """Either digest may still match; both are needed."""
    _healthy_after_rollover(closed, tmp_path, monkeypatch, served_ids=closed["ids"][:2])
    assert _judge(closed)[1]["status"] == "pass"
    _damage_local(closed["archive"], closed["ids"][2], column, value)
    _, summary, [archive] = _judge(closed)
    assert summary["status"] == "fail"
    assert (archive["reason"], archive["damaged_sequences"]) == ("archived-record-damaged", [3])


def test_an_unread_ledger_leaves_an_archive_unknown(tmp_path, monkeypatch, closed):  # noqa: F811
    _healthy_after_rollover(closed, tmp_path, monkeypatch)

    def refused(*args, **kwargs):
        raise ConnectionRefusedError

    monkeypatch.setattr(doctor.served, "read_records", refused)
    report, summary, [archive] = _judge(closed)
    assert archive["status"] == summary["status"] == report["status"] == "unknown"
    _garbage(closed["archive"])
    assert _judge(closed)[1]["status"] == "fail"


def test_a_hidden_kept_copy_is_judged(tmp_path, monkeypatch, closed):  # noqa: F811
    """Rollover writes this when another rollover replaced the archive under it."""
    _healthy_after_rollover(closed, tmp_path, monkeypatch)
    kept = closed["archive"].with_name(f".{closed['archive'].name}.abcd1234.kept.db")
    closed["archive"].rename(kept)
    closed["archive"].with_name(closed["archive"].name.replace("quarantined.db", "rollover.json")).unlink()
    _, summary, [row] = _judge(closed)
    assert summary["status"] == "fail"
    assert (row["role"], row["reason"]) == ("kept-copy", "kept-copy-hidden")
    _run(row["next_command"])
    _, summary, [row] = _judge(closed)
    assert (row["status"], row["not_on_server_count"]) == ("pass", 3)
    assert row["path"] == str(kept.with_name(kept.name[1:]))
    _garbage(Path(row["path"]))
    assert _judge(closed)[1]["status"] == "fail"


def test_too_many_archives_stay_unknown(tmp_path, monkeypatch, closed):  # noqa: F811
    _healthy_after_rollover(closed, tmp_path, monkeypatch)
    monkeypatch.setattr(doctor, "MAX_ARCHIVES", 0)
    assert _judge(closed)[1] == {"status": "unknown", "reason": "archive-count-limit"}


def test_a_probe_does_not_need_the_command_authorities(mixed, monkeypatch):
    paths, records, stream = mixed
    _owner(monkeypatch, records, {stream: 3}, authorities=("work:read",))
    row = {"id": 7, "actor": "owner", "session_id": "s", "state": "active"}
    monkeypatch.setattr(doctor.served, "reservation_operation",
                        lambda *a, **k: {"repo_id": "repo", "reservation": row})
    report = doctor.diagnose(paths, None, repo_id="repo", check_permissions=False,
                             probe_reservation_id=7, session_id="s")
    assert report["checks"]["command_authorization"]["status"] == "fail"
    assert report["checks"]["write_probe"]["status"] == "pass"
    assert report["status"] == "fail"


def test_the_doctor_names_a_served_record_that_fails_its_digest(mixed, monkeypatch):
    paths, records, stream = mixed
    _owner(monkeypatch, [{**asdict(records[0]), "payload_sha256": "0" * 64}, *records[1:]], {stream: 3})
    check = doctor.diagnose(paths, None, repo_id="repo")["checks"]["server_sequence"]
    assert (check["status"], check["reason"]) == ("fail", "server-record-integrity-invalid")


# --- rollover --------------------------------------------------------------------

@pytest.mark.parametrize("code", [errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS])
def test_rollover_works_without_hard_links(runner, monkeypatch, closed, code):  # noqa: F811
    apply = closed["apply"]

    def no_links(*args, **kwargs):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "link", no_links)
    result = apply()
    assert result.exit_code == 0, result.output
    assert _event_ids(closed["archive"]) == closed["ids"]
    assert _event_ids(closed["paths"].outbox_path) == []
    assert stat.S_IMODE(closed["archive"].stat().st_mode) == 0o600
    assert authority_config.interrupted_rollover_copies(closed["paths"]) == []


def test_an_interrupted_archive_without_hard_links_has_a_way_out(runner, monkeypatch, closed):  # noqa: F811
    apply = closed["apply"]
    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EPERM, "no")))
    with monkeypatch.context() as patch:
        def full(source, target):
            target.write(source.read(100))
            raise OSError(errno.ENOSPC, "No space left on device")
        patch.setattr(authority_config.shutil, "copyfileobj", full)
        assert "The live outbox was not changed" in apply().output
    assert _event_ids(closed["paths"].outbox_path) == closed["ids"]
    stopped = apply()
    assert stopped.exit_code == 1 and "differs from the live outbox" in stopped.output
    [command] = [line for line in stopped.output.splitlines() if line.strip().startswith("mv ")]
    subprocess.run(shlex.split(command), check=True)
    assert apply().exit_code == 0
    assert _event_ids(closed["archive"]) == closed["ids"]


KILLED_ROLLOVER = textwrap.dedent("""
    import os, signal, sys
    from pathlib import Path
    from sprintctl import authority_config as config, outbox
    root, stream, target = sys.argv[1:]
    def die(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGKILL)
    if target == "partial":
        def partial(source, destination):
            destination.write_bytes(source.read_bytes()[:100]); die()
        config._copy_database = partial
    elif target == "committed":
        original = config._is_interrupted_archive
        def after_commit(archive, other):
            return die() if isinstance(other, Path) else original(archive, other)
        config._is_interrupted_archive = after_commit
    else:
        config._publish_archive = die
    config.archive_terminal_authority_outbox(
        config.authority_command_paths(repo_root=Path(root)), origin_stream_id=stream, reason="test")
""")


@pytest.mark.parametrize("target", ["partial", "complete", "committed"])
def test_a_killed_rollover_copy_is_named_and_cleared(runner, tmp_path, monkeypatch, closed, target):  # noqa: F811
    paths, stream = closed["paths"], closed["archive"].name.split(".")[1]
    apply_flags = ["--apply", ACK, _digest(_rollover(runner))]
    killed = subprocess.run([sys.executable, "-c", KILLED_ROLLOVER, str(tmp_path), stream, target], cwd=ROOT)
    assert killed.returncode == -signal.SIGKILL
    [copy] = authority_config.interrupted_rollover_copies(paths)
    assert copy.stream_id == stream
    if target == "partial":
        # What it held cannot be known, so it is kept, though this one is no loss.
        assert not copy.redundant and not copy.readable
        assert _rollover(runner, *apply_flags).exit_code == 0
        assert copy.path.exists()
        _run(doctor.rollover_leftovers(paths)["copies"][0]["next_command"])
        assert (paths.state_dir / "set-aside" / copy.path.name).exists()
        assert doctor.rollover_leftovers(paths)["status"] == "pass"
        assert _event_ids(closed["archive"]) == closed["ids"]
        return
    assert copy.redundant
    assert stat.S_IMODE(copy.path.stat().st_mode) == 0o600
    check = doctor.rollover_leftovers(paths)
    assert (check["status"], check["reason"]) == ("fail", "interrupted-rollover-copy")
    assert check["copies"][0]["next_command"] == f"rm -- {copy.path}"
    result = _rollover(runner, *apply_flags)
    if target == "committed":
        # Nothing is left to roll over, so the message carries the way out.
        assert result.exit_code == 1
        assert f"rm -- {copy.path}" in result.output
        subprocess.run(shlex.split(check["copies"][0]["next_command"]), check=True)
    else:
        assert result.exit_code == 0, result.output
    assert doctor.rollover_leftovers(paths)["status"] == "pass"
    assert _event_ids(closed["archive"]) == closed["ids"]
    assert _event_ids(paths.outbox_path) == []


@pytest.mark.parametrize("own_stream", [True, False])
def test_a_copy_that_may_be_the_only_one_is_kept(runner, closed, own_stream):  # noqa: F811
    paths = closed["paths"]
    stream = closed["archive"].name.split(".")[1] if own_stream else str(uuid4())
    only = paths.state_dir / f".authority-command-outbox.{stream}.quarantined.db.abcd1234"
    lost = paths.state_dir / "lost.db"
    conn = outbox.open_outbox(lost)
    record = outbox.append_observation(conn, event_type="work.completed", actor="a", payload={})
    conn.close()
    authority_config._copy_database(lost, only)
    lost.unlink()
    [copy] = authority_config.interrupted_rollover_copies(paths)
    assert not copy.redundant
    assert closed["apply"]().exit_code == 0
    assert only.exists()
    [copy] = authority_config.interrupted_rollover_copies(paths)
    subprocess.run(shlex.split(copy.next_command), check=True)
    assert not only.exists()
    [kept] = paths.state_dir.glob("*.kept.db")
    assert _event_ids(kept) == [record.event_id]
    assert authority_config.interrupted_rollover_copies(paths) == []


def _copy_of(closed, stream=None):  # noqa: F811
    stream = stream or closed["archive"].name.split(".")[1]
    return closed["paths"].state_dir / f".authority-command-outbox.{stream}.quarantined.db.abcd1234"


def _truncate(path):
    path.write_bytes(path.read_bytes()[: path.stat().st_size * 3 // 4])


@pytest.mark.parametrize("harm", [_truncate, _lose_a_row, lambda path: path.chmod(0)])
def test_a_copy_that_cannot_be_read_completely_is_never_removed(
    runner, tmp_path, closed, harm  # noqa: F811
):
    if os.geteuid() == 0:
        pytest.skip("root can read every file")
    copy = _copy_of(closed)
    authority_config._copy_database(closed["paths"].outbox_path, copy)
    harm(copy)
    [found] = authority_config.interrupted_rollover_copies(closed["paths"])
    assert not found.redundant and "keep it" in found.describe()
    assert "rm " not in found.next_command
    assert closed["apply"]().exit_code == 0
    assert copy.exists()


def test_a_partly_readable_only_copy_is_kept(tmp_path, closed):  # noqa: F811
    """Most rows can still be read, and every one of those is in the live outbox."""
    copy = _copy_of(closed)
    for _ in range(200):
        _append_note(tmp_path)
    authority_config._copy_database(closed["paths"].outbox_path, copy)
    size, page = copy.stat().st_size, 4096
    with copy.open("r+b") as handle:
        handle.seek(size - 6 * page)
        handle.write(b"\xff" * page)
    [found] = authority_config.interrupted_rollover_copies(closed["paths"])
    assert not found.redundant and not found.readable


def test_damage_outside_the_records_also_makes_a_copy_unreadable(closed):  # noqa: F811
    """Every row reads, but the file is damaged where pending native requests can be."""
    copy = _copy_of(closed)
    authority_config._copy_database(closed["paths"].outbox_path, copy)
    with sqlite3.connect(copy) as conn:
        [page] = conn.execute("SELECT rootpage FROM sqlite_master WHERE type='index' "
                              "AND tbl_name='outbox_record' LIMIT 1").fetchone()
        size = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.close()
    with copy.open("r+b") as handle:
        handle.seek((page - 1) * size)
        handle.write(b"\xff" * size)
    [found] = authority_config.interrupted_rollover_copies(closed["paths"])
    assert not found.redundant and not found.readable


def test_rollover_leaves_a_copy_of_another_stream_alone(tmp_path, closed):  # noqa: F811
    """Another stream's copy may belong to a rollover this one holds no lock against."""
    paths, stream = closed["paths"], str(uuid4())
    other = paths.state_dir / f"authority-command-outbox.{stream}.quarantined.db"
    outbox.open_outbox(other).close()
    copy = _copy_of(closed, stream)
    authority_config._copy_database(other, copy)
    [found] = authority_config.interrupted_rollover_copies(paths)
    assert found.redundant
    assert closed["apply"]().exit_code == 0
    assert copy.exists()


def test_looking_at_an_archive_creates_nothing_beside_it(closed):  # noqa: F811
    assert closed["apply"]().exit_code == 0
    with sqlite3.connect(closed["archive"]) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    conn.close()
    before = sorted(os.listdir(closed["paths"].state_dir))
    seen = []
    original = sqlite3.connect

    def watch(*args, **kwargs):
        conn = original(*args, **kwargs)
        conn.set_trace_callback(lambda _sql: seen.append(sorted(os.listdir(closed["paths"].state_dir))))
        return conn

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", watch)
        assert authority_config.read_outbox_file(closed["archive"]) is not None
    assert seen and all(names == before for names in seen)
    assert sorted(os.listdir(closed["paths"].state_dir)) == before


# --- directories -------------------------------------------------------------------

def _native(module):
    def create(repo):
        with module._producer(authority_config.authority_command_paths(repo_root=repo).outbox_path):
            pass
    return create


@pytest.mark.parametrize("umask", [0o002, 0o022])
@pytest.mark.parametrize("create", [
    lambda repo: authority_config.set_authority_command_mode("shadow", repo_root=repo),
    lambda repo: authority_config.mark_terminal_authority_decision(
        authority_config.authority_command_paths(repo_root=repo), event_id=str(uuid4()), outcome="accepted"),
    lambda repo: outbox.open_outbox(
        authority_config.authority_command_paths(repo_root=repo).outbox_path).close(),
    lambda repo: projection_reads.set_projection_reads_enabled(True, repo_root=repo),
    _native(evidence_intake), _native(proposal_intake), _native(reserve_intake),
], ids=["mode", "receipt", "outbox", "projection-reads", "evidence", "proposal", "reserve"])
def test_every_authority_directory_is_exactly_0700_under_a_setgid_parent(tmp_path, create, umask):
    repo = tmp_path / "repo"
    repo.mkdir()
    repo.chmod(0o2770)
    if not repo.stat().st_mode & stat.S_ISGID:
        pytest.skip("filesystem does not keep the setgid bit on directories")
    previous = os.umask(umask)
    try:
        create(repo)
    finally:
        os.umask(previous)
    made = [path for path in repo.rglob("*") if path.is_dir()]
    assert made and all(stat.S_IMODE(path.stat().st_mode) == 0o700 for path in made), [
        (str(path), oct(path.stat().st_mode)) for path in made]


# --- sequence allocation and enqueue ---------------------------------------------------

PRODUCER = textwrap.dedent("""
    import os, signal, sqlite3, sys, time
    from pathlib import Path
    from sprintctl import outbox
    path, name, count, die = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4] == "die"
    conn = outbox.open_outbox(Path(path))
    if die:
        # Runs inside the append transaction: the record holds its sequence, the
        # stream row has not been advanced, and nothing is committed.
        def stop():
            print("allocated", flush=True)
            time.sleep(60)
        conn.create_function("stop_here", 0, stop)
        conn.execute("CREATE TEMP TRIGGER t AFTER INSERT ON main.outbox_record BEGIN SELECT stop_here(); END")
    print("ready", flush=True)
    for index in range(count):
        outbox.append_observation(conn, event_type="work.completed", actor=name, payload={"n": index})
""")


def test_a_producer_killed_between_allocation_and_commit_leaves_no_gap(tmp_path):
    path = tmp_path / "outbox.db"
    with outbox.open_outbox(path) as seed:
        outbox.append_observation(seed, event_type="work.completed", actor="seed", payload={})
    seed.close()

    def start(name, count, mode):
        return subprocess.Popen([sys.executable, "-c", PRODUCER, str(path), name, str(count), mode],
                                cwd=ROOT, stdout=subprocess.PIPE, text=True)

    victim = start("victim", 1, "die")
    others = []
    try:
        assert victim.stdout.readline() == "ready\n"
        assert victim.stdout.readline() == "allocated\n"
        others = [start(name, 15, "live") for name in ("a", "b")]
        probe = sqlite3.connect(path, timeout=0)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            probe.execute("BEGIN IMMEDIATE")
        probe.close()
        victim.kill()
        assert victim.wait(timeout=30) == -signal.SIGKILL
        assert [other.wait(timeout=60) for other in others] == [0, 0]
    finally:
        for process in (victim, *others):
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
    snapshot = doctor.local_snapshot(path)
    assert (snapshot["status"], snapshot["record_count"], snapshot["next_origin_seq"]) == ("pass", 31, 32)
    conn = outbox.open_outbox(path)
    records = outbox.list_records(conn)
    conn.close()
    assert [r.origin_seq for r in records] == list(range(1, 32))
    assert {r.actor for r in records} == {"seed", "a", "b"}


@pytest.mark.parametrize("column, value", [
    ("payload", '{"another": "request"}'), ("event_type", "item.done"), ("event_type", "garbled"),
    ("record_class", "observation"), ("payload_sha256", "0" * 64),
])
def test_a_decided_request_with_a_damaged_copy_is_not_sent_under_a_new_id(
    runner, tmp_path, monkeypatch, column, value
):
    """The reply was lost, then the copy was damaged, so the retry cannot find it."""
    _configure_served_repo(tmp_path, monkeypatch)
    record, path = _transition(tmp_path, 42), _rollout_paths(tmp_path).outbox_path
    _damage_local(path, record.event_id, column, value)
    _serve(monkeypatch, records=[asdict(record)], decisions=[_decision_result(record)],
           high_water={record.origin_stream_id: 1})
    sent = []
    monkeypatch.setattr(doctor.served, "identity_current", lambda *a, **k: {"actor": record.actor})
    monkeypatch.setattr(doctor.served, "read_item", lambda *a, **k: {
        "item": {"id": 42, "status": "pending", "aggregate_uuid": str(uuid4())}})
    monkeypatch.setattr(doctor.served, "lifecycle_arbitrate", lambda *a, **k: sent.append(k))
    refused = runner.invoke(cli, ["item", "status", "--id", "42", "--status", "active"])
    assert refused.exit_code == 1 and sent == [], refused.output
    assert record.event_id in refused.output and "sprintctl authority reconcile" in refused.output
    assert len(_event_ids(path)) == 1


@pytest.mark.parametrize("make", ["settled request", "delivered observation"])
def test_damage_that_cannot_be_an_open_request_does_not_stop_new_ones(runner, tmp_path, monkeypatch, make):
    _configure_served_repo(tmp_path, monkeypatch)
    request = make == "settled request"
    record = _transition(tmp_path, 42) if request else _append_note(tmp_path)
    paths = _rollout_paths(tmp_path)
    _damage_local(paths.outbox_path, record.event_id)
    _serve(monkeypatch, records=[asdict(record)], decisions=[_decision_result(record)] if request else [],
           high_water={record.origin_stream_id: 1})
    if request:
        assert runner.invoke(cli, ["authority", "reconcile", "--apply"]).exit_code == 0
    sent = []
    monkeypatch.setattr(doctor.served, "identity_current", lambda *a, **k: {"actor": record.actor})
    monkeypatch.setattr(doctor.served, "read_item", lambda *a, **k: {
        "item": {"id": 7, "status": "pending", "aggregate_uuid": str(uuid4())}})
    monkeypatch.setattr(doctor.served, "lifecycle_arbitrate", lambda *a, **k: sent.append(k) or {})
    runner.invoke(cli, ["item", "status", "--id", "7", "--status", "active"])
    assert len(sent) == 1 and len(_event_ids(paths.outbox_path)) == 2


def test_the_doctor_reconciles_a_damaged_observation_before_closing_its_stream(
    runner, tmp_path, monkeypatch
):
    """Closing at once would leave the unsent observation before it behind."""
    _configure_served_repo(tmp_path, monkeypatch)
    records, paths = [_append_note(tmp_path), _append_note(tmp_path)], _rollout_paths(tmp_path)
    stream = records[0].origin_stream_id
    _damage_local(paths.outbox_path, records[1].event_id)

    def next_command(served, high_water):
        _owner(monkeypatch, served, {stream: high_water})
        return doctor.diagnose(paths, None, repo_id="repo")["checks"]["local_sequence"]["next_command"]

    assert next_command([], 0) == "sprintctl authority reconcile --json"
    # Delivered after all: once that is proven locally, only closing is left.
    _serve(monkeypatch, records=[asdict(r) for r in records], high_water={stream: 2})
    assert runner.invoke(cli, ["authority", "reconcile", "--apply"]).exit_code == 0
    assert next_command(records, 2).startswith("sprintctl authority rollover")


def test_concurrent_reconciliations_keep_each_others_delivery_proof(tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    record, paths = _append_note(tmp_path), _rollout_paths(tmp_path)
    ids = [str(uuid4()) for _ in range(40)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: authority_config.record_delivered_observations(
            paths, record.origin_stream_id, [i]), ids))
    assert authority_config.delivered_observations(paths, record.origin_stream_id) == frozenset(ids)
