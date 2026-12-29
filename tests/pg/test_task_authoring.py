"""PostgreSQL integration tests: tasks written by bots
(``work.item.create-v2`` / ``update-v1`` / ``comment-v1`` and the declared
``agent`` on the lease operations).

Everything goes through ``WorkApplication.invoke``. Each test gets its own
repository, so "no sprint" really means none.
"""
from __future__ import annotations

import json
import threading
import uuid
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import jsonschema
import pytest

from sprintctl import pg
from sprintctl.application import ApplicationRejection, WorkApplication
from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS

from tests.pg._shared import (
    PG_MARKS,
    _PG_URL,
    assert_disposable_connection,
    dict_row,
    psycopg,
)

pytestmark = PG_MARKS

_CONTRACTS = {contract.name: contract for contract in WORK_OPERATION_CONTRACTS}


def _context(principal_id: str = "bot:kotona/grok", *, key: str | None = None):
    identity = SimpleNamespace(
        actor=principal_id,
        environment="vuoro-dev",
        authorities=frozenset({
            "work:task.create", "work:task.update", "work:claim", "work:read", "work:evidence",
        }),
        principal_id=principal_id,
        workspace_id="ws-1",
        client_id=None,
        grant_id=None,
    )
    return SimpleNamespace(
        identity=identity, request_id="request-1", basis_revision=None,
        catalog_revision="catalog-1", idempotency_requirement="required",
        idempotency_key=key,
    )


GROK = _context("bot:kotona/grok")
OTHER = _context("bot:kotona/other")


@contextmanager
def _connected(template, repo_id: str):
    conn = psycopg.connect(_PG_URL, row_factory=dict_row)
    assert_disposable_connection(conn)
    try:
        yield replace(
            template, conn=conn, repo_id=repo_id,
            authority_repo_uuid=str(uuid.uuid5(uuid.NAMESPACE_URL, f"sprintctl-repo:{repo_id}")),
        )
    finally:
        conn.close()


@pytest.fixture
def repo(pg_test_scope, store):
    """An empty repository (``store`` has initialised the schema)."""
    with _connected(store, pg_test_scope("tasks")) as fresh:
        yield fresh


def _invoke(store, operation: str, arguments: dict, context=GROK) -> dict:
    """Invoke, holding input and result to the published contract."""
    contract = _CONTRACTS[operation]
    jsonschema.validate(arguments, contract.input_schema)
    result = WorkApplication.postgres(store).invoke(operation, arguments, context)
    jsonschema.validate(result, contract.result_schema)
    return result


def _key() -> str:
    return f"task-{uuid.uuid4().hex}"


def _create(store, context=GROK, **arguments) -> dict:
    return _invoke(store, "work.item.create-v2", {
        "track_name": "bots", "title": "A task", "idempotency_key": _key(), **arguments,
    }, context)


def _task(store, context=GROK, **arguments) -> int:
    return _create(store, context, **arguments)["item"]["id"]


def _update(store, item_id: int, context=GROK, **arguments) -> dict:
    return _invoke(store, "work.item.update-v1", {
        "item_id": item_id, "idempotency_key": _key(), **arguments,
    }, context)


def _refused(call) -> ApplicationRejection:
    with pytest.raises(ApplicationRejection) as excinfo:
        call()
    return excinfo.value


def _sprint(store, name: str, status: str = "active", kind: str = "active_sprint") -> int:
    return pg.create_sprint(store, name, "goal", None, None, status, kind)


def _events(store, item_id: int, event_type: str | None = None) -> list[dict]:
    read = _invoke(store, "work.read.item", {"item_id": item_id})
    events = [
        {**event, "payload": json.loads(event["payload"])
         if isinstance(event["payload"], str) else event["payload"]}
        for event in read["events"]
    ]
    return [e for e in events if event_type is None or e["event_type"] == event_type]


def _item(store, item_id: int) -> dict:
    return _invoke(store, "work.read.item", {"item_id": item_id})["item"]


def _run(store, context) -> str:
    return WorkApplication.postgres(store).invoke("work.run.register-v1", {
        "harness_id": "h", "harness_build": "1", "model_id": "m", "recipe_id": "r",
        "observed_profile": {"instruction_digest": "sha256:" + "a" * 64, "skill_digests": []},
        "idempotency_key": _key(),
    }, context)["run"]["run_id"]


def _claim(store, item_id: int, context=GROK, **arguments) -> tuple[dict, str]:
    run_id = _run(store, context)
    lease = _invoke(store, "work.lease.acquire-v2", {
        "item_id": item_id, "run_id": run_id, "idempotency_key": _key(), **arguments,
    }, context)["lease"]
    return lease, run_id


# -- tasks without a sprint -------------------------------------------------


def test_first_task_opens_open_tasks_and_later_ones_use_it(repo):
    first = _create(repo)
    assert first["sprint"] == {"id": first["sprint"]["id"], "name": "Open tasks", "opened": True}
    second = _create(repo)
    assert second["sprint"] == {**first["sprint"], "opened": False}
    sprints = pg.list_sprints(repo)
    assert [(s["name"], s["status"], s["kind"]) for s in sprints] == [
        ("Open tasks", "active", "active_sprint")
    ]


def test_one_active_sprint_is_used(repo):
    sprint_id = _sprint(repo, "Sprint 7")
    created = _create(repo)
    assert created["sprint"] == {"id": sprint_id, "name": "Sprint 7", "opened": False}
    assert created["item"]["sprint_id"] == sprint_id


def test_several_active_sprints_use_the_single_open_tasks_one(repo):
    _sprint(repo, "Sprint 7")
    open_tasks = _sprint(repo, "Open tasks")
    assert _create(repo)["sprint"]["id"] == open_tasks


@pytest.mark.parametrize("names", [("A", "B"), ("Open tasks", "Open tasks", "A")])
def test_an_ambiguous_choice_is_refused_and_lists_the_sprints(repo, names):
    ids = [_sprint(repo, name) for name in names]
    refused = _refused(lambda: _create(repo))
    assert refused.code == "sprint-id-required"
    assert refused.details == {"sprints": [{"id": i, "name": n} for i, n in zip(ids, names)]}
    for ident, name in zip(ids, names):
        assert f"#{ident} {name!r}" in refused.message
    assert _create(repo, sprint_id=ids[-1])["sprint"]["id"] == ids[-1]


def test_backlog_archive_planned_and_closed_sprints_are_never_chosen(repo):
    unchosen = {
        _sprint(repo, "Open tasks", "active", "backlog"),
        _sprint(repo, "Open tasks", "active", "archive"),
        _sprint(repo, "Open tasks", "closed"),
        _sprint(repo, "Open tasks", "planned"),
    }
    created = _create(repo)
    assert created["sprint"]["opened"] is True
    assert created["sprint"]["id"] not in unchosen


def test_unknown_explicit_sprint_is_refused(repo):
    assert _refused(lambda: _create(repo, sprint_id=999999999)).code == "sprint-not-found"


def test_twenty_concurrent_first_tasks_open_one_sprint(repo):
    results: list = []
    barrier = threading.Barrier(20)

    def create():
        with _connected(repo, repo.repo_id) as own:
            barrier.wait()
            try:
                results.append(_create(own))
            except Exception as exc:  # surfaced by the assertion below
                results.append(exc)

    threads = [threading.Thread(target=create) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert len(results) == 20 and all(isinstance(r, dict) for r in results), results
    assert len(pg.list_sprints(repo)) == 1
    assert len({r["item"]["id"] for r in results}) == 20
    assert [r["sprint"]["opened"] for r in results].count(True) == 1


def test_the_same_key_returns_the_same_task_after_sprints_changed(repo):
    arguments = {"track_name": "bots", "title": "once", "idempotency_key": _key()}
    first = _invoke(repo, "work.item.create-v2", {**arguments, "agent": "Kajo"})
    _sprint(repo, "A")
    _sprint(repo, "B")
    # A retry that forgot the name is still the same request.
    assert _invoke(repo, "work.item.create-v2", arguments) == first
    assert len(_events(repo, first["item"]["id"], "item-created")) == 1
    conflict = _refused(lambda: _invoke(repo, "work.item.create-v2", {**arguments, "title": "x"}))
    assert conflict.code == "idempotency-conflict"


def test_a_failed_creation_leaves_no_sprint(repo):
    refused = _refused(lambda: _create(repo, description="bad\x00text"))
    assert refused.code == "invalid-arguments"
    assert pg.list_sprints(repo) == []


def test_a_creation_that_fails_after_the_sprint_and_item_rolls_both_back(repo, monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError("event write failed")

    monkeypatch.setattr(pg, "record_task_event", fail)
    with pytest.raises(RuntimeError):
        _create(repo)
    assert pg.list_sprints(repo) == []
    assert pg.list_work_items(repo) == []


def test_create_v1_still_requires_a_sprint():
    assert "sprint_id" in _CONTRACTS["work.item.create-v1"].input_schema["required"]
    assert "agent" not in _CONTRACTS["work.item.create-v1"].input_schema["properties"]


# -- update -----------------------------------------------------------------


@pytest.mark.parametrize("field,value", [
    ("title", "New title"), ("description", "New text"), ("priority", 2), ("assignee", "sam"),
])
def test_update_one_field(repo, field, value):
    item_id = _task(repo)
    result = _update(repo, item_id, **{field: value}, agent="Kajo")
    assert result["changed"] == [field]
    assert result["item"][field] == value
    assert (result["actor"], result["agent"]) == ("bot:kotona/grok", "Kajo")
    (event,) = _events(repo, item_id, "item-updated")
    assert event["actor"] == "bot:kotona/grok"
    assert event["payload"]["agent"] == "Kajo"
    assert list(event["payload"]["changes"]) == [field]


def test_update_clears_priority_and_assignee_and_records_them(repo):
    item_id = _task(repo, priority=3, assignee="sam")
    result = _update(repo, item_id, priority=None, assignee=None)
    assert (result["item"]["priority"], result["item"]["assignee"]) == (None, None)
    assert result["changed"] == ["assignee", "priority"]
    (event,) = _events(repo, item_id, "item-updated")
    assert event["payload"] == {
        "agent": None,
        "changes": {"priority": {"from": 3, "to": None}, "assignee": {"from": "sam", "to": None}},
    }


def test_update_several_fields_at_once_and_an_unchanged_one(repo):
    item_id = _task(repo, priority=3)
    result = _update(
        repo, item_id, title="T2", description="D", priority=3, assignee="sam", status="active",
    )
    assert result["changed"] == ["assignee", "description", "status", "title"]
    item = _item(repo, item_id)
    assert (item["title"], item["description"], item["assignee"], item["status"]) == (
        "T2", "D", "sam", "active",
    )
    assert "@description:v1@" in item["edit_revision"]
    assert len(_events(repo, item_id, "item-edited")) == 1


def test_a_refused_field_leaves_the_whole_update_undone(repo):
    item_id = _task(repo)
    pg.add_dep(repo, _task(repo), item_id)
    refused = _refused(lambda: _update(repo, item_id, title="T2", description="D", status="done"))
    assert refused.code == "invalid-transition" and "blockers" in refused.message
    item = _item(repo, item_id)
    assert (item["title"], item["description"], item["status"]) == ("A task", "", "pending")
    assert _events(repo, item_id, "item-edited") == []


def test_an_empty_update_and_an_unknown_item_are_refused(repo):
    item_id = _task(repo)
    refused = _refused(lambda: _update(repo, item_id, agent="Kajo"))
    assert refused.code == "invalid-arguments" and "at least one of" in refused.message
    assert _refused(lambda: _update(repo, 999999999, title="x")).code == "item-not-found"


def test_update_replay_and_conflicting_replay(repo):
    item_id = _task(repo)
    arguments = {"item_id": item_id, "title": "T2", "idempotency_key": _key()}
    first = _invoke(repo, "work.item.update-v1", {**arguments, "agent": "Kajo"})
    _update(repo, item_id, title="T3")
    assert _invoke(repo, "work.item.update-v1", arguments) == first
    assert _item(repo, item_id)["title"] == "T3"
    for other in ({"title": "T4"}, {"priority": None}):
        refused = _refused(
            lambda: _invoke(repo, "work.item.update-v1", {**arguments, **other}))
        assert refused.code == "idempotency-conflict"


@pytest.mark.parametrize("status,resolution", [("done", "accepted"), ("cancelled", "withdrawn")])
def test_close_and_a_closed_task_stays_closed(repo, status, resolution):
    item_id = _task(repo)
    closed = _update(repo, item_id, status=status, agent="Kajo")
    assert (closed["item"]["status"], closed["item"]["resolution"]) == ("done", resolution)
    decisions = pg.list_decisions(repo, item_id)
    assert [d["actor"] for d in decisions] == ["bot:kotona/grok"]
    assert _update(repo, item_id, status=status)["changed"] == []
    for reopened in ("pending", "active"):
        refused = _refused(lambda: _update(repo, item_id, status=reopened))
        assert refused.code == "item-terminal"
        assert "create a new task" in refused.message
    # Without review, its text can still be corrected, with from and to recorded.
    assert _update(repo, item_id, title="Fixed", description="Why")["changed"] == [
        "description", "title",
    ]
    changes = _events(repo, item_id, "item-updated")[-1]["payload"]["changes"]
    assert changes["title"] == {"from": "A task", "to": "Fixed"}
    (edited,) = _events(repo, item_id, "item-edited")
    assert changes["description"] == {"event_id": edited["id"]}
    assert edited["actor"] == "bot:kotona/grok"
    assert (edited["payload"]["previous_description"], edited["payload"]["description"]) == ("", "Why")


@pytest.mark.parametrize("start,status,steps", [
    ("pending", "done", ["active", "done"]),
    ("pending", "blocked", ["active", "blocked"]),
    ("pending", "cancelled", ["cancelled"]),
    ("active", "done", ["done"]),
    ("active", "cancelled", ["cancelled"]),
    ("blocked", "done", ["active", "done"]),
    ("blocked", "cancelled", ["cancelled"]),
])
def test_one_call_takes_the_owners_steps_and_records_them(repo, start, status, steps):
    item_id = _task(repo)
    if start != "pending":
        _update(repo, item_id, status=start)
    arguments = {"item_id": item_id, "status": status, "idempotency_key": _key()}
    first = _invoke(repo, "work.item.update-v1", arguments)
    expected = {"status": "done" if status == "cancelled" else status}
    assert first["item"]["status"] == expected["status"]
    event = _events(repo, item_id, "item-updated")[-1]
    assert event["payload"]["changes"]["status"] == {"from": start, "to": status, "steps": steps}
    events = len(_events(repo, item_id))
    assert _invoke(repo, "work.item.update-v1", arguments) == first
    assert len(_events(repo, item_id)) == events
    assert len(pg.list_decisions(repo, item_id)) == (status in ("done", "cancelled"))


@pytest.mark.parametrize("status", ["done", "blocked"])
def test_dependencies_refuse_the_chain_as_they_refuse_its_first_step(repo, status):
    item_id = _task(repo)
    pg.add_dep(repo, _task(repo), item_id)
    for target in ("active", status):
        refused = _refused(lambda: _update(repo, item_id, status=target))
        assert refused.code == "invalid-transition" and "blockers" in refused.message
    assert _item(repo, item_id)["status"] == "pending"
    # Cancelling needs no start, so a dependency does not stop it.
    assert _update(repo, item_id, status="cancelled")["item"]["resolution"] == "withdrawn"


@pytest.mark.parametrize("status", ["done", "blocked"])
def test_a_refused_second_step_leaves_nothing(repo, monkeypatch, status):
    item_id = _task(repo)
    real = pg._set_work_item_status_locked
    taken: list[str] = []

    def refuse_the_second(store, wi, ident, step, *args, **kwargs):
        if taken:
            raise pg.InvalidTransition("the owner refuses this step")
        taken.append(step)
        real(store, wi, ident, step, *args, **kwargs)

    arguments = {
        "item_id": item_id, "title": "T2", "description": "D", "status": status,
        "idempotency_key": _key(),
    }
    with monkeypatch.context() as patch:
        patch.setattr(pg, "_set_work_item_status_locked", refuse_the_second)
        refused = _refused(lambda: _invoke(repo, "work.item.update-v1", arguments))
    assert refused.code == "invalid-transition" and taken == ["active"]
    item = _item(repo, item_id)
    assert (item["status"], item["title"], item["description"]) == ("pending", "A task", "")
    assert [e["event_type"] for e in _events(repo, item_id)] == ["item-created"]
    assert pg.list_decisions(repo, item_id) == []
    # The key was not spent.
    assert _invoke(repo, "work.item.update-v1", arguments)["item"]["status"] == status


def test_a_started_task_is_reopened_to_pending_with_a_reason(repo):
    item_id = _task(repo)
    _update(repo, item_id, status="active")
    refused = _refused(lambda: _update(repo, item_id, status="pending"))
    assert refused.code == "invalid-transition" and "send reason" in refused.message
    reopened = _update(repo, item_id, status="pending", reason="partial")
    assert reopened["item"]["status"] == "pending"
    assert _events(repo, item_id, "item-released")[0]["actor"] == "bot:kotona/grok"
    refused = _refused(lambda: _update(repo, item_id, title="x", reason="rework"))
    assert refused.code == "invalid-arguments"


@pytest.mark.parametrize("contract", [
    {"verification_profile": "identity-separated"},
    {"verification_profile": "role-separated"},
    {"verification_profile": "human-authorized"},
])
def test_status_of_a_review_gated_task_is_refused(repo, contract):
    item_id = _task(repo)
    with repo.conn.cursor() as cur:
        item, revision, revise_count = pg._release_basis_locked(cur, repo.repo_id, item_id)
        pg._freeze_release_locked(
            cur, repo.repo_id, item, revision, revise_count, actor="owner",
            acceptance_contract=contract,
        )
    repo.conn.commit()
    for status in ("active", "blocked", "cancelled", "done"):
        refused = _refused(lambda: _update(repo, item_id, status=status))
        assert refused.code == "review-required", status
        assert "reviewer" in refused.message
    assert _item(repo, item_id)["status"] == "pending"


def test_status_of_a_browser_reviewed_task_is_refused_even_for_its_creator(repo):
    item_id = _task(repo, require_review=True)
    assert _refused(lambda: _update(repo, item_id, status="cancelled")).code == "review-required"
    assert _update(repo, item_id, priority=1)["changed"] == ["priority"]


def test_another_principals_live_lease_blocks_status_and_description(repo):
    item_id = _task(repo)
    lease, _run_id = _claim(repo, item_id, _context("Vire"))
    for change in ({"status": "done"}, {"status": "cancelled"}, {"status": "blocked"},
                   {"description": "moved"}, {"title": "swapped"}):
        refused = _refused(lambda: _update(repo, item_id, **change))
        assert refused.code == "lease-held", change
    # Planning fields stay open, and an unchanged title is no change.
    assert _update(repo, item_id, priority=1, title="A task")["changed"] == ["priority"]
    # An agent name equal to the holder changes nothing.
    refused = _refused(lambda: _update(repo, item_id, status="done", agent="Vire"))
    assert refused.code == "lease-held"
    with repo.conn.cursor() as cur:
        cur.execute(
            "UPDATE work_lease SET heartbeat_at = heartbeat_at - interval '2 hours' "
            "WHERE repo_id = %s AND lease_id = %s", (repo.repo_id, lease["lease_id"]))
    repo.conn.commit()
    assert _update(repo, item_id, status="done")["item"]["resolution"] == "accepted"


def test_text_under_verification_or_accepted_by_review_cannot_change(repo):
    item_id = _task(repo)
    with repo.conn.cursor() as cur:
        item, revision, revise_count = pg._release_basis_locked(cur, repo.repo_id, item_id)
        pg._freeze_release_locked(
            cur, repo.repo_id, item, revision, revise_count, actor="owner",
            acceptance_contract={"verification_profile": "identity-separated"},
        )
    repo.conn.commit()
    lease, run_id = _claim(repo, item_id)
    report = _invoke(repo, "work.lease.report-outcome-v3", {
        "lease_id": lease["lease_id"], "run_id": run_id, "outcome": "succeeded",
        "idempotency_key": _key(), "checks": [{"name": "tests", "status": "passed"}],
    })
    assert report["report"]["disposition"] == "awaiting-verification"
    for change in ({"description": "moved"}, {"title": "swapped"}):
        refused = _refused(lambda: _update(repo, item_id, **change))
        assert refused.code == "work-awaiting-verification", change
    assert _refused(lambda: _update(repo, item_id, status="done")).code == "review-required"
    verdict_key = _key()
    verifier = _context("bot:kotona/verifier", key=verdict_key)
    verifier.identity.authorities = frozenset({"work.outcome.verify", "work:read", "work:evidence"})
    checking = _run(repo, verifier)
    verifier.idempotency_key = None
    evidence = f"evidence-{uuid.uuid4().hex}"
    WorkApplication.postgres(repo).invoke("work.evidence.append-v1", {
        "run_id": checking, "item_id": evidence, "kind": "check", "ref": "log:1",
        "digest": "sha256:" + "a" * 64, "collector": "verifier", "provenance": {},
        "claims": [{
            "claim_type": "observation", "subject": "tests", "confirms": True,
            "detail": {"report_id": report["report"]["report_id"]},
        }],
        "validity": {"basis": "indefinite", "valid_from": "2026-01-01T00:00:00Z",
                     "valid_until": None, "component_digests": {}},
        "chain_seq": 0, "chain_prev_digest": None, "idempotency_key": evidence,
    }, verifier)
    verifier.idempotency_key = verdict_key
    WorkApplication.postgres(repo).invoke("work.outcome.verify-v1", {
        "report_id": report["report"]["report_id"], "item_id": item_id, "run_id": checking,
        "payload_digest": report["report"]["payload_digest"],
        "release_digest": lease["basis_release_digest"], "rationale": "checked",
        "checks": [{"name": "tests", "status": "passed", "evidence_item_id": evidence}],
        "idempotency_key": verdict_key,
    }, verifier)
    assert _item(repo, item_id)["resolution"] == "accepted"
    for change in ({"description": "moved"}, {"title": "swapped"}):
        refused = _refused(lambda: _update(repo, item_id, **change))
        assert refused.code == "review-required", change
    assert _update(repo, item_id, priority=1)["changed"] == ["priority"]


def test_a_task_closed_through_browser_review_keeps_its_text(repo):
    item_id = _task(repo, require_review=True)
    lease, run_id = _claim(repo, item_id)
    report = _invoke(repo, "work.lease.report-outcome-v3", {
        "lease_id": lease["lease_id"], "run_id": run_id, "outcome": "succeeded",
        "idempotency_key": _key(),
    })["report"]
    with repo.conn.cursor() as cur:
        pg.accept_reviewed_outcome(
            cur, repo, item_id=item_id, workspace_id="ws-1", principal_id="human:reviewer:1",
            actor="reviewer", report_id=report["report_id"],
            payload_digest=report["payload_digest"],
            release_digest=lease["basis_release_digest"], rationale="reviewed",
        )
    repo.conn.commit()
    assert _item(repo, item_id)["resolution"] == "accepted"
    for change in ({"description": "moved"}, {"title": "swapped"}):
        refused = _refused(lambda: _update(repo, item_id, **change))
        assert refused.code == "review-required", change
    assert _item(repo, item_id)["title"] == "A task"


@pytest.mark.parametrize("status,lease_state", [
    ("done", "settled"), ("cancelled", "settled"), ("pending", "released"), ("blocked", "active"),
])
def test_the_holder_may_change_the_status_of_its_own_leased_task(repo, status, lease_state):
    """The principal holding the lease is not another one: it may move the
    task, and the owner's rules settle or release the lease as they always do."""
    item_id = _task(repo)
    lease, _run_id = _claim(repo, item_id)
    reason = {"reason": "rework"} if status == "pending" else {}
    _update(repo, item_id, status=status, **reason)
    with repo.conn.cursor() as cur:
        cur.execute(
            "SELECT state FROM work_lease WHERE repo_id = %s AND lease_id = %s",
            (repo.repo_id, lease["lease_id"]))
        assert cur.fetchone()["state"] == lease_state


# -- comments ---------------------------------------------------------------


def test_a_comment_is_read_back_with_actor_and_agent(repo):
    item_id = _task(repo)
    arguments = {"item_id": item_id, "text": "Looked at it.", "idempotency_key": _key()}
    result = _invoke(repo, "work.item.comment-v1", {**arguments, "agent": "  Kajo  "})
    assert (result["actor"], result["agent"]) == ("bot:kotona/grok", "Kajo")
    assert _invoke(repo, "work.item.comment-v1", arguments) == result
    _invoke(repo, "work.item.comment-v1", {
        "item_id": item_id, "text": "Me too.", "idempotency_key": _key()}, OTHER)
    comments = _events(repo, item_id, "item-commented")
    assert [(c["actor"], c["payload"]) for c in comments] == [
        ("bot:kotona/grok", {"agent": "Kajo", "text": "Looked at it."}),
        ("bot:kotona/other", {"agent": None, "text": "Me too."}),
    ]
    refused = _refused(
        lambda: _invoke(repo, "work.item.comment-v1", {**arguments, "text": "changed"}))
    assert refused.code == "idempotency-conflict"


def test_two_bots_on_one_connection_are_told_apart(repo):
    item_id = _task(repo, agent="Kajo")
    _update(repo, item_id, status="active", agent="Vire")
    _update(repo, item_id, status="done")
    assert [(e["event_type"], e["actor"], e["payload"]["agent"]) for e in _events(repo, item_id)] == [
        ("item-created", "bot:kotona/grok", "Kajo"),
        ("item-updated", "bot:kotona/grok", "Vire"),
        ("item-updated", "bot:kotona/grok", None),
    ]


@pytest.mark.parametrize("name", ["", "   ", "-x", "a" * 64, "a\nb", "Kajo!", "bot:kotona/grok"])
def test_an_invalid_agent_is_refused(repo, name):
    refused = _refused(lambda: _create(repo, agent=name))
    assert refused.code == "invalid-arguments" and "agent" in refused.message
    assert pg.list_sprints(repo) == []


def test_the_longest_agent_name_is_kept(repo):
    name = "A" + "b c._-" * 10 + "de"
    assert len(name) == 63
    item_id = _task(repo, agent=name)
    assert _events(repo, item_id)[0]["payload"]["agent"] == name


@pytest.mark.parametrize("operation,arguments", [
    ("work.event.add", {"event_type": "item-commented"}),
    ("work.item.note", {"note_type": "item-created", "summary": "forged"}),
])
def test_the_generic_writers_cannot_write_task_events(repo, operation, arguments):
    created = _create(repo)
    target = ({"sprint_id": created["sprint"]["id"]} if operation == "work.event.add" else {})
    refused = _refused(lambda: WorkApplication.postgres(repo).invoke(
        operation, {**arguments, **target, "item_id": created["item"]["id"]}, GROK))
    assert refused.code == "event-type-reserved"


# -- leases -----------------------------------------------------------------


def test_lease_operations_record_the_declared_agent(repo):
    item_id = _task(repo)
    run_id = _run(repo, GROK)
    arguments = {"item_id": item_id, "run_id": run_id, "idempotency_key": _key()}
    lease = _invoke(repo, "work.lease.acquire-v2", {**arguments, "agent": "Kajo"})["lease"]
    # A retry without the name, and the v1 form, resume the same claim.
    assert _invoke(repo, "work.lease.acquire-v2", arguments)["lease"]["lease_id"] == lease["lease_id"]
    assert _invoke(repo, "work.lease.acquire-v1", arguments)["resumed"] is True
    beat = {"lease_id": lease["lease_id"], "run_id": run_id}
    for agent in ({"agent": "Kajo"}, {}, {"agent": "Vire"}, {"agent": "Vire"}):
        _invoke(repo, "work.lease.heartbeat-v2", {**beat, **agent})
    report = {
        **beat, "outcome": "succeeded", "idempotency_key": _key(),
        "checks": [{"name": "tests", "status": "passed"}],
    }
    first = _invoke(repo, "work.lease.report-outcome-v3", {**report, "agent": "Vire"})
    assert first["settled"] is True
    assert _invoke(repo, "work.lease.report-outcome-v3", report) == first
    assert [(e["payload"]["operation"], e["payload"]["agent"], e["actor"])
            for e in _events(repo, item_id, "agent-declared")] == [
        ("acquire", "Kajo", "bot:kotona/grok"),
        ("heartbeat", "Vire", "bot:kotona/grok"),
        ("report", "Vire", "bot:kotona/grok"),
    ]


def test_a_lease_without_a_name_records_it_as_absent(repo):
    item_id = _task(repo)
    _claim(repo, item_id)
    (event,) = _events(repo, item_id, "agent-declared")
    assert event["payload"]["agent"] is None


def test_published_lease_operations_take_no_agent_and_record_none(repo):
    for name in ("work.lease.acquire-v1", "work.lease.heartbeat-v1",
                 "work.lease.report-outcome-v1", "work.lease.report-outcome-v2"):
        assert "agent" not in _CONTRACTS[name].input_schema["properties"]
    item_id = _task(repo)
    _invoke(repo, "work.lease.acquire-v1", {
        "item_id": item_id, "run_id": _run(repo, GROK), "idempotency_key": _key()})
    assert _events(repo, item_id, "agent-declared") == []


def test_a_name_never_gives_access_to_anothers_lease(repo):
    item_id = _task(repo)
    lease, run_id = _claim(repo, item_id, _context("Vire"))
    refused = _refused(lambda: _invoke(repo, "work.lease.heartbeat-v2", {
        "lease_id": lease["lease_id"], "run_id": run_id, "agent": "Vire",
    }, GROK))
    assert refused.code in {"lease-not-found", "run-not-found"}
