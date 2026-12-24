"""sprintctl#2095: what each backend must prove, and must not claim, about a ready item.

The examples stand in for tracker items that next-work listed as ready while
they could not be started.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sprintctl import maintain, maintaincore
from sprintctl.application import ApplicationRejection
from sprintctl.dispatchcore import START_AUTHORITIES
from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS

HOLD = "dispatch-hold"


class World:
    """One repository read and written through its served application."""

    def __init__(self, api, store, sprint_id, application):
        self.api, self.store, self.sprint_id, self.application = api, store, sprint_id, application

    def item(self, title="Work", *, shaped=True, sprint_id=None):
        sprint_id = sprint_id or self.sprint_id
        track = self.api.get_or_create_track(self.store, sprint_id, "eng")
        ident = self.api.create_work_item(self.store, sprint_id, track, title)
        if shaped:
            self.api.add_ref(self.store, ident, "doc", "docs/plans/work.md", "work")
        return ident

    def invoke(self, operation, arguments=None, *, actor="planner", authorities=tuple(START_AUTHORITIES.values())):
        import jsonschema

        identity = SimpleNamespace(actor=actor, environment="test", authorities=frozenset(authorities))
        contract = next(c for c in WORK_OPERATION_CONTRACTS if c.name == operation)
        result = self.application.invoke(operation, arguments or {}, SimpleNamespace(
            identity=identity, request_id="r", basis_revision=None, idempotency_key=None,
            idempotency_requirement=contract.idempotency,
        ))
        jsonschema.validate(json.loads(json.dumps(result, default=str)), contract.result_schema)
        return result

    def write(self, item, payload, *, actor="planner", sprint_id=None):
        return self.invoke("work.event.add", {
            "sprint_id": sprint_id or self.sprint_id, "event_type": HOLD,
            "work_item_id": item, "payload": payload,
        }, actor=actor)["event_id"]

    def set(self, item, summary="Wait for the cutover", *, kind="do-not-dispatch", actor="planner"):
        event_id = self.write(item, {"action": "set", "kind": kind, "summary": summary}, actor=actor)
        return next(r for r in self.row(item)["reasons"] if r["source"] == f"event:{event_id}")

    def clear(self, item, hold_id, *, actor="planner"):
        return self.write(item, {"action": "clear", "hold_id": hold_id, "summary": "Gate passed"}, actor=actor)

    def row(self, item, *, sprint_id=None, **identity):
        """The item in next-work, which must agree with the explanation."""
        arguments = {"sprint_id": sprint_id or self.sprint_id}
        plain = self.invoke("work.read.next-work", arguments, **identity)["ready_items"]
        explained = self.invoke("work.read.next-work-explain", arguments, **identity)
        rows = [row for row in explained["ready_items"] + explained["dependency_waiting_items"] if row["id"] == item]
        assert len(rows) == 1
        fields = ("graph_ready", "dispatch_admissible", "reasons")
        for row in plain:
            if row["id"] == item:
                assert [row[f] for f in fields] == [rows[0][f] for f in fields]
        assert rows[0]["dispatch_admissible"] in (False, "unknown")
        return rows[0]

    def kinds(self, item, **options):
        return [reason["kind"] for reason in self.row(item, **options)["reasons"]]


class DispatchCases:
    def test_ready_item_with_nothing_against_it_is_unknown(self, world):
        row = world.row(world.item())
        assert row["graph_ready"] is True
        assert row["dispatch_admissible"] == "unknown"
        assert [r["kind"] for r in row["reasons"]] == ["dispatch-context-required"]

    @pytest.mark.parametrize("kind, summary", [
        # sprintctl#2075: work that had to stay after a cutover.
        ("do-not-dispatch", "Do not dispatch before the cutover"),
        # vuoro#2076: waits for a release that no dependency can name.
        ("external-dependency", "Waits for the reviewed adapter publication"),
    ])
    def test_false_ready_hold_names_its_event(self, world, kind, summary):
        item = world.item()
        event_id = world.write(item, {"action": "set", "kind": kind, "summary": summary}, actor="coordinator")
        row = world.row(item)
        assert row["graph_ready"] is True and row["dispatch_admissible"] is False
        [reason] = row["reasons"]
        assert len(reason.pop("hold_id")) == 32
        assert reason == {
            "kind": kind, "source": f"event:{event_id}", "summary": summary, "set_by": "coordinator",
            "blocks": [],
        }

    def test_false_ready_identity_that_cannot_start_work(self, world):
        """sprintctl#2095 names missing authority; it is known only for the caller."""
        item = world.item()
        [reason] = world.row(item, authorities=("work:read", "work:write"))["reasons"]
        assert (reason["kind"], reason["source"]) == ("missing-authority", "caller")
        for authority in START_AUTHORITIES.values():
            assert world.kinds(item, authorities=(authority,)) == ["dispatch-context-required"]
        required = {c.name: c.required_authority for c in WORK_OPERATION_CONTRACTS}
        assert {name: required[name] for name in START_AUTHORITIES} == START_AUTHORITIES

    def test_false_ready_item_without_governing_document(self, world):
        item = world.item(shaped=False)
        assert world.kinds(item) == ["missing-governing-artifact"]
        assert world.row(item)["dispatch_admissible"] is False
        world.api.add_ref(world.store, item, "pr", "https://example.test/pull/1", "")
        world.api.create_event(world.store, world.sprint_id, "a", "decision", work_item_id=item,
                               payload={"summary": "There is no doc: ask later"})
        world.api.create_event(world.store, world.sprint_id, "a", "update", work_item_id=item,
                               payload={"summary": "No doc: only a decision counts"})
        assert world.kinds(item) == ["missing-governing-artifact"]
        world.api.create_event(world.store, world.sprint_id, "a", "decision", work_item_id=item,
                               payload={"summary": "No doc: scope fits in the title"})
        assert world.kinds(item) == ["dispatch-context-required"]

    def test_free_text_and_uncheckable_refs_prove_nothing(self, world):
        item = world.item("Do not dispatch this item")
        world.api.add_ref(world.store, item, "doc", "docs/does-not-exist.md", "")
        world.api.create_event(world.store, world.sprint_id, "a", "blocker", work_item_id=item,
                               payload={"summary": "Do not dispatch: waits on vuoro#2076"})
        assert world.kinds(item) == ["dispatch-context-required"]

    def test_waiting_item_names_its_blocker_and_its_hold(self, world):
        blocker, waiting = world.item("Blocker"), world.item("Waiting")
        world.api.add_dep(world.store, blocker, waiting)
        world.set(waiting)
        row = world.row(waiting)
        assert row["graph_ready"] is False and row["dispatch_admissible"] is False
        assert [(r["kind"], r["source"]) for r in row["reasons"]][0] == ("unresolved-dependency", f"item:{blocker}")
        assert [r["kind"] for r in row["reasons"]][1:] == ["do-not-dispatch"]
        # Both ways to start refuse the open blocker; nothing refuses the hold.
        assert [r["blocks"] for r in row["reasons"]] == [list(START_AUTHORITIES), []]

    @pytest.mark.parametrize("kind, resolution", [("withdraw", "withdrawn"), ("reject", "rejected")])
    def test_blocker_that_was_closed_without_delivery_says_so(self, world, kind, resolution):
        closed, still_open, waiting = world.item("Closed"), world.item("Open"), world.item("Waiting")
        world.api.add_dep(world.store, closed, waiting)
        world.api.add_dep(world.store, still_open, waiting)
        world.api.record_decision(world.store, closed, kind, actor="owner", rationale="No longer needed")
        assert {r["source"]: r["summary"] for r in world.row(waiting)["reasons"]} == {
            f"item:{closed}": f"Waits on #{closed} Closed, which was {resolution}",
            f"item:{still_open}": f"Waits on #{still_open} Open",
        }

    def test_clear_ends_only_the_hold_it_names_and_both_actors_stay_visible(self, world):
        item = world.item()
        first = world.set(item, "First", actor="alice")
        second = world.set(item, "Second", actor="bob")
        cleared = world.clear(item, first["hold_id"], actor="carol")
        assert [r["summary"] for r in world.row(item)["reasons"]] == ["Second"]
        world.clear(item, second["hold_id"], actor="carol")
        assert world.kinds(item) == ["dispatch-context-required"]
        shown = world.invoke("work.read.item", {"item_id": item})["events"]
        history = {event["id"]: event for event in shown if event["event_type"] == HOLD}
        assert history[int(first["source"].split(":")[1])]["actor"] == "alice"
        assert history[cleared]["actor"] == "carol"
        payload = history[cleared]["payload"]
        payload = json.loads(payload) if isinstance(payload, str) else payload
        assert payload["hold_id"] == first["hold_id"]

    @pytest.mark.parametrize("payload", [
        None, {}, {"summary": "no action"}, {"action": "pause", "summary": "x"}, {"action": ["set"]},
        {"action": "set", "summary": "no kind"},
        {"action": "set", "kind": "maybe", "summary": "x"},
        {"action": "set", "kind": "do-not-dispatch", "summary": " "},
        {"action": "set", "kind": "do-not-dispatch", "summary": 3},
        {"action": "set", "kind": "do-not-dispatch", "summary": "x", "hold_id": "0" * 32},
        {"action": "set", "kind": "do-not-dispatch", "summary": "x", "set_by": "someone else"},
        {"action": "clear", "summary": "no hold named"},
        {"action": "clear", "hold_id": "0" * 32, "summary": "unknown hold"},
    ])
    def test_malformed_hold_is_refused_and_writes_nothing(self, world, payload):
        item = world.item()
        with pytest.raises(ApplicationRejection) as refused:
            world.write(item, payload)
        assert refused.value.code == "event-rejected"
        assert world.api.list_item_events(world.store, [item], [HOLD]) == []

    def test_hold_belongs_to_an_open_item_in_its_own_sprint(self, world):
        item, other = world.item(), world.item("Other")
        hold = world.set(item)
        elsewhere = world.api.create_sprint(world.store, "Next", "", "2026-01-01", "2026-12-31", "planned")
        new = {"action": "set", "kind": "do-not-dispatch", "summary": "x"}
        clear = {"action": "clear", "hold_id": hold["hold_id"], "summary": "x"}
        for target, payload, sprint in ((None, new, None), (item, new, elsewhere), (other, clear, None)):
            with pytest.raises(ApplicationRejection):
                world.write(target, payload, sprint_id=sprint)
        with pytest.raises(ApplicationRejection, match="needs action"):
            world.invoke("work.item.note", {"item_id": item, "note_type": HOLD, "summary": "x"})
        world.api.set_work_item_status(world.store, item, "active")
        world.api.set_work_item_status(world.store, item, "done")
        for payload in (new, clear):
            with pytest.raises(ApplicationRejection, match="is done"):
                world.write(item, payload)

    def test_hold_written_by_an_older_runtime_still_holds_and_can_be_cleared(self, world):
        item = world.item()
        event_id = world.api._insert_event(
            world.store, world.sprint_id, "old", HOLD, work_item_id=item, payload={"summary": 7}
        )
        [reason] = world.row(item)["reasons"]
        assert reason["kind"] == "do-not-dispatch" and reason["hold_id"] == f"event:{event_id}"
        world.clear(item, reason["hold_id"])
        assert world.kinds(item) == ["dispatch-context-required"]

    def advice(self, world, **options):
        """The next action, which every served surface must give in the same words."""
        arguments = {"sprint_id": world.sprint_id}
        action = world.invoke("work.read.next-work-explain", arguments, **options)["next_action"]
        assert world.invoke("work.read.context", arguments, **options)["next_action"] == action
        assert world.invoke("work.read.handoff", {**arguments, "events_limit": 5}, **options)["next_action"] == action
        return action

    def test_next_action_prefers_a_clean_item_then_an_undocumented_one(self, world):
        held, bare, clean = world.item("Held"), world.item("Bare", shaped=False), world.item("Clean")
        world.set(held)
        assert (self.advice(world)["kind"], self.advice(world)["item_id"]) == ("start-ready-item", clean)
        world.set(clean)
        action = self.advice(world)
        assert (action["kind"], action["item_id"]) == ("document-ready-item", bare)
        assert f"#{bare}" in action["summary"] and "doc ref" in action["summary"] and "No doc:" in action["summary"]
        world.set(bare)
        action = self.advice(world)
        assert action["kind"] == "no-action"
        assert action["reason"] == (
            f"No ready item should be started now: #{held} (do-not-dispatch), "
            f"#{bare} (do-not-dispatch, missing-governing-artifact), #{clean} (do-not-dispatch)."
        )

    def test_next_action_for_one_undocumented_item(self, world):
        item = world.item(shaped=False)
        action = self.advice(world)
        assert (action["kind"], action["item_id"]) == ("document-ready-item", item)
        commands = world.invoke("work.read.next-work-explain", {"sprint_id": world.sprint_id})["recommended_commands"]
        assert commands[0].startswith("sprintctl item show --id ") and commands[0].endswith(str(item))
        assert "item ref add" in commands[1] and "'No doc: <reason>'" in commands[2]
        # Following either command clears the way.
        world.api.add_ref(world.store, item, "doc", "docs/plans/work.md", "")
        assert self.advice(world)["kind"] == "start-ready-item"

    @pytest.mark.parametrize("shaped, held", [(False, False), (True, False), (True, True)])
    def test_next_action_beside_a_stopped_item_does_not_call_all_work_waiting(self, world, shaped, held):
        closed, stopped, ready = world.item("Closed"), world.item("Stopped"), world.item("Ready", shaped=shaped)
        world.api.add_dep(world.store, closed, stopped)
        world.api.record_decision(world.store, closed, "withdraw", actor="owner", rationale="No longer needed")
        if held:
            world.set(ready)
        action = self.advice(world)
        assert "All pending work" not in action["reason"]
        if held:
            assert (action["kind"], action["item_id"]) == ("resolve-blocker", stopped)
            assert f"#{ready} (do-not-dispatch)" in action["reason"]
        else:
            assert action["kind"] == ("start-ready-item" if shaped else "document-ready-item")
            assert action["item_id"] == ready

    def test_next_action_is_the_same_when_an_item_is_blocked(self, world):
        world.item("Ready")
        blocked = world.item("Blocked")
        world.api.set_work_item_status(world.store, blocked, "active", "planner")
        world.api.set_work_item_status(world.store, blocked, "blocked", "planner")
        assert (self.advice(world)["kind"], self.advice(world)["item_id"]) == ("triage-blocked-item", blocked)

    def test_next_action_without_authority_starts_nothing(self, world):
        documented, bare = world.item(), world.item(shaped=False)
        action = self.advice(world, authorities=("work:read",))
        assert action["kind"] == "no-action"
        assert f"#{documented} (missing-authority)" in action["reason"] and f"#{bare} (" in action["reason"]

    def test_carryover_copies_active_holds_and_the_document_stays_known(self, world):
        item = world.item()
        hold, ended = world.set(item, "Still waits", actor="alice"), world.set(item, "Over")
        world.clear(item, ended["hold_id"])
        sprint, holder = world.sprint_id, item
        for name in ("Next", "After"):
            target = world.api.create_sprint(world.store, name, "", "2026-01-01", "2026-12-31", "planned")
            [copy] = maintain.carryover(world.store, sprint, target, _m=world.api)
            sprint, holder = target, copy["id"]
            [reason] = world.row(holder, sprint_id=target)["reasons"]
            assert (reason["summary"], reason["set_by"]) == ("Still waits", "alice")
            assert reason["hold_id"] == hold["hold_id"]
        world.write(holder, {"action": "clear", "hold_id": hold["hold_id"], "summary": "x"}, sprint_id=sprint)
        assert world.kinds(holder, sprint_id=sprint) == ["dispatch-context-required"]

    def test_carryover_that_cannot_copy_a_hold_leaves_the_source(self, world, monkeypatch):
        item = world.item()
        world.set(item)
        target = world.api.create_sprint(world.store, "Next", "", "2026-01-01", "2026-12-31", "planned")
        with monkeypatch.context() as patch:
            patch.setattr(maintaincore.dispatchcore, "carried_hold_payload", lambda hold: 1 / 0)
            with pytest.raises(ZeroDivisionError):
                maintain.carryover(world.store, world.sprint_id, target, _m=world.api)
        assert world.api.list_work_items(world.store, sprint_id=target) == []
        assert world.kinds(item) == ["do-not-dispatch"]
