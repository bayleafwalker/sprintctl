"""sprintctl#2215 on PostgreSQL: dependencies between repositories of a project.

Items stand in for agentops#2152 -> outctl#2155, the edge the tracker refused.
"""
from __future__ import annotations

from dataclasses import replace
import json
import threading
import time
from types import SimpleNamespace
import uuid

import jsonschema
import pytest

from sprintctl import authority, depcore, impact, maintain, outbox, pg, pg_migrations, project_dep_schema, project_deps
from sprintctl.application import (
    ApplicationRejection, ProjectMemberApplication, ProjectWorkApplication, WorkApplication,
)
from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS, catalog_operation_specs
from tests.pg._shared import (
    _PG_URL, PG_MARKS, _append_authority_command, assert_disposable_connection, dict_row, psycopg,
)

pytestmark = PG_MARKS

ADD, REMOVE, LIST = (f"work.project.dep.{name}-v1" for name in ("add", "remove", "list"))
SCHEMAS = {contract.name: contract.result_schema for contract in WORK_OPERATION_CONTRACTS}


def _connect():
    conn = psycopg.connect(_PG_URL, row_factory=dict_row)
    assert_disposable_connection(conn)
    conn.rollback()
    return conn


class Project:
    """Three member repositories, one item each, on one connection."""

    def __init__(self, scope, conn, connect=_connect):
        self.conn, self.connect = conn, connect
        self.id = f"project-{uuid.uuid4().hex}"
        self.agentops, self.outctl, self.vuoro = (scope(name) for name in ("agentops", "outctl", "vuoro"))
        self.outside = scope("outside")
        self.repos = [self.agentops, self.outctl, self.vuoro]
        self.stores = {
            repo: pg.PgStore(
                conn, repo, authority_repo_uuid=str(uuid.uuid5(uuid.NAMESPACE_URL, f"sprintctl-repo:{repo}")),
                connection_factory=connect, remote_schema_version=pg_migrations.CURRENT_SCHEMA_VERSION,
            )
            for repo in (*self.repos, self.outside)
        }
        self.sprints = {
            repo: pg.create_sprint(store, "Work", "", "2026-01-01", "2026-12-31", "active")
            for repo, store in self.stores.items()
        }
        self.blocker = self.item(self.agentops, "Release the harness")
        self.blocked = self.item(self.outctl, "Adopt the harness")

    def item(self, repo, title="item"):
        store = self.stores[repo]
        track = pg.get_or_create_track(store, self.sprints[repo], "eng")
        return repo, pg.create_work_item(store, self.sprints[repo], track, title)

    def app(self, conn=None):
        stores = {repo: replace(store, conn=conn or self.conn) for repo, store in self.stores.items()}
        return ProjectWorkApplication(
            self.id,
            tuple(ProjectMemberApplication(repo, WorkApplication.postgres(stores[repo])) for repo in self.repos),
            canonical_binding={"project_id": self.id, "backlog_repos": list(self.repos)},
        )

    def context(self, *repos, repo_id=None, principal="github:1:0"):
        allowed = set(repos or self.repos)
        return SimpleNamespace(
            identity=SimpleNamespace(
                actor="planner", principal_id=principal, workspace_id="ws-1", environment="test",
                authorities=frozenset({"work:read", "work:lifecycle", "work:project-read"}),
                authorizes_repo=lambda repo: repo in allowed,
            ),
            repo_id=repo_id, request_id="r", basis_revision=None, idempotency_key=None,
            idempotency_requirement="required",
        )

    def invoke(self, operation, arguments, context=None, conn=None):
        result = self.app(conn).invoke(operation, arguments, context or self.context())
        jsonschema.validate(result, SCHEMAS[operation])
        return result

    def add(self, blocker=None, blocked=None, *, key=None, context=None, conn=None):
        return self.invoke(ADD, {
            "blocker": _ref(blocker or self.blocker), "blocked": _ref(blocked or self.blocked),
            "idempotency_key": key or uuid.uuid4().hex,
        }, context, conn)

    def remove(self, dep_id, item=None, *, key=None, context=None):
        return self.invoke(REMOVE, {
            "item": _ref(item or self.blocked), "project_dep_id": dep_id,
            "idempotency_key": key or uuid.uuid4().hex,
        }, context)

    def read(self, operation, repo, arguments=None, *readable):
        """One repository read by an identity limited to ``readable``."""
        result = WorkApplication.postgres(self.stores[repo]).invoke(
            operation, arguments or {}, self.context(*(readable or self.repos), repo_id=repo)
        )
        jsonschema.validate(result, SCHEMAS[operation])
        return result

    def deps(self, item, *readable):
        return self.read("work.read.item", item[0], {"item_id": item[1]}, *readable)["deps"]

    def ready(self, repo):
        return [row["id"] for row in self.read("work.read.next-work", repo)["ready_items"]]

    def close(self, item, kind="accept"):
        store = self.stores[item[0]]
        if kind == "accept":
            pg.set_work_item_status(store, item[1], "active")
        pg.record_decision(
            store, item[1], kind, actor="owner", rationale="closed",
            superseded_by_item_id=self.item(item[0], "successor")[1] if kind == "supersede" else None,
        )

    def edges(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT * FROM project_dep WHERE project_id = %s ORDER BY id", (self.id,))
            rows = cur.fetchall()
        self.conn.rollback()
        return rows


def _ref(item):
    return f"{item[0]}#{item[1]}"


def _refused(call):
    with pytest.raises(ApplicationRejection) as caught:
        call()
    return caught.value.code, caught.value.message, caught.value.http_status


@pytest.fixture(scope="module")
def migrated():
    conn = _connect()
    pg.init_db(pg.PgStore(conn, "itest-project-deps"))
    yield conn
    conn.close()


@pytest.fixture
def project(pg_test_scope, migrated):
    migrated.rollback()
    return Project(pg_test_scope, migrated)


def _activate(p, item, path, *readable):
    """Start an item through the served lifecycle command."""
    store = p.stores[item[0]]
    row = pg.get_work_item(store, item[1])
    producer = outbox.open_outbox(path)
    try:
        record = _append_authority_command(
            producer, store, record_type="item.transition", aggregate_type="item",
            aggregate_uuid=row["aggregate_uuid"], basis_revision=authority.item_revision(row),
            payload={"to_status": "active"}, actor="planner",
        )
    finally:
        producer.close()
    context = p.context(*(readable or p.repos), repo_id=item[0])
    context.basis_revision, context.idempotency_key = record.basis_revision, record.event_id
    from dataclasses import asdict
    return WorkApplication.postgres(store).invoke(
        "work.lifecycle.arbitrate", {"record": asdict(record)}, context
    )


def _reading(context, *repos):
    """The same caller, who may read ``repos``."""
    identity = SimpleNamespace(**{**vars(context.identity), "authorizes_repo": lambda repo: repo in repos})
    return SimpleNamespace(**{**vars(context), "identity": identity})


# -- readiness -------------------------------------------------------------


def test_blocker_in_another_repository_holds_the_item_until_accepted(project, tmp_path):
    p = project
    # The repository operation still refuses the edge, and without it the item is falsely ready.
    code, message, _ = _refused(lambda: WorkApplication.postgres(p.stores[p.outctl]).invoke(
        "work.item.dep.add", {"item_id": p.blocker[1], "blocked_item_id": p.blocked[1]},
        p.context(repo_id=p.outctl),
    ))
    assert (code, message) == ("dependency-rejected", f"Work item #{p.blocker[1]} not found")
    assert p.ready(p.outctl) == [p.blocked[1]]

    added = p.add()
    assert added["created"] is True
    assert (added["blocker"], added["blocked"]) == (_ref(p.blocker), _ref(p.blocked))
    view = {
        "project_dep_id": added["project_dep_id"], "visible": True, "resolved": False,
        "ref": _ref(p.blocker), "title": "Release the harness", "status": "pending", "resolution": None,
    }

    # next-work, its explanation, item show, context and the project read all name the blocker.
    assert p.ready(p.outctl) == []
    [waiting] = p.read("work.read.next-work", p.outctl)["waiting_on_other_repositories"]
    assert (waiting["id"], waiting["unresolved_remote_blockers"]) == (p.blocked[1], [view])
    explained = p.read("work.read.next-work-explain", p.outctl)
    [row] = explained["dependency_waiting_items"]
    assert row["unresolved_blockers"] == 1 and row["unresolved_blocker_ids"] == []
    assert row["unresolved_remote_blockers"] == [view] and row["stopped_by"] is None
    assert explained["next_action"]["blocker_ref"] == _ref(p.blocker)
    assert f"sprintctl item show --id {_ref(p.blocker)}" in explained["recommended_commands"]
    context = p.read("work.read.context", p.outctl)
    assert context["next_action"]["summary"] == f"Resolve blocker {_ref(p.blocker)} to unblock item #{p.blocked[1]}."
    assert next(c for c in context["conflicts"] if c["kind"] == "dependency-blocked")["blocker_refs"] == [_ref(p.blocker)]
    assert p.deps(p.blocked)["remote_blocked_by"] == [view]
    assert p.deps(p.blocker)["remote_blocks"][0]["ref"] == _ref(p.blocked)
    aggregate = p.invoke("work.project.next-work", {})
    assert [row["id"] for row in aggregate["ready_items"]] == [p.blocker[1]]
    member = next(row for row in aggregate["repositories"] if row["origin_repo"] == p.outctl)
    assert member["waiting_on_other_repositories"] == [waiting]
    public = p.read("work.public.item-v1", p.outctl, {"work_id": p.blocked[1]})["item"]
    assert (public["blocked"], public["blocked_by"]) == (True, [])

    # Both activation paths refuse. The stored refusal does not name the other repository.
    with pytest.raises(pg.InvalidTransition, match="1 in other repositories"):
        pg.set_work_item_status(p.stores[p.outctl], p.blocked[1], "active")
    refused = _activate(p, p.blocked, tmp_path / "outbox.db")
    assert refused["reason_code"] == "unresolved-dependencies" and _ref(p.blocker) in refused["reason_detail"]
    [stored] = authority.list_authority_decisions(p.stores[p.outctl])
    assert p.agentops not in stored.reason_detail

    p.close(p.blocker)
    assert p.ready(p.outctl) == [p.blocked[1]]
    assert p.deps(p.blocked)["remote_blocked_by"][0]["resolved"] is True
    pg.set_work_item_status(p.stores[p.outctl], p.blocked[1], "active")


@pytest.mark.parametrize("kind,releases", [
    ("accept", True), ("supersede", True), ("withdraw", False), ("reject", False),
])
def test_only_delivered_or_superseded_blockers_release(project, tmp_path, kind, releases):
    p = project
    dep_id = p.add()["project_dep_id"]
    p.close(p.blocker, kind)
    assert p.ready(p.outctl) == ([p.blocked[1]] if releases else [])
    if releases:
        return
    # The refusal can be stored, so it says neither which item nor how it closed.
    assert _activate(p, p.blocked, tmp_path / "outbox.db")["reason_code"] == "unresolved-dependencies"
    [stored] = authority.list_authority_decisions(p.stores[p.outctl])
    assert f"#{p.blocker[1]}" not in stored.reason_detail and "was " not in stored.reason_detail
    explained = p.read("work.read.next-work-explain", p.outctl)
    [row] = explained["dependency_waiting_items"]
    assert row["stopped_by_remote"] == [_ref(p.blocker)]
    assert f"--id {p.blocked[1]} --dep-id {dep_id} --project" in row["stop_reason"]
    assert explained["next_action"]["kind"] == "resolve-blocker"
    assert explained["next_action"]["blocker_ref"] == _ref(p.blocker)
    p.remove(dep_id)
    assert p.ready(p.outctl) == [p.blocked[1]]


def test_claims_and_completion_follow_the_same_rule(project):
    from tests.pg.test_work_lease import A, _claim, _complete, _run

    p = project
    store = p.stores[p.outctl]
    digest = pg.reserve(store, p.blocked[1], actor="planner", session_id="s")["release_digest"]
    run = _run(store, A)
    dep_id = p.add()["project_dep_id"]
    code, message, _ = _refused(lambda: _claim(store, A, p.blocked[1], run, "remote-blocked"))
    assert code == "work-blocked" and p.agentops not in message
    assert "waits on unsettled blockers 1 in other repositories" in message
    reader = _reading(A, p.outctl, p.agentops)
    message = _refused(lambda: _claim(store, reader, p.blocked[1], run, "remote-blocked"))[1]
    assert f"waits on unsettled blockers {_ref(p.blocker)}" in message
    p.remove(dep_id)
    lease = _claim(store, A, p.blocked[1], run, "remote-released")["lease"]
    p.add()
    code, message, _ = _refused(lambda: _complete(store, reader, lease["lease_id"], run, "remote-late"))
    assert code == "work-blocked" and _ref(p.blocker) in message
    # The report is stored and replayed; only this answer names the blocker.
    message = _refused(lambda: _complete(store, A, lease["lease_id"], run, "remote-late"))[1]
    assert "1 in other repositories" in message and p.agentops not in message
    release = pg.get_release(store, digest)
    assessed = p.read("work.completion.assess-v1", p.outctl, {
        "item_id": p.blocked[1], "expected_revision": release["item_revision"],
        "release_digest": digest,
    })
    assert assessed["assessment"]["status"] == "blocked"
    assert assessed["owner_facts"]["remote_blocker_count"] == 1


def test_reviewed_result_is_not_acceptable_while_blocked_elsewhere(project):
    from tests.pg.test_work_lease import A, _claim, _complete, _context, _invoke, _run

    p = project
    store = p.stores[p.outctl]
    creator = _context("github:400:0")
    creator.identity.authorities = frozenset({"work:task.create"})
    key = uuid.uuid4().hex
    item = (p.outctl, _invoke(store, "work.item.create-v1", {
        "sprint_id": p.sprints[p.outctl], "track_name": "eng", "title": "Reviewed work",
        "require_review": True, "idempotency_key": key,
    }, creator)["item"]["id"])
    run = _run(store, A)
    lease = _claim(store, A, item[1], run, f"claim-{key}")["lease"]
    report = _complete(store, A, lease["lease_id"], run, f"report-{key}")["report"]
    reviewer = _context("github:300:0")
    reviewer.identity.authorities = frozenset({"work:review.accept"})
    reviewer.identity.browser_work_review = True
    reviewer.idempotency_key = f"accept-{key}"

    def reviewable():
        return _invoke(store, "work.outcome.review-v1", {"item_id": item[1]}, reviewer)["reviewable_report_id"]

    assert reviewable() == report["report_id"]
    p.add(blocked=item)
    assert reviewable() is None
    def accept(context):
        return _refused(lambda: _invoke(store, "work.outcome.accept-v1", {
            "item_id": item[1], "report_id": report["report_id"], "payload_digest": report["payload_digest"],
            "release_digest": pg.current_release(store, item[1])["release_digest"],
            "rationale": "Reviewed.", "idempotency_key": f"accept-{key}",
        }, context))

    code, message, _ = accept(reviewer)
    assert code == "work-blocked" and p.agentops not in message
    assert _ref(p.blocker) in accept(_reading(reviewer, p.outctl, p.agentops))[1]
    assert pg.list_decisions(store, item[1]) == []


def test_items_without_edges_keep_their_output(project):
    p = project
    first, second = p.item(p.vuoro), p.item(p.vuoro)
    pg.add_dep(p.stores[p.vuoro], first[1], second[1])
    explained = p.read("work.read.next-work-explain", p.vuoro)
    assert set(explained["dependency_waiting_items"][0]) == {
        "id", "title", "track", "assignee", "unresolved_blockers", "unresolved_blocker_ids",
        "unresolved_blocker_titles", "stopped_by", "stop_reason", "reason_code", "reason",
        "graph_ready", "dispatch_admissible", "reasons",
    }
    assert explained["next_action"]["blocker_item_id"] == first[1]
    assert "waiting_on_other_repositories" not in p.read("work.read.next-work", p.vuoro)
    assert p.deps(second)["remote_blocked_by"] == [] and len(p.deps(second)["blocked_by"]) == 1


def test_impact_names_other_repositories(project):
    p = project
    p.add()
    local = p.item(p.outctl)
    pg.add_dep(p.stores[p.outctl], p.blocked[1], local[1])

    def report(item):
        return impact.build_impact(
            lambda ident: p.read("work.read.item", item[0], {"item_id": ident}), lambda ident: [], item[1]
        )

    assert report(p.blocker)["item"]["remote_blocks"][0]["ref"] == _ref(p.blocked)
    waiting = report(p.blocked)
    assert waiting["item"]["unresolved_remote_blockers"][0]["ref"] == _ref(p.blocker)
    assert waiting["dependents"][0]["stopped_by"] is None  # not known without reading agentops
    p.close(p.blocker, "withdraw")
    stopped = report(p.blocked)
    assert stopped["item"]["stopped_by_remote"] == [_ref(p.blocker)]
    assert stopped["dependents"][0]["stopped_by"] == [p.blocked[1]]


# -- what a caller may see and name ----------------------------------------


def test_blocker_the_caller_may_not_read_shows_only_that_it_holds(project, tmp_path):
    p = project
    dep_id = p.add()["project_dep_id"]
    hidden = {"project_dep_id": dep_id, "resolved": False, "visible": False, "ref": None}
    reads = [
        p.deps(p.blocked, p.outctl),
        p.read("work.read.next-work", p.outctl, {}, p.outctl),
        p.read("work.read.next-work-explain", p.outctl, {}, p.outctl),
        p.read("work.read.context", p.outctl, {}, p.outctl),
        p.deps(p.blocker, p.agentops),
        _activate(p, p.blocked, tmp_path / "outbox.db", p.outctl),
    ]
    assert reads[0]["remote_blocked_by"] == [hidden]
    assert reads[1]["ready_items"] == []
    assert reads[2]["dependency_waiting_items"][0]["unresolved_remote_blockers"] == [hidden]
    assert reads[2]["next_action"]["kind"] == "unblock-dependent-work"
    assert reads[4]["remote_blocks"] == [{"project_dep_id": dep_id, "visible": False, "ref": None}]
    for index, result in enumerate(reads):
        text = json.dumps(result)
        for secret in ((p.outctl, "Adopt the harness") if index == 4 else (p.agentops, "Release the harness")):
            assert secret not in text

    # A withdrawn blocker still holds, and its outcome stays private.
    p.close(p.blocker, "withdraw")
    explained = p.read("work.read.next-work-explain", p.outctl, {}, p.outctl)
    [row] = explained["dependency_waiting_items"]
    assert row["unresolved_remote_blockers"] == [hidden] and row["stopped_by_remote"] == []
    assert "withdrawn" not in json.dumps(explained)


def test_missing_and_forbidden_references_are_refused_alike(project):
    p = project
    dep_id = p.add()["project_dep_id"]
    missing = 2**40
    forbidden_repo = p.context(p.outctl)

    def same(call_missing, call_forbidden, replace_ref):
        first, second = _refused(call_missing), _refused(call_forbidden)
        assert (first[0], first[2]) == (second[0], second[2])
        assert first[1].replace(*replace_ref) == second[1]

    absent = (p.agentops, missing)
    names = (_ref(absent), _ref(p.blocker))
    same(lambda: p.add(absent), lambda: p.add(p.blocker, context=forbidden_repo), names)
    same(lambda: p.invoke(LIST, {"item": _ref(absent)}),
         lambda: p.invoke(LIST, {"item": _ref(p.blocker)}, forbidden_repo), names)
    # A repository outside the project, even one the identity may read.
    foreign = p.item(p.outside)
    everything = p.context(*p.repos, p.outside)
    same(lambda: p.add(absent), lambda: p.add(foreign, context=everything), (_ref(absent), _ref(foreign)))
    # An edge that does not exist, and one whose waiting item is in a forbidden repository.
    blocker_only = p.context(p.agentops)
    same(lambda: p.remove(missing, p.blocker), lambda: p.remove(dep_id, p.blocker, context=blocker_only),
         (str(missing), str(dep_id)))
    same(lambda: p.remove(missing), lambda: p.remove(dep_id, context=blocker_only), (str(missing), str(dep_id)))
    assert _refused(lambda: p.remove(dep_id, p.item(p.outctl)))[0] == "project-dependency-not-found"
    assert _refused(lambda: p.add(p.item(p.outctl)))[0] == "same-repository-dependency"
    assert _refused(lambda: p.add((p.agentops, 2**70)))[0] == "invalid-arguments"
    assert len(p.edges()) == 1


def test_list_shows_the_project_and_one_item(project):
    p = project
    p.add()
    p.add(p.item(p.vuoro), p.blocker)
    assert [edge["blocked"]["ref"] for edge in p.invoke(LIST, {})["dependencies"]] == [_ref(p.blocked), _ref(p.blocker)]
    assert len(p.invoke(LIST, {"item": _ref(p.blocker)})["dependencies"]) == 2
    partial = p.invoke(LIST, {"item": _ref(p.blocked)}, p.context(p.outctl))["dependencies"]
    assert partial[0]["blocker"] == {"visible": False, "ref": None}
    assert _refused(lambda: p.invoke(LIST, {}, p.context(p.outctl)))[0] == "project-member-unauthorized"
    edges, truncated = project_deps.list_edges(p.stores[p.agentops], p.id, limit=1)
    assert len(edges) == 1 and truncated


# -- replay, removal, cycles ------------------------------------------------


def test_replay_returns_the_first_result_and_refuses_a_changed_body(project):
    p = project
    key = uuid.uuid4().hex
    first = p.add(key=key)
    assert p.add(key=key) == first and len(p.edges()) == 1
    assert p.add()["created"] is False
    # Changed in either repository, including the one that would own the edge.
    for blocker, blocked in ((p.item(p.agentops), p.blocked), (p.blocker, p.item(p.outctl)), (p.blocker, p.item(p.vuoro))):
        assert _refused(lambda: p.add(blocker, blocked, key=key))[2] == 409
    # Permission is checked again before a replay.
    assert _refused(lambda: p.add(key=key, context=p.context(p.outctl)))[0] == "project-reference-unavailable"
    assert len(p.edges()) == 1


def test_removal_keeps_history_and_a_new_edge_is_a_new_generation(project):
    p = project
    old = p.add()["project_dep_id"]
    key = uuid.uuid4().hex
    removed = p.remove(old, p.blocker, key=key)  # either side names it
    assert p.remove(old, p.blocker, key=key) == removed
    assert _refused(lambda: p.remove(old))[0] == "project-dependency-not-found"
    assert p.ready(p.outctl) == [p.blocked[1]]
    [event] = [e for e in pg.list_events(p.stores[p.outctl], p.sprints[p.outctl]) if e["event_type"] == "project-dep-removed"]
    assert (event["actor"], event["work_item_id"]) == ("planner", p.blocked[1])
    assert p.agentops not in json.dumps(event)

    new = p.add()["project_dep_id"]
    # Replaying the first removal must not touch the new edge.
    assert p.remove(old, p.blocker, key=key) == removed
    assert [(row["id"], row["removed_by"]) for row in p.edges()] == [(old, "planner"), (new, None)]
    assert p.ready(p.outctl) == []


def test_edge_whose_blocker_left_the_project_still_holds_and_can_be_removed(project):
    p = project
    dep_id = p.add()["project_dep_id"]
    reader = p.context()
    p.repos = [p.outctl, p.vuoro]
    assert p.ready(p.outctl) == []
    assert _refused(lambda: p.add(p.item(p.agentops), context=reader))[0] == "project-reference-unavailable"
    p.remove(dep_id, context=reader)
    assert p.ready(p.outctl) == [p.blocked[1]]


def test_late_retry_after_a_membership_change_does_not_recreate_a_removed_edge(project):
    p = project
    key, removal = uuid.uuid4().hex, uuid.uuid4().hex
    context, blocker = p.context(), p.item(p.vuoro)
    first = p.add(blocker, key=key)
    removed = p.remove(first["project_dep_id"], key=removal)
    # The first member in name order leaves; later another one joins.
    for repos in ([p.outctl, p.vuoro], [p.outctl, p.vuoro, p.outside]):
        p.repos = repos
        assert p.add(blocker, key=key, context=context) == first
        assert _refused(lambda: p.add(p.item(p.vuoro), key=key, context=context))[2] == 409
        assert p.remove(first["project_dep_id"], key=removal, context=context) == removed
    assert [row["removed_by"] for row in p.edges()] == ["planner"]
    assert p.ready(p.outctl) == [p.blocked[1]]
    # Another project has its own keys.
    p.id = f"project-{uuid.uuid4().hex}"
    assert p.add(blocker, key=key)["created"] is True


@pytest.mark.parametrize("change", ["left", "other-project"])
def test_waiting_repository_can_always_remove_its_own_edge(project, change):
    p = project
    dep_id, outsider = p.add()["project_dep_id"], p.context(p.agentops, p.vuoro)
    if change == "left":
        p.repos = [p.agentops, p.vuoro]
    else:
        p.id = f"project-{uuid.uuid4().hex}"
    assert p.ready(p.outctl) == []
    for item in (p.blocked, p.blocker):
        assert _refused(lambda: p.remove(dep_id, item, context=outsider))[0] == "project-dependency-not-found"
    assert p.ready(p.outctl) == []
    key, owner = uuid.uuid4().hex, p.context(p.outctl)
    removed = p.remove(dep_id, key=key, context=owner)
    # The owner of the hold may not read the blocker, so the answer does not name it.
    assert (removed["blocker"], removed["blocked"]) == (None, _ref(p.blocked))
    assert p.ready(p.outctl) == [p.blocked[1]]
    # A replay shows what the caller may read now, and needs the waiting repository.
    assert p.remove(dep_id, key=key, context=owner) == removed
    assert p.remove(dep_id, key=key, context=p.context(p.outctl, p.agentops))["blocker"] == _ref(p.blocker)
    assert _refused(lambda: p.remove(dep_id, key=key, context=outsider))[0] == "project-dependency-not-found"


def test_cycles_through_two_or_three_repositories_are_refused(project):
    p = project
    p.add()
    assert _refused(lambda: p.add(p.blocked, p.blocker))[0] == "dependency-cycle"
    # Through a local edge and a third repository.
    onward = p.item(p.outctl)
    pg.add_dep(p.stores[p.outctl], p.blocked[1], onward[1])
    third = p.item(p.vuoro)
    p.add(onward, third)
    assert _refused(lambda: p.add(third, p.blocker))[0] == "dependency-cycle"
    # A local edge can close one too; a purely local cycle is accepted as before.
    before, after = p.item(p.agentops), p.item(p.agentops)
    middle = p.item(p.outctl)
    p.add(before, middle)
    p.add(middle, after)
    with pytest.raises(ValueError, match="through another repository"):
        pg.add_dep(p.stores[p.agentops], after[1], before[1])
    x, y = p.item(p.agentops), p.item(p.agentops)
    pg.add_dep(p.stores[p.agentops], x[1], y[1])
    assert pg.add_dep(p.stores[p.agentops], y[1], x[1])


@pytest.mark.parametrize("local_half", [False, True])
def test_two_writers_cannot_each_add_half_of_a_cycle(project, local_half):
    p = project
    before, after = p.blocker, p.item(p.agentops)
    p.add(before, p.blocked)
    if not local_half:
        after = before

    def cross(conn):
        p.add(p.blocked, after, conn=conn)

    if local_half:
        def other(conn):
            pg.add_dep(replace(p.stores[p.agentops], conn=conn), after[1], before[1])
    else:
        p.remove(p.edges()[0]["id"])

        def other(conn):
            p.add(before, p.blocked, conn=conn)

    barrier, outcomes = threading.Barrier(2), {}

    def race(name, write):
        with _connect() as conn:
            barrier.wait()
            try:
                write(conn)
                outcomes[name] = "added"
            except (ApplicationRejection, ValueError) as exc:
                outcomes[name] = str(exc)

    threads = [threading.Thread(target=race, args=pair) for pair in (("cross", cross), ("other", other))]
    # Hold the graph lock until both writers wait for it, so they truly overlap.
    with _connect() as holder:
        with holder.cursor() as cur:
            project_deps.lock_graph(cur)
            for thread in threads:
                thread.start()
            _await_waiters(cur, 2)
        holder.rollback()
    for thread in threads:
        thread.join(30)
    assert sorted(value == "added" for value in outcomes.values()) == [False, True], outcomes
    assert "cycle" in next(value for value in outcomes.values() if value != "added")


def _await_waiters(cur, count):
    import time

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        cur.execute("SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
        if cur.fetchone()["n"] >= count:
            return
        time.sleep(0.02)
    raise AssertionError("writers did not wait for the dependency graph lock")


@pytest.mark.parametrize("killed", [False, True])
@pytest.mark.parametrize("write", ["add", "remove"])
def test_interruption_between_the_edge_and_its_receipt_leaves_neither(project, monkeypatch, write, killed):
    p = project
    dep_id = p.add()["project_dep_id"] if write == "remove" else None
    before, key = p.edges(), uuid.uuid4().hex
    original = pg._record_idempotent_result

    def interrupt(cur, *args, **kwargs):
        if killed:
            with _connect() as admin:
                admin.execute("SELECT pg_terminate_backend(%s)", (cur.connection.info.backend_pid,))
            return original(cur, *args, **kwargs)
        raise RuntimeError("injected before the receipt")

    monkeypatch.setattr(pg, "_record_idempotent_result", interrupt)
    conn = _connect()
    app = p.app(conn)
    arguments = {"blocker": _ref(p.blocker), "blocked": _ref(p.blocked), "idempotency_key": key} if write == "add" else {
        "item": _ref(p.blocked), "project_dep_id": dep_id, "idempotency_key": key}
    operation = ADD if write == "add" else REMOVE
    if killed:
        assert _refused(lambda: app.invoke(operation, arguments, p.context()))[0] == "postgres-runtime-unavailable"
        home = next(m.application for m in app.members if m.origin_repo == p.outctl)
        assert home.store.conn is None  # nothing more is sent on the lost session
    else:
        with pytest.raises(RuntimeError, match="injected"):
            app.invoke(operation, arguments, p.context())
    assert p.edges() == before
    monkeypatch.setattr(pg, "_record_idempotent_result", original)
    # The same application, on a new connection when the old one died, completes the same key.
    result = app.invoke(operation, arguments, p.context())
    assert result.get("created") or result.get("removed")
    for member in app.members:
        if member.application.store.conn is not None:
            member.application.store.conn.close()


# -- carried items, schema --------------------------------------------------


def test_carrying_either_end_keeps_the_edge(project):
    p = project
    p.add()
    for repo in (p.outctl, p.agentops):
        store = p.stores[repo]
        target = pg.create_sprint(store, "Next", "", "2026-01-01", "2026-12-31", "planned")
        [copy] = maintain.carryover(store, p.sprints[repo], target, _m=pg)
        p.sprints[repo] = target
        if repo == p.outctl:
            p.blocked = (repo, copy["id"])
        else:
            p.blocker = (repo, copy["id"])
        assert p.read("work.read.next-work", p.outctl, {"sprint_id": p.sprints[p.outctl]})["ready_items"] == []
    [held] = [v for v in p.deps(p.blocked)["remote_blocked_by"] if not v["resolved"]]
    assert held["ref"] == _ref(p.blocker)
    p.close(p.blocker)
    assert [row["id"] for row in p.read(
        "work.read.next-work", p.outctl, {"sprint_id": p.sprints[p.outctl]})["ready_items"]] == [p.blocked[1]]


@pytest.mark.parametrize("side", ["blocked", "blocker"])
def test_carryover_and_an_open_dependency_write_wait_for_each_other(project, side):
    """Without the shared lock a carry misses the edge being added and frees the copy."""
    p = project
    repo = getattr(p, side)[0]
    target = pg.create_sprint(p.stores[repo], "Next", "", "2026-01-01", "2026-12-31", "planned")
    writer, carrier, errors = _connect(), _connect(), []
    store = replace(p.stores[repo], conn=carrier)

    def carry():
        try:
            maintain.carryover(store, p.sprints[repo], target, _m=pg)
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    try:
        with writer.cursor() as cur:
            project_deps.lock_graph(cur)
            project_deps.add_edge(cur, p.id, p.blocker, p.blocked, actor="planner")
            thread = threading.Thread(target=carry)
            thread.start()
            deadline = time.monotonic() + 10
            waiting = None
            while time.monotonic() < deadline and thread.is_alive():
                waiting = p.conn.execute(
                    "SELECT locktype FROM pg_locks WHERE pid = %s AND NOT granted", (carrier.info.backend_pid,)
                ).fetchone()
                p.conn.rollback()
                if waiting:
                    break
                time.sleep(0.01)
            # On the graph lock, before it holds any item another writer needs.
            assert waiting and waiting["locktype"] == "advisory"
        writer.commit()
        thread.join(10)
        assert errors == [] and not thread.is_alive()
    finally:
        writer.close()
        carrier.close()
    copy = max(row["id"] for row in pg.list_work_items(p.stores[repo]))
    held = (p.outctl, copy) if side == "blocked" else p.blocked
    assert any(not view["resolved"] for view in p.deps(held)["remote_blocked_by"])


# -- copies that leave the edges out ----------------------------------------


@pytest.mark.parametrize("side", ["blocked", "blocker"])
def test_replacing_a_repository_never_drops_an_active_edge(project, side):
    p = project
    store = p.stores[getattr(p, side)[0]]
    dep_id = p.add()["project_dep_id"]
    records = pg.export_from_postgres(p.conn, store.repo_id)
    p.conn.rollback()
    with pytest.raises(project_deps.ProjectDependencyError, match="1 active dependency") as refused:
        pg.import_ndjson(store, records, replace=True)
    assert refused.value.code == "project-dependencies-active"
    other = p.agentops if side == "blocked" else p.outctl
    assert other not in str(refused.value) and p.ready(p.outctl) == []
    p.remove(dep_id)
    # The removed edge no longer matters on either side.
    pg.import_ndjson(store, records, replace=True)
    assert p.ready(p.outctl) == [p.blocked[1]]


def test_replace_waits_for_an_edge_being_added(project):
    p = project
    store = replace(p.stores[p.outctl], conn=_connect())
    records = pg.export_from_postgres(store.conn, p.outctl)
    store.conn.rollback()
    writer, errors = _connect(), []

    def replace_all():
        try:
            pg.import_ndjson(store, records, replace=True)
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    try:
        with writer.cursor() as cur:
            project_deps.lock_graph(cur)
            thread = threading.Thread(target=replace_all)
            thread.start()
            thread.join(0.5)
            assert thread.is_alive()
            project_deps.add_edge(cur, p.id, p.blocker, p.blocked, actor="planner")
        writer.commit()
        thread.join(10)
    finally:
        writer.close()
        store.conn.close()
    assert [getattr(error, "code", error) for error in errors] == ["project-dependencies-active"]
    assert p.ready(p.outctl) == []


@pytest.mark.parametrize("side", ["blocked", "blocker"])
def test_archive_counts_the_edges_it_leaves_out(project, pg_test_scope, side):
    from sprintctl import work_archive, work_archive_restore, work_archive_validation

    p = project
    repo = getattr(p, side)[0]
    store = p.stores[repo]
    plain = work_archive.export_repository(store, workspace_id="ws-1")
    assert "omitted_project_dependencies" not in plain
    dep_id = p.add()["project_dep_id"]
    archive = work_archive.export_repository(store, workspace_id="ws-1")
    assert archive["omitted_project_dependencies"] == 1
    jsonschema.validate(archive, SCHEMAS["work.archive.export-v1"])
    work_archive_validation.validate_archive(archive, expected_repo_id=repo)
    for wrong in (0, -1, True, "1"):
        with pytest.raises(ValueError, match="omitted"):
            work_archive_validation.validate_archive(
                {**archive, "omitted_project_dependencies": wrong}, expected_repo_id=repo)
    destination = replace(store, repo_id=pg_test_scope("restored"))
    result = work_archive_restore.restore_repository(
        destination, {**archive, "repo_id": destination.repo_id}, workspace_id="ws-1", actor="admin")
    assert result["omitted_project_dependencies"] == 1
    jsonschema.validate(result, SCHEMAS["work.archive.restore-v1"])
    p.remove(dep_id)
    assert "omitted_project_dependencies" not in work_archive.export_repository(store, workspace_id="ws-1")


def test_commands_report_the_edges_they_leave_out(project, tmp_path, monkeypatch):
    from click.testing import CliRunner

    from sprintctl.cli import cli

    p = project
    p.add()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SPRINTCTL_BACKEND", "remote")
    monkeypatch.setenv("SPRINTCTL_URL", _PG_URL)

    def run(repo, *args):
        checkout = tmp_path / repo
        (checkout / ".git").mkdir(parents=True, exist_ok=True)
        (checkout / ".sprintctl").mkdir(exist_ok=True)
        (checkout / ".sprintctl" / "backend.json").write_text(json.dumps({"backend": "remote", "repo_id": repo}))
        monkeypatch.chdir(checkout)
        result = CliRunner().invoke(cli, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    note = "project_dep: 1 active dependency with other repositories not copied"
    for repo in (p.outctl, p.agentops):
        recovered = run(repo, "db", "recover-from-remote", "--output", str(tmp_path / f"{repo}.db"), "--verify")
        assert note in recovered and "project_dep: source=1 recovered=0 [not copied]" in recovered
        backfill = ("remote-backfill", "--source-url", _PG_URL, "--url", _PG_URL, "--repo-id", repo, "--dry-run")
        assert note in run(repo, *backfill)
        assert json.loads(run(repo, *backfill, "--json"))["omitted_project_dependencies"] == 1
    clean = run(p.vuoro, "db", "recover-from-remote", "--output", str(tmp_path / "clean.db"), "--verify")
    assert "not copied]" in clean and "project_dep: source=0" in clean and "with other repositories" not in clean


@pytest.fixture
def isolated():
    name = "project_dep_migration_" + uuid.uuid4().hex

    def connect():
        return psycopg.connect(_PG_URL, row_factory=dict_row, options=f"-c search_path={name}")

    with _connect() as admin:
        admin.execute(f'CREATE SCHEMA "{name}"')
        admin.commit()
        conn = connect()
        pg.init_db(pg.PgStore(conn, "itest-project-dep-migration", connection_factory=connect))
        try:
            yield Project(lambda label: f"itest-{label}", conn, connect)
        finally:
            conn.close()
            admin.execute(f'DROP SCHEMA "{name}" CASCADE')


def _downgrade(p):
    p.conn.execute("DROP TABLE project_dep")
    # Rebuild the (empty) receipt table as it was before schema 38. Dropping the
    # added column would leave a gap in the attribute numbers.
    p.conn.execute("DROP TABLE maintenance_capability_receipt")
    with p.conn.cursor() as cur:
        pg._apply_schema_version_6(cur)
    p.conn.execute("UPDATE schema_version SET version = %s", (project_dep_schema.SCHEMA_VERSION - 1,))
    p.conn.commit()
    for store in p.stores.values():
        store.remote_schema_version = project_dep_schema.SCHEMA_VERSION - 1


def test_previous_schema_serves_everything_else_and_upgrades_in_place(isolated):
    p = isolated
    first, second = p.item(p.outctl), p.item(p.outctl)
    store = p.stores[p.outctl]
    pg.add_dep(store, first[1], second[1])
    _downgrade(p)

    assert pg_migrations.require_compatible_schema(store)["compatible"]
    offered = {spec["name"] for spec in catalog_operation_specs(
        resource_schema_available=True, remote_schema_version=store.remote_schema_version)}
    assert offered.isdisjoint({ADD, REMOVE, LIST}) and "work.item.dep.add" in offered
    for call in (p.add, lambda: p.remove(1), lambda: p.invoke(LIST, {})):
        assert _refused(call)[0] == "owner-capability-unavailable"
    assert set(p.deps(second)) == {"blocked_by", "blocks"}
    assert p.ready(p.outctl) == [p.blocked[1], first[1]]
    pg.add_dep(store, p.blocked[1], first[1])
    before = pg.list_deps_blocking(store, first[1]), pg.get_work_item(store, second[1])
    p.conn.rollback()

    assert pg_migrations.migrate_schema(store)["applied_versions"] == list(
        range(project_dep_schema.SCHEMA_VERSION, pg_migrations.CURRENT_SCHEMA_VERSION + 1))
    assert pg_migrations.migrate_schema(store)["applied_versions"] == []
    assert (pg.list_deps_blocking(store, first[1]), pg.get_work_item(store, second[1])) == before
    # A process that started on the old schema refuses the operations, but honours
    # edges another process adds.
    behind = replace(p.stores[p.outctl], remote_schema_version=project_dep_schema.SCHEMA_VERSION - 1)
    for member in p.stores.values():
        member.remote_schema_version = project_dep_schema.SCHEMA_VERSION
    p.add()
    with pytest.raises(pg.InvalidTransition):
        pg.set_work_item_status(behind, p.blocked[1], "active")


def test_migration_rolls_back_whole_and_refuses_a_foreign_table(isolated, monkeypatch):
    p = isolated
    _downgrade(p)
    store = p.stores[p.outctl]
    original = project_dep_schema.install

    def fail(cur):
        original(cur)
        raise RuntimeError("injected after the DDL")

    monkeypatch.setattr(project_dep_schema, "install", fail)
    with pytest.raises(RuntimeError, match="injected"):
        pg_migrations.migrate_schema(store)
    monkeypatch.undo()
    assert pg_migrations.compatibility_handshake(store)["remote_schema"]["actual"] == project_dep_schema.SCHEMA_VERSION - 1
    p.conn.execute("CREATE TABLE project_dep (id int)")
    p.conn.commit()
    with pytest.raises(pg_migrations.RemoteSchemaMigrationError, match="pre-existing"):
        pg_migrations.migrate_schema(store)
    p.conn.execute("UPDATE schema_version SET version = %s", (project_dep_schema.SCHEMA_VERSION,))
    p.conn.commit()
    assert pg_migrations.compatibility_handshake(store)["reason"] == "project-dependency-storage-missing"
