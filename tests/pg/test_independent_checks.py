"""PostgreSQL integration tests: work that needs checks from someone other than its worker.

A contract with ``verification_profile: identity-separated`` is settled only by
``work.outcome.verify-v1`` from another authenticated principal.
"""
from __future__ import annotations

import threading
import uuid

import pytest

from sprintctl import authority, maintain, pg, work_archive, work_archive_restore
from tests.pg._shared import PG_MARKS, _PG_URL, dict_row, psycopg
from tests.pg.test_work_lease import (
    A, B, _ACCEPT_ROUTES, _accept, _backdate, _claim, _complete, _context, _invoke, _items, _read, _refused, _run,
)

pytestmark = PG_MARKS

VERIFY = "work.outcome.verify-v1"
SEPARATED = {"verification_profile": "identity-separated", "evidence_obligations": ["tests", "workers"]}
PASSED = [{"name": "tests", "status": "passed"}, {"name": "workers", "status": "passed"}]


def _verifier(principal="github:300:0", **binding):
    context = _context(principal, **binding)
    context.identity.authorities |= {"work.outcome.verify"}
    return context


def _require(store, item, contract=SEPARATED, session="planner"):
    held = pg.reserve(store, item, actor="planner", session_id=session, role="execution",
                      acceptance_contract=contract)
    pg.release_reservation(store, held["id"], actor="planner")


def _status(store, item):
    return pg.get_work_item(store, item)["status"]


def _reported(store, worker=A, *, contract=SEPARATED, checks=PASSED, payload=None):
    """An item whose worker reported success: (item, lease, run, report)."""
    (item,) = _items(store)
    if contract is not None:
        _require(store, item, contract)
    run = _run(store, worker)
    lease = _claim(store, worker, item, run, f"claim-{uuid.uuid4().hex}")["lease"]
    report = _complete(store, worker, lease["lease_id"], run, f"report-{uuid.uuid4().hex}",
                       checks=checks, payload=payload)["report"]
    return item, lease, run, report


def _evidence(store, context, run, claims, *, validity=None):
    tail = _chain(store, run)[-1:]
    key = f"evidence-{uuid.uuid4().hex}"
    _invoke(store, "work.evidence.append-v1", {
        "run_id": run, "item_id": key, "kind": "check", "ref": "log:1", "digest": "sha256:" + "a" * 64,
        "collector": "verifier", "claims": claims, "provenance": {},
        "validity": validity or {"basis": "indefinite", "valid_from": "2026-01-01T00:00:00Z",
                                 "valid_until": None, "component_digests": {}},
        "chain_seq": tail[0]["chain_seq"] + 1 if tail else 0,
        "chain_prev_digest": pg.evidence_entry_digest(tail[0]) if tail else None,
        "idempotency_key": key,
    }, context)
    return key


def _chain(store, run):
    with store.conn.cursor() as cur:
        cur.execute("SELECT * FROM evidence_item WHERE repo_id=%s AND run_id=%s ORDER BY chain_seq",
                    (store.repo_id, run))
        rows = [pg._evidence_row(row) for row in cur.fetchall()]
    store.conn.commit()
    return rows


def _claim_about(check, report_id=None, confirms=True, claim_type="observation", **detail):
    if report_id:
        detail["report_id"] = report_id
    return {"claim_type": claim_type, "subject": check, "grant_id": None, "freshness": None,
            "confirms": confirms, "detail": detail}


def _verdict(store, report, context=None, *, names=("tests", "workers"), run=None, cite=True):
    """Arguments of a passing verdict, with the evidence it cites already recorded."""
    context = context or _verifier()
    run = run or _run(store, context)
    checks = []
    for name in names:
        check = {"name": name, "status": "passed"}
        if cite:
            check["evidence_item_id"] = _evidence(
                store, context, run, [_claim_about(name, report["report_id"])])
        checks.append(check)
    release = pg.current_release(store, report["item_id"])
    return {
        "item_id": report["item_id"], "report_id": report["report_id"],
        "payload_digest": report["payload_digest"],
        "release_digest": release["release_digest"] if release else "0" * 64, "run_id": run,
        "checks": checks, "rationale": "Ran the checks again.",
        "idempotency_key": f"verdict-{uuid.uuid4().hex}",
    }


def _verify(store, arguments, context=None):
    context = context or _verifier()
    context.idempotency_key = arguments["idempotency_key"]
    try:
        return _invoke(store, VERIFY, arguments, context)
    finally:
        context.idempotency_key = None


def _key(prefix):
    """An idempotency key of its own for each parametrized case: they share one store."""
    return f"{prefix}-{uuid.uuid4().hex}"


def _state(store, item):
    return {key: value for key, value in _read(store, item).items() if key != "evaluated_at"}


def _refusal(store, arguments, context=None):
    before = _state(store, arguments["item_id"])
    code = _refused(lambda: _verify(store, arguments, context)).code
    assert _state(store, arguments["item_id"]) == before, "a refused verdict changed the item"
    return code


def _connect():
    return psycopg.connect(_PG_URL, row_factory=dict_row)


class TestTheFinding:
    def test_a_worker_alone_settles_ordinary_work_even_when_its_payload_names_a_failed_worker(self, store):
        """The default, kept: the owner stores the payload and does not interpret it."""
        contract = {"evidence_obligations": ["tests", "workers"]}
        item, _, _, report = _reported(store, contract=contract, payload={"gaps": ["worker w2: failed"]})
        assert report["disposition"] == "settled" and _status(store, item) == "done"

    def test_a_worker_alone_cannot_settle_work_that_needs_independent_checks(self, store):
        item, _, _, report = _reported(store, payload={"gaps": ["worker w2: failed"]})
        assert report["disposition"] == "awaiting-verification"
        assert _status(store, item) == "active"


class TestVerdict:
    def test_another_principal_settles_the_exact_report(self, store, monkeypatch):
        monkeypatch.setattr(store, "connection_factory", _connect)
        item, lease, _, report = _reported(store)
        arguments = _verdict(store, report)
        result = _verify(store, arguments)
        assert result["verdict"] == "passed" and result["settled"] is True
        assert result["report"]["disposition"] == "settled"
        assert _status(store, item) == "done"
        (decision,) = pg.list_decisions(store, item)
        assert decision["actor"] == pg.SETTLEMENT_ACTOR
        assert decision["evidence_digests"] == [report["payload_digest"]]
        assert "github:100:0" in decision["rationale"] and "github:300:0" in decision["rationale"]
        assert _verify(store, arguments) == result, "a retry answers as the first call did"
        assert len(pg.list_decisions(store, item)) == 1
        events = [e for e in pg.list_events(store, pg.get_work_item(store, item)["sprint_id"])
                  if e["event_type"] == "lease.outcome-verified"]
        assert len(events) == 1
        # Not a human review, and never shown as one.
        archive = work_archive.export_repository(store, workspace_id="ws-1")
        assert archive["acceptance_receipts"] == []

    def test_a_failed_verdict_keeps_the_report_and_frees_the_work(self, store):
        item, lease, _, report = _reported(store)
        arguments = {**_verdict(store, report, names=("tests",)), "rationale": "worker w2 failed"}
        arguments["checks"].append({"name": "workers", "status": "failed"})
        result = _verify(store, arguments)
        assert (result["verdict"], result["settled"]) == ("failed", False)
        assert result["report"]["reason_code"] == "verification-failed"
        assert _status(store, item) == "active" and not pg.list_decisions(store, item)
        assert _read(store, item)["current_lease"] is None
        assert _refusal(store, _verdict(store, report)) == "verification-basis-stale"
        # A later attempt with a valid verdict still settles it.
        run = _run(store, A)
        again = _claim(store, A, item, run, "claim-again-1")["lease"]
        second = _complete(store, A, again["lease_id"], run, "report-again-1", checks=PASSED)["report"]
        assert _verify(store, _verdict(store, second))["settled"] is True

    @pytest.mark.parametrize("first", ["passed", "failed"])
    def test_a_later_failed_verdict_cannot_change_a_decided_report(self, store, first):
        _, _, _, report = _reported(store)
        arguments = _verdict(store, report)
        if first == "failed":
            arguments["checks"][0] = {"name": "tests", "status": "failed"}
        assert _verify(store, arguments)["verdict"] == first
        other = _verifier("github:400:0")
        late = _verdict(store, report, other)
        late["checks"][0] = {"name": "tests", "status": "failed"}
        assert _refusal(store, late, other) == "verification-basis-stale"

    def test_an_expected_answer_must_match_exactly(self, store):
        _, _, _, report = _reported(store)
        arguments = _verdict(store, report)
        for field, value in (("payload_digest", "0" * 64), ("release_digest", "0" * 64)):
            assert _refusal(store, {**arguments, field: value}) == "verification-basis-stale"
        other = {**arguments, "report_id": "outcome_" + "0" * 26}
        assert _refusal(store, other) == "report-not-found"

    def test_ordinary_work_takes_no_verdict(self, store):
        _, _, _, report = _reported(store, checks=[{"name": "tests", "status": "passed"}], contract=None)
        assert report["disposition"] == "settled"
        assert _refusal(store, _verdict(store, report)) == "verification-basis-stale"

    def test_open_blockers_stop_a_passing_verdict(self, store):
        item, _, _, report = _reported(store)
        (blocker,) = _items(store)
        pg.add_dep(store, blocker, item)
        assert _refusal(store, _verdict(store, report)) == "work-blocked"


class TestIndependence:
    @pytest.mark.parametrize("same", [
        "github:100:0", "github:100:7",  # a second session, and a later sign-in
    ])
    def test_the_worker_cannot_verify_itself(self, store, same):
        _, _, _, report = _reported(store)
        context = _verifier(same, client_id="another-client", grant_id="another-grant")
        assert _refusal(store, _verdict(store, report, context), context) == "independent-verifier-required"

    def test_handing_the_lease_over_does_not_make_the_first_worker_independent(self, store):
        (item,) = _items(store)
        _require(store, item)
        run_a = _run(store, A)
        first = _claim(store, A, item, run_a, "claim-first-1")["lease"]
        _backdate(store, first["lease_id"], 601)
        run_b = _run(store, B)
        second = _claim(store, B, item, run_b, "claim-second-1")["lease"]
        report = _complete(store, B, second["lease_id"], run_b, "report-second-1", checks=PASSED)["report"]
        for principal in ("github:100:0", "github:200:0"):
            context = _verifier(principal)
            assert _refusal(store, _verdict(store, report, context), context) == "independent-verifier-required"
        assert _verify(store, _verdict(store, report))["settled"] is True

    def test_the_verifier_needs_its_own_capability_run_and_workspace(self, store):
        _, _, worker_run, report = _reported(store)
        arguments = _verdict(store, report)
        assert _refusal(store, arguments, _context("github:300:0")) == "authority-required"
        assert _refusal(store, {**arguments, "run_id": worker_run}) == "run-not-found"
        elsewhere = _verifier(workspace_id="ws-2")
        foreign = _verdict(store, report, elsewhere)
        assert _refusal(store, foreign, elsewhere) == "report-not-found"

    def test_a_caller_cannot_name_its_own_identity(self, store):
        _, _, _, report = _reported(store)
        arguments = {**_verdict(store, report), "verifier_principal_id": "github:999:0"}
        assert _refusal(store, arguments, _verifier("github:100:0")) == "invalid-arguments"


class TestEvidence:
    def test_every_required_and_reported_check_must_be_covered(self, store):
        reported = PASSED + [{"name": "lint", "status": "passed"}]
        _, _, _, report = _reported(store, checks=reported)
        assert _refusal(store, _verdict(store, report, names=("tests",))) == "verification-unsatisfied"
        assert _refusal(store, _verdict(store, report)) == "verification-unsatisfied"
        assert _verify(store, _verdict(store, report, names=("tests", "workers", "lint")))["settled"]

    def test_a_check_without_evidence_does_not_count(self, store):
        _, _, _, report = _reported(store)
        assert _refusal(store, _verdict(store, report, cite=False)) == "evidence-missing"

    def test_evidence_must_be_about_this_check_and_this_report(self, store):
        _, _, _, report = _reported(store)
        _, _, _, other = _reported(store, worker=B)
        verifier = _verifier()
        run = _run(store, verifier)
        base = _verdict(store, report, verifier, run=run)
        expired = {"basis": "bounded", "valid_from": "2026-01-01T00:00:00Z",
                   "valid_until": "2026-01-02T00:00:00Z", "component_digests": {}}
        wrong = [
            _evidence(store, verifier, run, [_claim_about("tests", other["report_id"])]),
            _evidence(store, verifier, run, [_claim_about("other", report["report_id"])]),
            _evidence(store, verifier, run, [_claim_about("tests")]),
            _evidence(store, verifier, run, [_claim_about("tests", report["report_id"], None)]),
            _evidence(store, verifier, run, []),
            _evidence(store, verifier, run, [_claim_about("tests", report["report_id"])], validity=expired),
            "no-such-evidence",
        ]
        for evidence in wrong:
            checks = [{**base["checks"][0], "evidence_item_id": evidence}, base["checks"][1]]
            assert _refusal(store, {**base, "checks": checks}) == "evidence-missing", evidence
        assert _verify(store, base)["settled"] is True

    def test_evidence_recorded_before_the_report_does_not_count(self, store):
        _, _, _, report = _reported(store)
        arguments = _verdict(store, report)
        with store.conn.cursor() as cur:
            cur.execute("UPDATE evidence_item SET created_at = created_at - interval '1 day' "
                        "WHERE repo_id=%s AND run_id=%s", (store.repo_id, arguments["run_id"]))
        store.conn.commit()
        assert _refusal(store, arguments) == "evidence-missing"

    def test_the_workers_recorded_failure_contradicts_its_own_report(self, store):
        (item,) = _items(store)
        _require(store, item)
        run = _run(store, A)
        lease = _claim(store, A, item, run, "claim-contra-1")["lease"]
        _evidence(store, A, run, [_claim_about("workers", confirms=False)])
        refused = _refused(lambda: _complete(
            store, A, lease["lease_id"], run, "report-contra-1", checks=PASSED))
        assert refused.code == "evidence-contradicts-report" and "workers" in str(refused)
        assert _status(store, item) == "active"
        # Fixing it and recording that lets the same worker report again.
        _evidence(store, A, run, [_claim_about("workers")])
        report = _complete(store, A, lease["lease_id"], run, "report-contra-2", checks=PASSED)["report"]
        # A failure recorded after the report stops the verdict too.
        arguments = _verdict(store, report)
        _evidence(store, A, run, [_claim_about("workers", confirms=None, claim_type="effect_failed")])
        assert _refusal(store, arguments) == "evidence-contradicts-report"

    @pytest.mark.parametrize("how", ["before-the-lease", "new-lease", "failed-first", "new-run", "takeover"])
    def test_a_new_lease_or_run_does_not_hide_a_recorded_failure(self, store, how):
        (item,) = _items(store)
        _require(store, item)
        run, worker = _run(store, A), A
        failure = [_claim_about("workers", confirms=False)]
        if how == "before-the-lease":
            _evidence(store, A, run, failure)
        else:
            lease = _claim(store, A, item, run, f"claim-{how}-1")["lease"]
            _evidence(store, A, run, failure)
            if how == "failed-first":
                _complete(store, A, lease["lease_id"], run, f"report-{how}-1", outcome="failed", checks=[])
            _backdate(store, lease["lease_id"], 601)
        if how in ("new-run", "takeover"):
            worker = B if how == "takeover" else A
            run = _run(store, worker)
        lease = _claim(store, worker, item, run, f"claim-{how}-2")["lease"]
        refused = _refused(lambda: _complete(
            store, worker, lease["lease_id"], run, f"report-{how}-2", checks=PASSED))
        assert refused.code == "evidence-contradicts-report"
        _evidence(store, worker, run, [_claim_about("workers")])
        report = _complete(store, worker, lease["lease_id"], run, f"report-{how}-3", checks=PASSED)["report"]
        assert _verify(store, _verdict(store, report))["settled"] is True

    def test_a_claim_that_names_another_item_does_not_count(self, store):
        item, other = _items(store, 2)
        _require(store, item)
        run = _run(store, A)
        lease = _claim(store, A, item, run, "claim-shared-1")["lease"]
        _evidence(store, A, run, [_claim_about("tests", confirms=False, item_id=item)])
        _evidence(store, A, run, [_claim_about("tests", item_id=other)])
        assert _refused(lambda: _complete(
            store, A, lease["lease_id"], run, "report-shared-1", checks=PASSED,
        )).code == "evidence-contradicts-report"
        _evidence(store, A, run, [_claim_about("tests", item_id=item)])
        _evidence(store, A, run, [_claim_about("tests", confirms=False, item_id=other)])
        assert _complete(store, A, lease["lease_id"], run, "report-shared-2",
                         checks=PASSED)["report"]["disposition"] == "awaiting-verification"

    @pytest.mark.parametrize("item_id", ["the item as text", None, "evidence-1"])
    def test_an_item_id_that_is_no_integer_drops_a_pass_but_never_a_failure(self, store, item_id):
        (item,) = _items(store)
        _require(store, item)
        run = _run(store, A)
        lease = _claim(store, A, item, run, _key("claim-odd-1"))["lease"]
        named = {"item_id": str(item) if item_id == "the item as text" else item_id}
        _evidence(store, A, run, [_claim_about("workers", confirms=False, **named)])
        _evidence(store, A, run, [_claim_about("workers", **named)])
        assert _refused(lambda: _complete(
            store, A, lease["lease_id"], run, _key("report-odd-1"), checks=PASSED,
        )).code == "evidence-contradicts-report"
        _evidence(store, A, run, [_claim_about("workers")])
        assert _complete(store, A, lease["lease_id"], run, _key("report-odd-2"), checks=PASSED)["report"]

    @pytest.mark.parametrize("same_run", [True, False])
    @pytest.mark.parametrize("named", [True, False])
    def test_carrying_the_item_over_does_not_hide_a_recorded_failure(self, store, same_run, named):
        (item,) = _items(store)
        _require(store, item)
        run = _run(store, A)
        _claim(store, A, item, run, _key("claim-carried-1"))
        about = {"item_id": item} if named else {}
        _evidence(store, A, run, [_claim_about("workers", confirms=False, **about)])
        target = pg.create_sprint(store, f"Next {uuid.uuid4().hex}", "Goal", "2026-01-01", "2026-12-31", "active")
        (copy,) = maintain.carryover(store, pg.get_work_item(store, item)["sprint_id"], target, _m=pg)
        worker = A if same_run else B
        later = run if same_run else _run(store, worker)
        lease = _claim(store, worker, copy["id"], later, _key("claim-carried-2"))["lease"]
        assert _refused(lambda: _complete(
            store, worker, lease["lease_id"], later, _key("report-carried-1"), checks=PASSED,
        )).code == "evidence-contradicts-report"
        _evidence(store, worker, later, [_claim_about("workers", item_id=copy["id"])])
        report = _complete(store, worker, lease["lease_id"], later, _key("report-carried-2"), checks=PASSED)["report"]
        former = _verifier("github:100:0")
        assert _refusal(store, _verdict(store, report, former), former) == "independent-verifier-required"
        assert _verify(store, _verdict(store, report))["settled"] is True

    def test_a_denial_that_nobody_clears_ends_with_a_failed_verdict(self, store):
        item, _, _, report = _reported(store)
        denier = _verifier("github:400:0")
        _evidence(store, denier, _run(store, denier), [_claim_about("tests", report["report_id"], False)])
        assert _refusal(store, _verdict(store, report)) == "evidence-contradicts-report"
        arguments = _verdict(store, report, cite=False)
        arguments["checks"][0]["status"] = "failed"
        assert _verify(store, arguments)["verdict"] == "failed"
        run = _run(store, A)
        lease = _claim(store, A, item, run, "claim-denied-1")["lease"]
        second = _complete(store, A, lease["lease_id"], run, "report-denied-1", checks=PASSED)["report"]
        assert _verify(store, _verdict(store, second))["settled"] is True

    @pytest.mark.parametrize("principal", ["github:300:0", "github:400:0"])
    def test_a_failure_recorded_for_the_report_in_another_run_stops_the_verdict(self, store, principal):
        _, _, _, report = _reported(store)
        arguments = _verdict(store, report)
        denier = _verifier(principal)
        run = _run(store, denier)
        _evidence(store, denier, run, [_claim_about("tests", report["report_id"], False)])
        assert _refusal(store, arguments) == "evidence-contradicts-report"
        _evidence(store, denier, run, [_claim_about("tests", report["report_id"])])
        assert _verify(store, arguments)["settled"] is True

    def test_the_verifiers_own_later_failure_stops_its_verdict(self, store):
        _, _, _, report = _reported(store)
        verifier = _verifier()
        arguments = _verdict(store, report, verifier)
        _evidence(store, verifier, arguments["run_id"], [_claim_about("tests", report["report_id"], False)])
        assert _refusal(store, arguments, verifier) == "evidence-contradicts-report"


class TestNoWayAround:
    @pytest.mark.parametrize("route", _ACCEPT_ROUTES)
    def test_no_accept_route_closes_the_work(self, store, tmp_path, route, monkeypatch):
        item, _, _, report = _reported(store)
        answers = []
        arbitrate = authority.arbitrate_command

        def recorded(*args, **kwargs):
            answers.append(arbitrate(*args, **kwargs))
            return answers[-1]

        monkeypatch.setattr(authority, "arbitrate_command", recorded)
        with pytest.raises(Exception) as refused:  # routes refuse in their own ways
            _accept(store, tmp_path, item, route, "actor-github:100:0")
        store.conn.rollback()
        if route.startswith("outbox"):  # an outbox command is answered with a decision, not an error
            assert answers[0].accepted is False and "independent checks" in repr(answers[0])
        else:
            assert "independent checks" in str(refused.value)
        assert _status(store, item) == "active" and not pg.list_decisions(store, item)
        assert _verify(store, _verdict(store, report))["settled"] is True

    def test_a_plain_accept_is_refused_and_the_other_decisions_still_work(self, store):
        item, _, _, report = _reported(store)
        with pytest.raises(pg.InvalidTransition, match="independent"):
            pg.record_decision(store, item, "accept", actor="worker")
        assert _status(store, item) == "active"
        pg.record_decision(store, item, "withdraw", actor="operator", rationale="not needed")
        assert pg.get_work_item(store, item)["resolution"] == "withdrawn"

    def test_a_weaker_contract_or_a_revise_does_not_drop_the_requirement(self, store):
        (item,) = _items(store)
        _require(store, item)
        _require(store, item, {"verification_profile": "self-reported"}, session="weaker-1")
        pg.record_decision(store, item, "revise", actor="worker", rationale="new scope")
        _require(store, item, {"verification_profile": "self-reported"}, session="weaker-2")
        run = _run(store, A)
        lease = _claim(store, A, item, run, "claim-revised-1")["lease"]
        assert "verifier-identity" in lease["verification"]["requirements"]
        report = _complete(store, A, lease["lease_id"], run, "report-revised-1", checks=PASSED)["report"]
        assert report["disposition"] == "awaiting-verification"
        with pytest.raises(pg.InvalidTransition, match="independent"):
            pg.record_decision(store, item, "accept", actor="worker")

    def test_a_requirement_added_during_the_work_stops_settlement(self, store):
        (item,) = _items(store)
        run = _run(store, A)
        lease = _claim(store, A, item, run, "claim-midway-1")["lease"]
        _require(store, item)
        refused = _refused(lambda: _complete(
            store, A, lease["lease_id"], run, "report-midway-1", checks=PASSED))
        assert refused.code == "lease-basis-stale" and _status(store, item) == "active"

    def test_carrying_the_item_over_keeps_the_requirement(self, store):
        (item,) = _items(store)
        _require(store, item)
        source = pg.get_work_item(store, item)["sprint_id"]
        target = pg.create_sprint(store, "Next", "Goal", "2026-01-01", "2026-12-31", "active")
        (copied,) = maintain.carryover(store, source, target, _m=pg)
        copy = copied["id"]
        with pytest.raises(pg.InvalidTransition, match="independent"):
            pg.record_decision(store, copy, "accept", actor="worker")
        with store.conn.cursor() as cur:
            config = pg.verification_config(cur, store, copy)
        assert "verifier-identity" in config["requirements"]
        assert config["required_checks"] == ["tests", "workers"]

    def test_a_human_review_and_independent_checks_together_cannot_be_leased(self, store):
        """No operation can satisfy both, so the work is refused before it starts."""
        (item,) = _items(store)
        _require(store, item)
        _require(store, item, {"verification_profile": "human-authorized",
                               "review_protocol": "browser-outcome-v1"}, session="human")
        run = _run(store, A)
        refused = _refused(lambda: _claim(store, A, item, run, "claim-both-1"))
        assert refused.code == "verification-unsupported"


class TestRaces:
    def test_two_verdicts_race_and_one_wins(self, store):
        item, _, _, report = _reported(store)
        verdicts = []
        for principal in ("github:300:0", "github:400:0"):
            context = _verifier(principal)
            verdicts.append((_verdict(store, report, context), context))
        verdicts[1][0]["checks"][0]["status"] = "failed"
        barrier, answers = threading.Barrier(2), []

        def call(arguments, context):
            with _connect() as conn:
                mine = pg.PgStore(conn, store.repo_id, remote_schema_version=store.remote_schema_version)
                barrier.wait()
                try:
                    answers.append(_verify(mine, arguments, context)["verdict"])
                except Exception as exc:  # noqa: BLE001 - the losing answer is asserted below
                    answers.append(getattr(exc, "code", repr(exc)))

        threads = [threading.Thread(target=call, args=verdict) for verdict in verdicts]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        store.conn.rollback()
        assert "verification-basis-stale" in answers and len(answers) == 2
        winner = next(answer for answer in answers if answer != "verification-basis-stale")
        assert _status(store, item) == {"passed": "done", "failed": "active"}[winner]
        assert len(pg.list_decisions(store, item)) == (winner == "passed")

    def test_a_crash_before_the_commit_leaves_no_trace(self, store, monkeypatch):
        item, _, _, report = _reported(store)
        arguments = _verdict(store, report)
        real = pg._lease_event

        def crash(store_, item_, event_type, *rest):
            real(store_, item_, event_type, *rest)
            if event_type == "lease.outcome-verified":
                raise RuntimeError("killed")

        monkeypatch.setattr(pg, "_lease_event", crash)
        with pytest.raises(RuntimeError, match="killed"):
            _verify(store, arguments)
        monkeypatch.undo()
        assert _status(store, item) == "active" and not pg.list_decisions(store, item)
        assert _read(store, item)["outcome_reports"][0]["disposition"] == "awaiting-verification"
        assert _verify(store, arguments)["settled"] is True


def test_a_restored_archive_keeps_the_requirement(store, pg_test_scope, monkeypatch):
    monkeypatch.setattr(store, "connection_factory", _connect)
    (item,) = _items(store)
    _require(store, item)
    pg.record_decision(store, item, "revise", actor="worker", rationale="new scope")
    archive = work_archive.export_repository(store, workspace_id="ws-1")
    destination = pg_test_scope("restored-independent")
    with _connect() as conn:
        restored = pg.PgStore(conn, destination, remote_schema_version=38, connection_factory=_connect)
        copy = work_archive_restore.restore_repository(
            restored, {**archive, "repo_id": destination}, workspace_id="ws-2", actor="admin",
        )["item_ids"][str(item)]
        with pytest.raises(pg.InvalidTransition, match="independent"):
            pg.record_decision(restored, copy, "accept", actor="worker")
