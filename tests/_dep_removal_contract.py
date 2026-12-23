"""One oracle for removing a dependency on both real backends."""
from dataclasses import dataclass
import json

import pytest

from sprintctl import depcore


@dataclass
class RemovalDriver:
    backend: object
    store: object
    sprint: int
    independent: object

    def items(self, count):
        track = self.backend.get_or_create_track(self.store, self.sprint, "deps")
        return [self.backend.create_work_item(self.store, self.sprint, track, f"i{n}") for n in range(count)]

    def events(self, store=None):
        return [
            {**event, "payload": json.loads(event["payload"])}
            for event in self.backend.list_events(store or self.store, self.sprint)
            if event["event_type"] == "dep-removed"
        ]


class DependencyRemovalCases:
    @pytest.mark.parametrize("side", ["blocker", "dependent"])
    @pytest.mark.parametrize("abandon", [False, True])
    def test_removal_records_who_released_what(self, removal_driver, side, abandon):
        d = removal_driver
        blocker, dependent = d.items(2)
        dep = d.backend.add_dep(d.store, blocker, dependent)
        if abandon:
            d.backend.record_decision(d.store, blocker, "withdraw", actor="owner", rationale="stop")
        d.backend.remove_dep(d.store, dep, blocker if side == "blocker" else dependent, actor="alex")
        with d.independent() as other:
            [event] = d.events(other)
            assert d.backend.list_deps_blocking(other, dependent) == []
        assert (event["actor"], event["work_item_id"], event["source_type"]) == ("alex", dependent, "actor")
        assert event["payload"].pop("summary")
        assert event["payload"] == {
            "dep_id": dep, "item_id": blocker, "blocked_item_id": dependent,
            "blocker_status": "done" if abandon else "pending",
            "blocker_resolution": "withdrawn" if abandon else None,
        }

    def test_refused_removal_records_nothing(self, removal_driver):
        d = removal_driver
        blocker, dependent, stranger = d.items(3)
        dep = d.backend.add_dep(d.store, blocker, dependent)
        with pytest.raises(ValueError, match="not found"):
            d.backend.remove_dep(d.store, dep, stranger, actor="alex")
        with pytest.raises(ValueError, match="actor"):
            d.backend.remove_dep(d.store, dep, dependent, actor=" ")
        d.backend.remove_dep(d.store, dep, dependent, actor="alex")
        with pytest.raises(ValueError, match="not found"):
            d.backend.remove_dep(d.store, dep, dependent, actor="alex")
        assert len(d.events()) == 1

    @pytest.mark.parametrize("caller_writes", [False, True])
    def test_event_failure_keeps_the_edge_and_caller_writes(self, removal_driver, monkeypatch, caller_writes):
        d = removal_driver
        blocker, dependent = d.items(2)
        dep = d.backend.add_dep(d.store, blocker, dependent)
        conn = getattr(d.store, "conn", d.store)
        ph = "%s" if hasattr(d.store, "conn") else "?"
        conn.commit()
        if caller_writes:
            conn.execute(f"UPDATE work_item SET description='mine' WHERE id={ph}", (dependent,))
        original = d.backend._insert_event

        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("event write failed")

        with monkeypatch.context() as injected:
            injected.setattr(d.backend, "_insert_event", fail)
            with pytest.raises(RuntimeError, match="event write failed"):
                d.backend.remove_dep(d.store, dep, dependent, actor="alex")
        expected = "mine" if caller_writes else ""
        assert d.backend.get_work_item(d.store, dependent)["description"] == expected
        conn.commit()
        with d.independent() as other:
            assert [row["id"] for row in d.backend.list_deps_blocking(other, dependent)] == [dep]
            assert d.events(other) == []

    def test_waiting_report_follows_blockers_in_other_sprints(self, removal_driver):
        d = removal_driver
        objective, last = d.items(2)
        elsewhere = d.backend.create_sprint(d.store, "elsewhere", status="active")
        track = d.backend.get_or_create_track(d.store, elsewhere, "deps")
        middle = d.backend.create_work_item(d.store, elsewhere, track, "middle")
        d.backend.add_dep(d.store, objective, middle)
        d.backend.add_dep(d.store, middle, last)
        d.backend.record_decision(d.store, objective, "withdraw", actor="owner", rationale="stop")
        [row] = depcore.waiting_items(
            d.backend.list_work_items(d.store, sprint_id=d.sprint, status="pending"),
            lambda ident: d.backend.list_deps_blocking(d.store, ident),
        )
        assert (row["id"], row["stopped_by"]) == (last, [middle])
        assert f"item impact --id {middle}" in row["stop_reason"]
