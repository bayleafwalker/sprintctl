"""Follow the commands sprintctl prints until a stuck authority stream moves again."""

from __future__ import annotations

import json
import shlex

import sprintctl.cli as cli_module
from sprintctl.application_common import SUPPORTED_BATCH_TYPES
from sprintctl.cli import cli

from tests.test_authority_recovery import _local_records
from tests.test_authority_retired_records import _append_historical, _append_note, _transition
from tests.test_served_authority_sync import _rollout_paths

STEP_LIMIT = 15


def _settle(path, record, outcome):
    cli_module._authority_config.mark_terminal_authority_decision(
        _rollout_paths(path), event_id=record.event_id, outcome=outcome,
        **({"quarantine_reason": "test"} if outcome.startswith("quarantined") else {}),
    )


def _records(path, *kinds):
    """Append one record per kind and settle the ones that carry an outcome."""
    result = []
    for number, kind in enumerate(kinds, start=1):
        kind, _, outcome = kind.partition("=")
        if kind == "note":
            result.append(_append_note(path))
        elif kind == "move":
            result.append(_transition(path, number))
        elif kind == "foreign-note":
            result.append(_append_note(path, actor="somebody-else"))
        elif kind == "note?":
            result.append(_append_historical(path, "note.invented", observation=True))
        else:
            result.append(_append_historical(path, kind))
        if outcome:
            _settle(path, result[-1], outcome)
    return result


QUARANTINED = "quarantined-divergent-stream"
# name -> (records, served high-water, indexes of records the ledger holds)
STUCK_STATES = {
    "retired-first": (["claim.renew", "move", "note"], 0, []),
    "retired-between-notes": (["note", "claim.renew", "note"], 0, []),
    "retired-after-request": (["move", "claim.renew", "move"], 0, []),
    "two-retired": (["note", "claim.renew", "note", "claim.release", "move"], 0, []),
    "unknown-first": (["claim.invented", "move"], 0, []),
    "unknown-after-note": (["note", "claim.invented", "note"], 0, []),
    "unknown-observation": (["note", "note?", "note"], 0, []),
    "unknown-observation-and-request": (["note", "note?", "move"], 0, []),
    "unsupported-request": (["command.requested", "move"], 0, []),
    "quarantined": ([f"claim.renew={QUARANTINED}"], 0, []),
    "quarantined-then-minted": ([f"claim.renew={QUARANTINED}", "move"], 0, []),
    "accepted-without-receipt": (["move", "claim.renew", "note"], 1, [0]),
    "accepted-without-receipt-unknown": (["move", "claim.invented", "note"], 1, [0]),
    "ledger-lost-request": (["move", "note"], 1, []),
    "ledger-lost-observation": (["note", "move", "note"], 1, []),
    "ledger-lost-before-unknown": (["move", "claim.invented", "note"], 2, []),
    "foreign-actor-first": (["foreign-note", "note"], 0, []),
    "foreign-actor-alone": (["foreign-note"], 0, []),
    "foreign-actor-between": (["note", "foreign-note", "move"], 0, []),
    "foreign-actor-then-retired": (["foreign-note", "claim.renew", "note"], 0, []),
    "ledger-reset": (["move=accepted", "note"], 0, []),
}


class FakeServer:
    """Admit records as the authority does: in order, observations as one unit."""

    def __init__(self):
        self.ledger, self.decisions, self.high_water = [], [], {}

    def preload(self, records, high_water, held):
        for index in held:
            self._admit(records[index])
        if high_water:
            self.high_water[records[0].origin_stream_id] = high_water

    def _admit(self, record):
        value = record if isinstance(record, dict) else cli_module._served_record_argument(record)
        if value in self.ledger:
            return
        stream, sequence = value["origin_stream_id"], value["origin_seq"]
        expected = self.high_water.get(stream, 0) + 1
        if sequence != expected:
            raise RuntimeError(
                f"origin stream {stream!r} expected sequence {expected}, received {sequence}"
            )
        self.ledger.append(value)
        self.high_water[stream] = sequence
        if value["record_class"] == "authority-command":
            self.decisions.append({"request_event_id": value["event_id"], "outcome": "accepted",
                                   "decision_ingest_offset": len(self.ledger)})

    def batch_apply(self, *_args, records, **_kwargs):
        if any(r["event_type"] not in SUPPORTED_BATCH_TYPES for r in records):
            raise RuntimeError("record-type-not-allowed")
        if any(r["record_class"] == "observation" and r["actor"] != "worker" for r in records):
            raise RuntimeError(
                "actor-mismatch: record actor must match the authenticated identity"
            )
        saved = (list(self.ledger), dict(self.high_water))
        results = []
        try:
            for record in records:
                self._admit(record)
                if record["record_class"] == "authority-command":
                    saved = (list(self.ledger), dict(self.high_water))
                    results.append({"kind": "decision", "event_id": record["event_id"],
                                    "outcome": "accepted"})
                else:
                    results.append({"kind": "record", "event_id": record["event_id"]})
        except RuntimeError:
            self.ledger, self.high_water = saved
            raise
        return {"results": results}

    def lifecycle_arbitrate(self, *_args, record, **_kwargs):
        self._admit(record)
        return {"outcome": "accepted", "effect": {}}

    def read_records(self, *_args, after_offset=0, limit=None, **_kwargs):
        rows = [{"ingest_offset": n, "record": r} for n, r in enumerate(self.ledger, start=1)]
        return {"records": rows[after_offset:][:limit], "stream_high_water": dict(self.high_water)}

    def read_decisions(self, *_args, after_offset=0, limit=None, **_kwargs):
        rows = [d for d in self.decisions if d["decision_ingest_offset"] > after_offset]
        return {"decisions": rows[:limit]}

    def read_item(self, *_args, item_id, **_kwargs):
        return {"item": {"id": item_id, "status": "pending",
                         "aggregate_uuid": "9c5b94b1-35ad-49bb-b118-8e8fc24abf80"}}

    def install(self, monkeypatch):
        for name in ("batch_apply", "lifecycle_arbitrate", "read_records", "read_decisions",
                     "read_item"):
            monkeypatch.setattr(cli_module._served, name, getattr(self, name))
        monkeypatch.setattr(cli_module._served, "identity_current",
                            lambda *a, **k: {"actor": "worker", "repo_id": k.get("repo_id")})
        monkeypatch.setattr(cli_module._served, "batch_record_types", lambda *a, **k: ())


def _printed_commands(output):
    return [shlex.split(line) for line in output.splitlines() if line.startswith("    sprintctl ")]


def walk(runner, start):
    """Run ``start``, then only what the output says, until no stream is blocked."""
    steps = []
    queue = [start]
    while len(steps) < STEP_LIMIT:
        if not queue:
            queue = [["sprintctl", "authority", "reconcile"]]
        command = queue.pop(0)
        steps.append(shlex.join(command))
        result = runner.invoke(cli, command[1:])
        assert result.exception is None or isinstance(result.exception, SystemExit), (
            steps, result.exception)
        if "To apply exactly this:" in result.output:
            queue.insert(0, _printed_commands(result.output)[-1])
        elif command[1:3] == ["authority", "reconcile"] and "--apply" not in command:
            if "--json" in command:
                blockers = json.loads(result.stdout)["stream_blockers"]
                queue = [shlex.split(c) for b in blockers for c in b["next_commands"]]
            else:
                queue = _printed_commands(result.output)
            if not queue:
                return steps
        elif command == start:
            queue = _printed_commands(result.output)
    raise AssertionError("the printed guidance does not end:\n" + "\n".join(steps))


def assert_stream_works(runner, tmp_path):
    note = _append_note(tmp_path)
    result = runner.invoke(cli, ["authority", "sync", "--json"])
    assert result.exit_code == 0, result.output
    audit = json.loads(runner.invoke(cli, ["authority", "reconcile", "--json"]).stdout)
    assert audit["stream_blockers"] == []
    assert note.event_id in [r.event_id for r in _local_records(tmp_path)]
    return note
