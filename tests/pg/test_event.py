"""PostgreSQL integration tests: Event, Takeup.

Split from tests/test_pg_integration.py (P4.2); see tests/pg/_shared.py for the shared
pg_test_scope/store fixtures (registered for this directory by tests/pg/conftest.py),
skip machinery, and helpers.
"""
from __future__ import annotations

import jsonschema
import pytest

from tests.pg._shared import (
    contracts,
    pg,
    PG_MARKS,
    json,
)

pytestmark = PG_MARKS


class TestEvent:
    def test_generic_api_cannot_forge_close_boundary(self, store, sprint_id):
        with pytest.raises(ValueError, match="reserved; use the atomic sprint close"):
            pg.create_event(
                store,
                sprint_id,
                "forger",
                contracts.SPRINT_CLOSE_BOUNDARY_EVENT_TYPE,
                payload={"previous_status": "active", "status": "closed"},
            )

    @pytest.mark.parametrize(
        "event_type",
        [
            "capability-receipt-drafted",
            "capability-receipt-drafted-imported",
            "capability-receipt.accept",
            "capability-receipt.accepted",
        ],
    )
    def test_retired_capability_receipt_event_types_are_refused(
        self, store, sprint_id, event_type
    ):
        with pytest.raises(ValueError, match="capability receipts were retired"):
            pg.create_event(store, sprint_id, "drafting-agent", event_type, payload={})
        assert not [
            event for event in pg.list_events(store, sprint_id)
            if event["event_type"] == event_type
        ]

    def test_create_and_list(self, store, sprint_id):
        pg.create_event(store, sprint_id, "ag", "note", source_type="actor",
                        payload={"summary": "hi"})
        events = pg.list_events(store, sprint_id)
        assert any(e["event_type"] == "note" for e in events)

    def test_payload_is_string(self, store, sprint_id):
        pg.create_event(store, sprint_id, "ag", "note", source_type="actor",
                        payload={"summary": "str-check"})
        events = pg.list_events(store, sprint_id)
        note = next(e for e in reversed(events) if e["event_type"] == "note")
        assert isinstance(note["payload"], str)
        assert json.loads(note["payload"])["summary"] is not None

    def test_list_events_limited(self, store, sprint_id):
        for _ in range(4):
            pg.create_event(store, sprint_id, "ag", "note", source_type="actor",
                            payload={"summary": "x"})
        limited = pg.list_events_limited(store, sprint_id, limit=2)
        assert len(limited) == 2

    def test_list_knowledge_candidates(self, store, sprint_id, work_item_id):
        pg.create_event(store, sprint_id, "ag", "decision", source_type="actor",
                        work_item_id=work_item_id, payload={"summary": "chose X"})
        candidates = pg.list_knowledge_candidates(store, sprint_id)
        assert any(c["event_type"] == "decision" for c in candidates)
        assert all(isinstance(c["payload"], dict) for c in candidates)


# ---------------------------------------------------------------------------
# Claim
# ---------------------------------------------------------------------------

class TestTakeup:
    def test_list_takeup_history_structure(self, store, sprint_id):
        pg.create_event(store, sprint_id, "ag", "sprint-taken-up", source_type="actor",
                        payload={"summary": "up", "detail": None, "actor_kind": "agent",
                                 "hostname": "h", "pid": 1, "instance_id": "i1",
                                 "runtime_session_id": None})
        history = pg.list_takeup_history(store, sprint_id)
        assert "active_takeups" in history
        assert isinstance(history["active_takeups"], list)

    def test_list_active_takeups(self, store, sprint_id):
        result = pg.list_active_takeups(store, sprint_id)
        assert isinstance(result, list)

    def test_retired_sweep_preserves_committed_pg_history_and_explicit_release(
        self, store, sprint_id, runner, monkeypatch,
    ):
        # A normal served CLI cannot use direct PG. Inject the explicitly
        # disposable internal store only for the manual callback parity test.
        import sprintctl.cli as cli_module
        from tests.pg._shared import _PG_URL, assert_disposable_connection, dict_row, psycopg

        selected = pg.create_event(
            store, sprint_id, "m5-native", "sprint-taken-up",
            payload={"instance_id": "reviewed", "runtime_session_id": "codex:ended"},
        )
        retained = pg.create_event(
            store, sprint_id, "m5-native", "sprint-taken-up",
            payload={"instance_id": "other", "runtime_session_id": "codex:live"},
        )
        with psycopg.connect(_PG_URL, row_factory=dict_row) as observer:
            observer.read_only = True
            observer.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            assert_disposable_connection(observer)
            reader = pg.PgStore(observer, store.repo_id)

            def committed():
                events = sorted(pg.list_events(reader, sprint_id), key=lambda row: row["id"])
                history = pg.list_takeup_history(reader, sprint_id)
                observer.rollback()
                return events, history

            before = committed()
            with monkeypatch.context() as guard:
                def forbidden(*args, **kwargs):
                    pytest.fail("retired sweep opened a store or subprocess")
                guard.setattr(cli_module, "_get_store", forbidden)
                guard.setattr(cli_module.subprocess, "run", forbidden)
                refused = runner.invoke(cli_module.cli, [
                    "takeup", "sweep", "--sprint-id", str(sprint_id),
                    "--actionctl-bin", "retired-actionctl", "--stale-after", "1", "--json",
                ])
            assert refused.exit_code == 1, refused.output
            assert json.loads(refused.output)["error"]["code"] == "takeup-sweep-retired"
            assert committed() == before

            with monkeypatch.context() as recovery:
                recovery.setattr(cli_module, "_get_store", lambda _obj: (store, pg))
                released = runner.invoke(cli_module.cli, [
                    "takeup", "release", "--sprint-id", str(sprint_id), "--actor", "m5-native",
                    "--instance-id", "reviewed", "--reason", "confirmed-ended", "--json",
                ])
            assert released.exit_code == 0, released.output
            assert json.loads(released.output)["matched_takeup_event_id"] == selected
            after, history = committed()
            assert after[:-1] == before[0]
            assert [row["taken_up_event_id"] for row in history["active_takeups"]
                    if row["actor"] == "m5-native"] == [retained]
            assert next(row for row in history["released_takeups"]
                        if row["matched_takeup_event_id"] == selected)["reason"] == "confirmed-ended"


class TestServedEventsCreatedAt:
    def test_read_events_every_event_has_iso_created_at_satisfying_contract(
        self, store, sprint_id
    ):
        """M4 parity: PG ``timestamptz`` ``created_at`` reaches the served
        ``work.read.events`` result as a UTC ISO-8601 ``...Z`` string and the
        result passes the published result schema."""
        import re
        from datetime import datetime

        from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS
        from tests.test_work_application import _application, _context

        pg.create_event(store, sprint_id, "agent", "decision", payload={"summary": "first"})
        pg.create_event(store, sprint_id, "agent", "pattern-noted", payload={"summary": "second"})

        # invoke() re-scopes the store to the application's repo_id, so it must be the fixture's.
        app = _application(store=store, backend=pg, repo_id=store.repo_id)
        result = app.invoke("work.read.events", {"sprint_id": sprint_id}, _context())

        assert len(result["events"]) >= 2
        iso_utc = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
        for event in result["events"]:
            assert isinstance(event["created_at"], str)
            assert iso_utc.match(event["created_at"]), event["created_at"]
            datetime.fromisoformat(event["created_at"].replace("Z", "+00:00"))
        contract = next(
            c for c in WORK_OPERATION_CONTRACTS if c.name == "work.read.events"
        )
        jsonschema.Draft202012Validator(contract.result_schema).validate(result)
