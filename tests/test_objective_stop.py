"""vuoro#2672: stopping an objective, and reading what an assumption touches."""

import json
from copy import deepcopy

import pytest

import sprintctl.cli as cli_module
from sprintctl import db, impact
from sprintctl.cli import cli
from tests.test_served_decisions import _requires_312, _served_config


@pytest.fixture
def plan(conn, active_sprint):
    """objective -> design (accepted) -> build -> rollout; objective -> survey."""
    track = db.get_or_create_track(conn, active_sprint["id"], "plan")
    ids = {
        name: db.create_work_item(conn, active_sprint["id"], track, name)
        for name in ("objective", "design", "build", "rollout", "survey", "unrelated")
    }
    for name, assumption in (("design", "tariff@2026-11"), ("build", "tariff"), ("survey", "staffing")):
        db.add_ref(conn, ids[name], "doc", "docs/plans/heating.md", f"assumption:{assumption}")
    # Settled before the objective gained its edge, as finished work would be.
    db.set_work_item_status(conn, ids["design"], "active")
    db.record_decision(conn, ids["design"], "accept", actor="reviewer")
    for blocker, blocked in (
        ("objective", "design"), ("objective", "build"), ("design", "build"),
        ("build", "rollout"), ("objective", "survey"),
    ):
        db.add_dep(conn, ids[blocker], ids[blocked])
    return ids


def _run(runner, *args, code=0):
    result = runner.invoke(cli, [str(arg) for arg in args])
    assert result.exit_code == code, result.output
    return result.output


def _withdraw(runner, item_id):
    _run(runner, "item", "decide", "--id", item_id, "--kind", "withdraw",
         "--rationale", "objective abandoned", "--actor", "owner")


def _history(conn, ids):
    return {
        name: (db.get_work_item(conn, ident), db.list_deps_blocked_by(conn, ident),
               db.list_refs(conn, ident), db.list_decisions(conn, ident))
        for name, ident in ids.items() if name != "objective"
    }


@pytest.mark.parametrize("total", [5, 59])
def test_refusal_names_a_few_blockers_and_counts_the_rest(conn, active_sprint, total):
    track = db.get_or_create_track(conn, active_sprint["id"], "plan")
    waiting, *blockers = [
        db.create_work_item(conn, active_sprint["id"], track, f"item {n}") for n in range(total + 1)
    ]
    for blocker in blockers:
        db.add_dep(conn, blocker, waiting)
        db.record_decision(conn, blocker, "reject", actor="owner", rationale="abandoned")
    with pytest.raises(db.InvalidTransition) as refused:
        db.set_work_item_status(conn, waiting, "active")
    message = str(refused.value)
    more = total - 5
    assert f"unresolved: {blockers[:5]}" in message
    assert message.count(" was rejected (dep #") == 5
    assert message.count("sprintctl item dep remove") == 5
    assert message.count(f" and {more} more") == (2 if more else 0)
    assert (f"sprintctl item dep list --id {waiting}" in message) == bool(more)
    assert len(message) < 800


def test_abandoned_objective_stops_dependents_and_keeps_history(runner, conn, plan, active_sprint):
    before = _history(conn, plan)
    _withdraw(runner, plan["objective"])

    ready = {item["id"] for item in db.get_ready_items(conn, active_sprint["id"])}
    assert ready == {plan["unrelated"]}
    revision = json.loads(_run(runner, "item", "show", "--id", plan["survey"], "--json"))["item"]["status_revision"]
    refused = _run(runner, "item", "status", "--id", plan["survey"], "--status", "active",
                   "--expected-revision", revision, code=1)
    [edge] = db.list_deps_blocking(conn, plan["survey"])
    assert f"#{plan['objective']} was withdrawn (dep #{edge['id']})" in refused
    assert f"sprintctl item dep remove --id {plan['survey']} --dep-id {edge['id']}" in refused
    for command in (("item", "show"), ("item", "dep", "list")):
        assert "[done: withdrawn]" in _run(runner, *command, "--id", plan["survey"])

    after = _history(conn, plan)
    for name in before:
        assert after[name][0] == before[name][0], name
        assert after[name][2:] == before[name][2:], name
        assert [e["id"] for e in after[name][1]] == [e["id"] for e in before[name][1]]
    assert [d["kind"] for d in db.list_decisions(conn, plan["objective"])] == ["withdraw"]


def test_removing_the_edge_is_the_explicit_way_to_continue(runner, conn, plan, active_sprint):
    _withdraw(runner, plan["objective"])
    [edge] = db.list_deps_blocking(conn, plan["survey"])
    _run(runner, "item", "dep", "remove", "--id", plan["survey"], "--dep-id", edge["id"])
    ready = {item["id"] for item in db.get_ready_items(conn, active_sprint["id"])}
    assert ready == {plan["survey"], plan["unrelated"]}


def test_next_work_does_not_ask_to_resolve_an_abandoned_blocker(runner, conn, plan, active_sprint):
    _withdraw(runner, plan["objective"])
    db.create_event(conn, active_sprint["id"], "a", "decision", work_item_id=plan["unrelated"],
                    payload={"summary": "No doc: fits in the title"})
    args = ("next-work", "--sprint-id", active_sprint["id"], "--json", "--explain")
    payload = json.loads(_run(runner, *args))
    assert {row["id"]: row["stopped_by"] for row in payload["dependency_waiting_items"]} == {
        plan["build"]: [plan["objective"]],
        plan["rollout"]: [plan["build"]],
        plan["survey"]: [plan["objective"]],
    }
    assert payload["conflicts"] == []
    assert payload["next_action"]["kind"] == "start-ready-item"
    assert payload["next_action"]["item_id"] == plan["unrelated"]

    _withdraw(runner, plan["unrelated"])
    action = json.loads(_run(runner, *args))["next_action"]
    assert action["kind"] == "resolve-blocker"
    assert action["blocker_item_id"] == plan["objective"]
    [edge] = db.list_deps_blocking(conn, action["item_id"])[:1]
    command = f"sprintctl item dep remove --id {action['item_id']} --dep-id {edge['id']}"
    assert command in action["summary"]
    reasons = {
        row["id"]: row["reason"]
        for row in json.loads(_run(runner, *args))["dependency_waiting_items"]
    }
    assert command in reasons[action["item_id"]]
    assert f"sprintctl item impact --id {plan['build']}" in reasons[plan["rollout"]]


def test_assumption_change_lists_decisions_and_unknown_links(runner, conn, plan):
    changes = conn.total_changes
    args = ("item", "impact", "--id", plan["objective"], "--assumption", "tariff")
    report = json.loads(_run(runner, *args, "--json"))
    found = report["assumption"]
    [decision] = found["affected_decisions"]
    assert (decision["item_id"], decision["kind"], decision["actor"]) == (plan["design"], "accept", "reviewer")
    assert decision["links"] == [{"revision": "2026-11", "url": "docs/plans/heating.md"}]
    assert [row["item_id"] for row in found["affected_undecided_items"]] == [plan["build"]]
    assert {row["item_id"]: row["reason"] for row in found["unknown_links"]} == {
        plan["objective"]: "declares-no-assumptions",
        plan["rollout"]: "declares-no-assumptions",
        plan["survey"]: "declares-only-other-assumptions",
    }
    assert plan["unrelated"] not in {row["id"] for row in report["dependents"]}
    # Reading reopens and decides nothing.
    assert conn.total_changes == changes
    assert db.get_work_item(conn, plan["design"])["resolution"] == "accepted"

    text = _run(runner, *args)
    assert f"decision {decision['decision_id']} on #{plan['design']}: accept" in text
    assert "Unknown links: 3" in text


def test_impact_reports_stops_through_the_graph(runner, conn, plan):
    db.set_work_item_status(conn, plan["objective"], "active")
    _withdraw(runner, plan["objective"])
    report = json.loads(_run(runner, "item", "impact", "--id", plan["objective"], "--json"))
    assert report["abandoned"] is True and report["assumption"] is None
    assert {row["id"]: row["stopped_by"] for row in report["dependents"]} == {
        plan["design"]: [],  # already settled
        plan["build"]: [plan["objective"]],
        plan["rollout"]: [plan["build"]],
        plan["survey"]: [plan["objective"]],
    }


def _rows(report):
    return {row["id"]: row for row in [report["item"], *report["dependents"]]}


def test_impact_reports_the_items_own_stop(runner, conn, plan):
    _withdraw(runner, plan["objective"])
    args = ("item", "impact", "--id", plan["build"])
    rows = _rows(json.loads(_run(runner, *args, "--json")))
    assert rows[plan["build"]]["stopped_by"] == [plan["objective"]]
    assert rows[plan["rollout"]]["stopped_by"] == [plan["build"]]
    text = _run(runner, *args).splitlines()
    assert text[0].endswith(f"stopped by #{plan['objective']}")


def test_impact_checks_blockers_outside_the_dependents(runner, conn, plan):
    # rollout waits on build, which is not one of its dependents.
    _withdraw(runner, plan["objective"])
    args = ("item", "impact", "--id", plan["rollout"], "--json")
    [row] = _rows(json.loads(_run(runner, *args))).values()
    assert row["stopped_by"] == [plan["build"]] and row["unchecked_blocker_ids"] == []


def test_a_blocker_past_the_limit_is_unknown_not_waiting(runner, conn, plan, active_sprint):
    track = db.get_or_create_track(conn, active_sprint["id"], "plan")
    gate = db.create_work_item(conn, active_sprint["id"], track, "gate")
    db.add_dep(conn, gate, plan["rollout"])
    args = ("item", "impact", "--id", plan["build"], "--limit", 1)
    rows = _rows(json.loads(_run(runner, *args, "--json")))
    # The limit went to rollout; the objective and the gate were not read.
    assert rows[plan["build"]]["stopped_by"] is None
    assert rows[plan["build"]]["unchecked_blocker_ids"] == [plan["objective"]]
    assert rows[plan["rollout"]]["stopped_by"] is None
    assert rows[plan["rollout"]]["unchecked_blocker_ids"] == [plan["build"], gate]
    assert "stop state unknown, blockers not checked" in _run(runner, *args)
    # A known stop is reported even when another blocker was not checked.
    _withdraw(runner, plan["objective"])
    rows = _rows(json.loads(_run(runner, *args, "--json")))
    assert rows[plan["rollout"]]["stopped_by"] == [plan["build"]]
    assert rows[plan["rollout"]]["unchecked_blocker_ids"] == [gate]


def test_unknown_from_an_old_owner_reaches_indirect_dependents():
    def edge(blocker, blocked, **state):
        return {"id": blocked, "item_id": blocker, "blocked_item_id": blocked, **state}

    items = {
        1: ("done", [], [edge(1, 2)]),
        2: ("pending", [edge(1, 2, blocker_status="done")], [edge(2, 3), edge(2, 4)]),
        3: ("pending", [edge(2, 3, blocker_status="pending")], []),
        4: ("done", [edge(2, 4, blocker_status="pending")], []),
    }
    report = impact.build_impact(lambda ident: {
        "item": {"id": ident, "title": "t", "status": items[ident][0]}, "refs": [],
        "deps": {"blocked_by": items[ident][1], "blocks": items[ident][2]},
    }, lambda _: [], 1)
    rows = _rows(report)
    assert {ident: row["stopped_by"] for ident, row in rows.items()} == {1: [], 2: None, 3: None, 4: []}
    assert rows[3]["unchecked_blocker_ids"] == [2]


def test_malformed_declaration_is_named(runner, conn, plan):
    db.add_ref(conn, plan["rollout"], "doc", "docs/plans/heating.md", "Assumption: tariff")
    args = ("item", "impact", "--id", plan["objective"], "--assumption", "tariff")
    unknown = json.loads(_run(runner, *args, "--json"))["assumption"]["unknown_links"]
    assert {"item_id": plan["rollout"], "reason": "malformed-declaration",
            "labels": ["Assumption: tariff"]} in unknown
    assert "malformed-declaration: 'Assumption: tariff'" in _run(runner, *args)


def test_items_past_the_limit_are_unknown_not_unaffected(runner, plan):
    report = json.loads(_run(runner, "item", "impact", "--id", plan["objective"],
                             "--assumption", "tariff", "--limit", 1, "--json"))
    assert [row["id"] for row in report["dependents"]] == [plan["design"]]
    assert report["truncated"] is True
    unread = {row["item_id"] for row in report["assumption"]["unknown_links"] if row["reason"] == "not-read"}
    assert unread == {plan["build"], plan["survey"]} == set(report["unread_item_ids"])


def test_an_unknown_assumption_name_reports_the_whole_scope_as_unknown(runner, plan):
    found = json.loads(_run(runner, "item", "impact", "--id", plan["objective"],
                            "--assumption", "tarif", "--json"))["assumption"]
    assert found["affected_decisions"] == [] and found["affected_undecided_items"] == []
    assert len(found["unknown_links"]) == 5


@pytest.mark.parametrize("name", ["", "assumption:tariff", "tariff@2026", "two words"])
def test_malformed_assumption_name_is_refused(runner, plan, name):
    _run(runner, "item", "impact", "--id", plan["objective"], "--assumption", name, code=2)


def test_missing_item_is_refused(runner, conn):
    assert "not found" in _run(runner, "item", "impact", "--id", 999, code=1)


def test_dependency_cycle_terminates(runner, conn, plan):
    db.add_dep(conn, plan["rollout"], plan["objective"])
    report = json.loads(_run(runner, "item", "impact", "--id", plan["objective"], "--json"))
    assert len(report["dependents"]) == 4


@_requires_312
@pytest.mark.parametrize("reports_resolution", [True, False])
def test_served_impact_uses_owner_reads(runner, tmp_path, monkeypatch, reports_resolution):
    """An owner that predates the rule is reported as unknown, not as stopped."""
    _served_config(tmp_path, monkeypatch)
    edge = {"id": 1, "item_id": 7, "blocked_item_id": 8}
    blocker = {**edge, "blocker_status": "done", "blocker_title": "o"}
    if reports_resolution:
        blocker["blocker_resolution"] = "withdrawn"
    items = {
        7: {"item": {"id": 7, "title": "o", "status": "done", "resolution": "withdrawn"},
            "refs": [], "deps": {"blocked_by": [], "blocks": [edge]}},
        8: {"item": {"id": 8, "title": "d", "status": "pending", "resolution": None},
            "refs": [{"url": "docs/a.md", "label": "assumption:a"}],
            "deps": {"blocked_by": [blocker], "blocks": []}},
    }
    calls = []

    def read(kind, value):
        def fake(profile, **kwargs):
            calls.append((kind, kwargs["repo_id"], kwargs["item_id"]))
            return deepcopy(value(kwargs["item_id"]))
        return fake

    monkeypatch.setattr(cli_module._served, "read_item", read("item", items.__getitem__))
    monkeypatch.setattr(cli_module._served, "read_item_decisions", read(
        "decisions", lambda _: {"decisions": [{"id": 3, "kind": "revise", "actor": "a", "created_at": "t"}]}))
    report = json.loads(_run(runner, "item", "impact", "--id", 7, "--assumption", "a", "--json"))
    assert report["dependents"][0]["stopped_by"] == ([7] if reports_resolution else None)
    if not reports_resolution:
        assert report["dependents"][0]["unchecked_blocker_ids"] == [7]
    assert [row["decision_id"] for row in report["assumption"]["affected_decisions"]] == [3]
    assert calls == [("item", "served-guard-test", 7), ("item", "served-guard-test", 8),
                     ("decisions", "served-guard-test", 8)]


def test_only_exact_labels_declare_an_assumption():
    refs = [{"url": "u", "label": label} for label in (
        "assumption:a", " assumption:b@git:abc ", "about assumption:c", "assumption:", "Assumption:d", "", None,
    )]
    assert [(row["name"], row["revision"]) for row in impact.declared_assumptions(refs)] == [
        ("a", None), ("b", "git:abc"),
    ]
