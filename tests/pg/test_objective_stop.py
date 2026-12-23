"""vuoro#2672 on PostgreSQL: every admission path refuses work an objective stopped."""

import pytest

from sprintctl import authority, impact, outbox, pg
from tests.pg._shared import _PG_URL, PG_MARKS, _append_authority_command, dict_row, psycopg
from tests.pg.test_work_lease import (
    A, _app, _claim, _complete, _context, _invoke, _items, _refused, _run,
)

pytestmark = PG_MARKS


@pytest.fixture
def pair(store, monkeypatch):
    # Snapshot reads open their own connection.
    monkeypatch.setattr(store, "connection_factory", lambda: psycopg.connect(_PG_URL, row_factory=dict_row))
    objective, dependent = _items(store, 2)
    pg.add_dep(store, objective, dependent)
    return objective, dependent


def _close(store, item_id, kind):
    if kind == "accept":
        pg.set_work_item_status(store, item_id, "active")
    pg.record_decision(store, item_id, kind, actor="owner", rationale="objective closed")


def _removal(item_id, dep_id):
    return f"sprintctl item dep remove --id {item_id} --dep-id {dep_id}"


def _activate(store, item_id, path):
    if path == "status":
        pg.set_work_item_status(store, item_id, "active")
        return
    item = pg.get_work_item(store, item_id)
    producer = outbox.open_outbox(path)
    try:
        command = _append_authority_command(
            producer, store, record_type="item.transition", aggregate_type="item",
            aggregate_uuid=item["aggregate_uuid"], basis_revision=authority.item_revision(item),
            payload={"to_status": "active"},
        )
        return authority.arbitrate_command(store, command)
    finally:
        producer.close()


@pytest.mark.parametrize("kind", ["withdraw", "reject"])
def test_abandoned_objective_refuses_every_start(store, pair, tmp_path, kind):
    objective, dependent = pair
    _close(store, objective, kind)
    resolution = {"withdraw": "withdrawn", "reject": "rejected"}[kind]
    release_digest = pg.reserve(store, dependent, actor="a", session_id="s")["release_digest"]
    before = pg.get_work_item(store, dependent)
    [edge] = pg.list_deps_blocking(store, dependent)
    removal = _removal(dependent, edge["id"])

    claim = _refused(lambda: _claim(store, A, dependent, _run(store, A), f"stopped-{kind}"))
    assert claim.code == "work-blocked" and f"#{objective} was {resolution}" in str(claim)
    assert removal in str(claim)
    with pytest.raises(pg.InvalidTransition, match=removal):
        _activate(store, dependent, "status")
    decision = _activate(store, dependent, tmp_path / "outbox.db")
    assert decision.outcome == "rejected" and decision.reason_code == "unresolved-dependencies"
    assert removal in decision.reason_detail

    public = _invoke(store, "work.public.item-v1", {"work_id": dependent}, A)["item"]
    assert public["blocked"] is True and public["blocked_by"] == [objective]
    assessed = _app(store).invoke("work.completion.assess-v1", {
        "item_id": dependent, "expected_revision": pg.get_release(store, release_digest)["item_revision"],
        "release_digest": release_digest,
    }, A)
    assert assessed["owner_facts"]["blocker_item_ids"] == [objective]
    # Refusals leave the stopped item and its edge as they were.
    assert pg.get_work_item(store, dependent) == before
    assert len(pg.list_deps_blocking(store, dependent)) == 1


def test_accepted_objective_releases_dependents(store, pair, tmp_path):
    objective, dependent = pair
    _close(store, objective, "accept")
    assert _activate(store, dependent, tmp_path / "outbox.db").outcome == "accepted"


def test_running_dependent_cannot_settle_after_the_objective_is_abandoned(store, pair):
    objective, dependent = pair
    [edge] = pg.list_deps_blocking(store, dependent)
    pg.remove_dep(store, edge["id"], dependent)
    run = _run(store, A)
    lease = _claim(store, A, dependent, run, "running-claim")["lease"]
    dep = pg.add_dep(store, objective, dependent)
    _close(store, objective, "withdraw")
    refused = _refused(lambda: _complete(store, A, lease["lease_id"], run, "late-report"))
    assert refused.code == "work-blocked"
    assert _removal(dependent, dep) in str(refused)
    assert pg.get_work_item(store, dependent)["status"] == "active"


def test_reviewer_cannot_accept_a_result_the_objective_no_longer_wants(store, pair):
    objective, sibling = pair
    creator = _context("github:400:0")
    creator.identity.authorities = frozenset({"work:task.create"})
    item = _invoke(store, "work.item.create-v1", {
        "sprint_id": pg.get_work_item(store, sibling)["sprint_id"], "track_name": "lease",
        "title": "Reviewed work", "require_review": True, "idempotency_key": f"create-{objective}-review",
    }, creator)["item"]["id"]
    run = _run(store, A)
    lease = _claim(store, A, item, run, f"review-claim-{item}")["lease"]
    report = _complete(store, A, lease["lease_id"], run, f"review-report-{item}")["report"]
    accept = {
        "item_id": item, "report_id": report["report_id"], "payload_digest": report["payload_digest"],
        "release_digest": pg.current_release(store, item)["release_digest"],
        "rationale": "Reviewed.", "idempotency_key": f"review-accept-{item}",
    }
    reviewer = _context("github:300:0")
    reviewer.identity.authorities = frozenset({"work:review.accept"})
    reviewer.identity.browser_work_review = True
    reviewer.idempotency_key = accept["idempotency_key"]

    def reviewable():
        return _invoke(store, "work.outcome.review-v1", {"item_id": item}, reviewer)["reviewable_report_id"]

    assert reviewable() == report["report_id"]
    _close(store, objective, "withdraw")
    dep = pg.add_dep(store, objective, item)
    assert reviewable() is None
    refused = _refused(lambda: _invoke(store, "work.outcome.accept-v1", accept, reviewer))
    assert refused.code == "work-blocked"
    assert _removal(item, dep) in str(refused)
    assert pg.list_decisions(store, item) == []


def test_impact_composes_from_served_reads(store, pair):
    objective, dependent = pair
    pg.add_ref(store, dependent, "doc", "docs/a.md", "assumption:a@1")
    pg.record_decision(store, dependent, "revise", actor="owner", rationale="scope")
    _close(store, objective, "withdraw")

    def read(item_id, **options):
        return impact.build_impact(
            lambda ident: _invoke(store, "work.read.item", {"item_id": ident}, A),
            lambda ident: _invoke(store, "work.read.item-decisions", {"item_id": ident}, A)["decisions"],
            item_id, **options,
        )

    report = read(objective, assumption="a")
    assert report["dependents"][0]["stopped_by"] == [objective]
    assert [row["item_id"] for row in report["assumption"]["affected_decisions"]] == [dependent]

    # The item's own stop, and one that reaches it through a blocker outside its dependents.
    sprint = pg.get_work_item(store, dependent)["sprint_id"]
    last = pg.create_work_item(store, sprint, pg.get_or_create_track(store, sprint, "lease"), "last")
    pg.add_dep(store, dependent, last)
    assert read(dependent)["item"]["stopped_by"] == [objective]
    assert read(last)["item"]["stopped_by"] == [dependent]
    unchecked = read(last, limit=0)["item"]
    assert (unchecked["stopped_by"], unchecked["unchecked_blocker_ids"]) == (None, [dependent])
