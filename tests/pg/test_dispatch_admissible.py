"""sprintctl#2095 and #2075 on PostgreSQL: the shared cases, races and projects."""
from __future__ import annotations

from dataclasses import replace
import threading
import time

import pytest

from sprintctl import authority, dispatchcore, maintain, outbox, pg, releases
from sprintctl.application import WorkApplication
from sprintctl.dispatchcore import START_AUTHORITIES
from tests._dispatch_contract import HOLD, DispatchCases, World
from tests.pg import test_work_lease as lease
from tests.pg._shared import PG_MARKS, _append_authority_command
from tests.pg.test_project_deps import _connect, _ref, migrated, project  # noqa: F401

pytestmark = PG_MARKS


@pytest.fixture
def world(store, sprint_id):
    store = replace(store, connection_factory=_connect)
    return World(pg, store, sprint_id, WorkApplication.postgres(store))


@pytest.fixture
def other(store):
    conn = _connect()
    yield replace(store, conn=conn)
    conn.close()


class TestPostgresDispatch(DispatchCases):
    pass


ACTIVATE, CLAIM = START_AUTHORITIES


def _maintenance(world, item):
    lease.TestMaintenance._activate(*lease.TestMaintenance._attested(world.store))


def _unenforced(world, item):
    lease._legacy_bar(world.store, item, {"verification_profile": "human-authorized"})


def _awaiting(world, item):
    """A report waits for its verifier while the item is back in the pending pool."""
    store, run = world.store, lease._run(world.store, lease.A)
    held = lease._claim(store, lease.A, item, run, f"awaiting-{item}")["lease"]["lease_id"]
    lease._legacy_bar(store, item, {"verification_profile": "human-authorized"}, held)
    report = lease._complete(store, lease.A, held, run, f"report-{item}")["report"]
    assert report["disposition"] == "awaiting-verification"
    pg.set_work_item_status(store, item, "pending", "operator", reason="partial")


def _claim_code(world, item):
    run = lease._run(world.store, lease.B)
    return lease._refused(lambda: lease._claim(world.store, lease.B, item, run, f"probe-{item}")).code


def _activate(world, item, tmp_path):
    producer = outbox.open_outbox(tmp_path / "outbox.db")
    try:
        row = pg.get_work_item(world.store, item)
        record = _append_authority_command(
            producer, world.store, record_type="item.transition", aggregate_type="item",
            aggregate_uuid=row["aggregate_uuid"], basis_revision=authority.item_revision(row),
            payload={"to_status": "active"}, actor="planner",
        )
    finally:
        producer.close()
    return authority.arbitrate_command(world.store, record)


@pytest.mark.parametrize("refuse, kinds", [
    (_maintenance, ["maintenance-active"]),
    (_unenforced, ["verification-unsupported"]),
    (_awaiting, ["work-awaiting-verification", "verification-unsupported"]),
])
def test_stored_claim_refusal_is_a_reason_for_the_route_it_blocks(store, pg_test_scope, tmp_path, refuse, kinds):
    """The reason, the claim and the activation must tell the same story."""
    scoped = replace(store, repo_id=pg_test_scope("dispatch-refusal"), authority_repo_uuid=None,
                     connection_factory=_connect)
    sprint_id = pg.create_sprint(scoped, "S", "", "2026-01-01", "2026-12-31", "active")
    world = World(pg, scoped, sprint_id, WorkApplication.postgres(scoped))
    item, untouched = world.item("Refused"), world.item("Free")
    refuse(world, item)

    claimer = world.row(item, authorities=("work:claim",))
    assert claimer["graph_ready"] is True and claimer["dispatch_admissible"] is False
    assert [r["kind"] for r in claimer["reasons"]] == kinds
    assert all(r["blocks"] == [CLAIM] for r in claimer["reasons"])
    for authorities in (("work:lifecycle",), ("work:lifecycle", "work:claim")):
        row = world.row(item, authorities=authorities)
        assert row["dispatch_admissible"] == "unknown"
        assert [r["kind"] for r in row["reasons"]] == [*kinds, "dispatch-context-required"]
        assert "forbids starting." not in row["reasons"][-1]["summary"]
    [local] = [r for r in dispatchcore.assess(pg, scoped, pg.get_ready_items(scoped, sprint_id)) if r["id"] == item]
    assert local["dispatch_admissible"] == "unknown"
    assert (world.kinds(untouched) == ["dispatch-context-required"]) is (refuse is not _maintenance)

    action = world.invoke("work.read.next-work-explain", {"sprint_id": sprint_id},
                          authorities=("work:claim",))["next_action"]
    assert (action["kind"] == "no-action") if refuse is _maintenance else (action["item_id"] == untouched)
    context = world.invoke("work.read.context", {"sprint_id": sprint_id}, authorities=("work:claim",))
    assert context["next_action"] == action
    # What the gates themselves do.
    assert _claim_code(world, item) == kinds[0]
    decision = _activate(world, item, tmp_path)
    assert (decision.outcome, decision.reason_code) == ("accepted", None), decision.reason_detail


def test_browser_reviewed_release_can_be_claimed_and_is_not_refused(world):
    item = world.item()
    pg.release_reservation(world.store, pg.reserve(
        world.store, item, actor="operator", session_id="browser", role="execution",
        acceptance_contract={"verification_profile": "human-authorized",
                             "review_protocol": releases.BROWSER_REVIEW_PROTOCOL},
    )["id"])
    assert world.kinds(item, authorities=("work:claim",)) == ["dispatch-context-required"]
    run = lease._run(world.store, lease.A)
    assert lease._claim(world.store, lease.A, item, run, "browser-claim")["lease"]


def _set(summary):
    return {"action": "set", "kind": "do-not-dispatch", "summary": summary}


def _await_blocked(store, pid, thread):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and thread.is_alive():
        with store.conn.cursor() as cur:
            cur.execute("SELECT pg_blocking_pids(%s) AS pids", (pid,))
            if store.conn.info.backend_pid in cur.fetchone()["pids"]:
                return
        time.sleep(0.01)
    pytest.fail("the second writer did not wait for the first")


def _open_hold(world, item, summary):
    """Write a hold and leave its transaction open."""
    world.store.conn.rollback()
    payload = pg._prepare_dispatch_hold(world.store, world.sprint_id, item, _set(summary))
    pg._insert_event(world.store, world.sprint_id, "alice", HOLD, work_item_id=item, payload=payload)


def _in_thread(action):
    errors = []

    def run():
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - reported to the test
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def test_hold_set_while_another_is_cleared_stays(world, other):
    item = world.item()
    first = world.set(item, "First")
    _open_hold(world, item, "Second")
    clear = {"action": "clear", "hold_id": first["hold_id"], "summary": "passed"}
    thread, errors = _in_thread(
        lambda: pg.create_event(other, world.sprint_id, "bob", HOLD, work_item_id=item, payload=clear)
    )
    _await_blocked(world.store, other.conn.info.backend_pid, thread)
    world.store.conn.commit()
    thread.join(10)
    assert errors == []
    # The clear was written last, by someone who never saw the second hold.
    events = pg.list_item_events(world.store, [item], [HOLD])
    assert [event["actor"] for event in events] == ["planner", "alice", "bob"]
    assert [reason["summary"] for reason in world.row(item)["reasons"]] == ["Second"]


def test_many_concurrent_sets_and_clears_leave_exactly_the_uncleared(world, other):
    item = world.item()
    old = [world.set(item, f"old {n}")["hold_id"] for n in range(15)]
    world.store.conn.rollback()
    barrier = threading.Barrier(2)

    def write(store, payloads):
        barrier.wait(10)
        for payload in payloads:
            pg.create_event(store, world.sprint_id, "a", HOLD, work_item_id=item, payload=payload)

    clears = [{"action": "clear", "hold_id": hold_id, "summary": "x"} for hold_id in old]
    thread, errors = _in_thread(lambda: write(other, clears))
    write(world.store, [_set(f"new {n}") for n in range(15)])
    thread.join(30)
    assert errors == []
    assert [r["summary"] for r in world.row(item)["reasons"]] == [f"new {n}" for n in range(15)]


def _target(world):
    return pg.create_sprint(world.store, "Next", "", "2026-01-01", "2026-12-31", "planned")


def test_carryover_waits_for_an_open_hold_and_copies_it(world, other):
    item, target = world.item(), _target(world)
    _open_hold(world, item, "Just in time")
    thread, errors = _in_thread(lambda: maintain.carryover(other, world.sprint_id, target, _m=pg))
    _await_blocked(world.store, other.conn.info.backend_pid, thread)
    world.store.conn.commit()
    thread.join(10)
    assert errors == []
    [copy] = pg.list_work_items(world.store, sprint_id=target)
    assert [r["summary"] for r in world.row(copy["id"], sprint_id=target)["reasons"]] == ["Just in time"]


def test_hold_that_loses_to_a_carryover_is_refused(world, other, monkeypatch):
    """Without this the hold would end on the closed source and never reach the copy."""
    item, target = world.item(), _target(world)
    started, release = threading.Event(), threading.Event()
    decide = pg._decide_locked

    def pause(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return decide(*args, **kwargs)

    monkeypatch.setattr(pg, "_decide_locked", pause)
    carry, carry_errors = _in_thread(lambda: maintain.carryover(other, world.sprint_id, target, _m=pg))
    assert started.wait(10)
    world.store.conn.rollback()
    late, errors = _in_thread(lambda: pg.create_event(
        world.store, world.sprint_id, "bob", HOLD, work_item_id=item, payload=_set("Too late")
    ))
    late.join(0.5)
    assert late.is_alive()
    release.set()
    carry.join(10)
    late.join(10)
    assert carry_errors == []
    assert len(errors) == 1 and "is done" in str(errors[0])
    assert pg.list_item_events(world.store, [item], [HOLD]) == []


def test_repository_import_with_new_ids_keeps_holds(world, pg_test_scope):
    item = world.item()
    world.set(item, "Kept")
    world.clear(item, world.set(item, "Ended")["hold_id"])
    records = [{"table": table, "data": row} for table, row in _rows(world.store, item)]
    destination = replace(world.store, repo_id=pg_test_scope("import"))
    pg.import_ndjson(destination, records, remap_ids=True)
    copy = World(pg, destination, None, WorkApplication.postgres(destination))
    [row] = pg.list_work_items(destination)
    assert row["id"] != item
    assert [r["summary"] for r in copy.row(row["id"], sprint_id=row["sprint_id"])["reasons"]] == ["Kept"]


def _rows(store, item):
    row = pg.get_work_item(store, item)
    with store.conn.cursor() as cur:
        for table, where, value in (
            ("sprint", "id", row["sprint_id"]), ("track", "id", row["track_id"]), ("work_item", "id", item),
            ("event", "work_item_id", item), ("ref", "work_item_id", item),
        ):
            cur.execute(f"SELECT * FROM {table} WHERE repo_id = %s AND {where} = %s ORDER BY id",
                        (store.repo_id, value))
            for found in cur.fetchall():
                yield table, {k: v for k, v in pg._norm(found).items() if k not in ("repo_id", "aggregate_uuid")}
    store.conn.rollback()


# -- dependencies and projects ------------------------------------------------


def _reasons(rows, item):
    [row] = [row for row in rows if row["id"] == item[1]]
    assert row["dispatch_admissible"] is False and row["graph_ready"] is False
    return [r for r in row["reasons"] if r["kind"] != "missing-governing-artifact"]


def test_blocker_in_another_repository_is_a_reason_and_is_named_only_to_its_readers(project):  # noqa: F811
    dep_id = project.add()["project_dep_id"]
    repo = project.outctl
    for readable, summary in (
        (project.repos, f"Waits on {_ref(project.blocker)} Release the harness"),
        ([repo], "Waits on an item in a repository you cannot read"),
    ):
        expected = [{"kind": "external-dependency", "source": f"project-dep:{dep_id}", "summary": summary,
                     "blocks": list(START_AUTHORITIES)}]
        plain = project.read("work.read.next-work", repo, {}, *readable)
        assert _reasons(plain["waiting_on_other_repositories"], project.blocked) == expected
        explained = project.read("work.read.next-work-explain", repo, {}, *readable)
        assert _reasons(explained["dependency_waiting_items"], project.blocked) == expected
    assert project.agentops not in str(explained) and "Release the harness" not in str(explained)
    project.close(project.blocker)
    [row] = project.read("work.read.next-work", repo)["ready_items"]
    assert row["graph_ready"] is True


def test_project_explain_carries_each_repository_explanation(project):  # noqa: F811
    project.add()
    held = World(pg, project.stores[project.vuoro], project.sprints[project.vuoro],
                 WorkApplication.postgres(project.stores[project.vuoro]))
    item = held.item("Gated")
    held.set(item, "After the cutover")
    result = project.invoke("work.project.next-work-explain", {})
    assert [row["origin_repo"] for row in result["repositories"]] == project.repos
    assert result["summary"] == {
        "repositories": 3, "repositories_with_sprints": 3, "pending_total": 3, "ready": 2,
        "waiting_on_dependencies": 1, "ready_not_admissible": 2,
    }
    for entry in result["repositories"]:
        repo, explained = entry["origin_repo"], entry["next_work"]
        single = project.read("work.read.next-work-explain", repo)
        assert set(explained) == set(single) and explained["contract_version"] == "2"
        assert explained["summary"] == single["summary"]
        assert explained["recommended_commands"] == single["recommended_commands"]
        for key in ("ready_items", "dependency_waiting_items"):
            assert explained[key] == [{**row, "origin_repo": repo} for row in single[key]]
        assert explained["sprint"] == {**single["sprint"], "origin_repo": repo}
        assert explained["next_action"] == {**single["next_action"], "origin_repo": repo}
        assert project.read("work.read.context", repo)["next_action"] == single["next_action"]
    contexts = project.invoke("work.project.context", {})
    assert contexts["next_actions"] == [row["next_work"]["next_action"] for row in result["repositories"]]
    reader = project.context()
    reader.identity.authorities = frozenset({"work:read", "work:project-read"})
    actions = project.invoke("work.project.context", {}, reader)["next_actions"]
    assert actions == [
        row["next_work"]["next_action"]
        for row in project.invoke("work.project.next-work-explain", {}, reader)["repositories"]
    ]
    assert "missing-authority" in actions[-1]["reason"]
    [gated] = [row for row in result["ready_items"] if row["id"] == item]
    assert [r["summary"] for r in gated["reasons"]] == ["After the cutover"]
    plain = project.invoke("work.project.next-work", {})
    assert plain["ready_items"] == result["ready_items"]
    assert "summary" not in plain and all("next_work" not in row for row in plain["repositories"])


def test_project_explain_with_an_unavailable_member(project):  # noqa: F811
    pg.set_sprint_status(project.stores[project.outctl], project.sprints[project.outctl], "closed")
    result = project.invoke("work.project.next-work-explain", {})
    missing = result["repositories"][1]
    assert missing["status"] == "unavailable" and "next_work" not in missing
    assert result["summary"]["repositories"] == 3
    assert result["summary"]["repositories_with_sprints"] == 2
    assert result["dispatch_reason"] == "member-unavailable"


def test_undocumented_item_is_suggested_only_to_a_caller_whose_route_is_open(world):
    item = world.item(shaped=False)
    _unenforced(world, item)

    def action(*authorities):
        return world.invoke("work.read.next-work-explain", {"sprint_id": world.sprint_id},
                            authorities=authorities)["next_action"]

    assert action("work:lifecycle")["kind"] == "document-ready-item"
    assert action("work:claim")["kind"] == "no-action"
    assert "verification-unsupported" in action("work:claim")["reason"]

