"""evaluate-v2: the derived state of one named attempt, on real owner histories."""
from __future__ import annotations

import time
import uuid

import jsonschema
import pytest

from sprintctl import effect_attempt as contract, evidence_evaluation as e, pg
from sprintctl.application import ApplicationRejection
from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS
from tests.pg._shared import PG_MARKS
from tests.pg.test_effect_attempt import APPLIER, _app, attempts_store, prepared  # noqa: F401
from tests.pg.test_releases import _edit
from tests.pg.test_run_evidence import _validity
from tests.pg.test_effect_intent import (
    OTHER_PROPOSER, PROPOSER, SECOND_ACCEPTOR, _app as _owner_application, _context, _run,
)

pytestmark = PG_MARKS
V1, V2 = "work.evidence.evaluate-v1", "work.evidence.evaluate-v2"
SCHEMAS = {c.name: c for c in WORK_OPERATION_CONTRACTS if c.name in (V1, V2)}
UNKNOWN = ("unknown", "authorization-use-not-established", "reconcile")
UNCERTAIN = ("effect_uncertain", "authorization-used-outcome-unproven", "reconcile")
APPLIED = ("effect_applied", "independent-application-recorded", "none")


class History:
    """One accepted effect with an open authorization, proposed by PROPOSER."""

    def __init__(self, store, *, pr=False, ttl=None):
        self.store = store
        self.item, self.intent, request = prepared(store, pr=pr)
        if ttl is not None:
            request["ttl_seconds"] = ttl
        opened = _app(store).invoke(contract.OPERATION_OPEN, request, APPLIER)
        self.consume = {"attempt_id": opened["authorization"]["attempt_id"],
                        "authorization_digest": opened["authorization_digest"],
                        "idempotency_key": "consume-" + uuid.uuid4().hex}
        self.request = {
            "run_id": self.intent["run_id"], "subject": self.intent["intent_id"],
            "basis": {"item_id": self.item, "expected_revision": request["expected_revision"],
                      "release_digest": request["release_digest"]},
            "as_of": "2026-12-26T12:00:00Z", "current_input_digests": {}, "expected_tail": None,
            "attempt_id": self.consume["attempt_id"]}

    def act(self, operation, **extra):
        return _app(self.store).invoke(operation, {**self.consume, **extra}, APPLIER)

    def report(self):
        return self.act(contract.OPERATION_REPORT, commit_sha="b" * 40, pr_url="https://git.example.invalid/pulls/1",
                        idempotency_key="report-" + uuid.uuid4().hex)

    def append(self, validity):
        """Evidence with an authored success claim, which must never count as a fact."""
        entry = "evidence-" + uuid.uuid4().hex
        item = _owner_application(self.store).invoke("work.evidence.append-v1", {
            "run_id": self.request["run_id"], "item_id": entry, "kind": "test", "ref": "local:fixture",
            "digest": "sha256:" + "d" * 64, "collector": "fixture", "validity": validity,
            "claims": [{"claim_type": "observation", "subject": self.intent["intent_id"], "grant_id": None,
                        "freshness": None, "confirms": None, "detail": {"outcome": "succeeded"}}],
            "provenance": {}, "chain_seq": 0, "chain_prev_digest": None, "idempotency_key": entry}, PROPOSER)["item"]
        self.request["expected_tail"] = e.chain_tail([item])

    def applied(self, context, commit="b" * 40):
        return _owner_application(self.store).invoke("work.effect.mark-applied-v1", {
            **{k: self.intent[k] for k in ("intent_id", "revision", "canonical_intent_digest")},
            "commit_sha": commit, "pr_url": "https://git.example.invalid/pulls/1"}, context)

    def evaluate(self, context=PROPOSER, **changes):
        arguments = {**self.request, **changes}
        jsonschema.validate(arguments, SCHEMAS[V2].input_schema)
        result = _owner_application(self.store).invoke(V2, arguments, context)
        jsonschema.validate(result, SCHEMAS[V2].result_schema)
        assert result["authorizes_execution"] is False and result["authenticated_execution_facts"] == []
        assert result["reason_codes"][0] == result["effect_reason_code"]
        return result

    def state(self, **changes):
        result = self.evaluate(**changes)
        return result["effect_state"], result["effect_reason_code"], result["recommendation"]


@pytest.fixture
def history(attempts_store):  # noqa: F811
    return History(attempts_store)


def _rows(store):
    with store.conn.cursor() as cur:
        cur.execute("SELECT relname FROM pg_class WHERE relnamespace=current_schema()::regnamespace AND relkind='r' ORDER BY 1")
        tables = [r["relname"] for r in cur.fetchall()]
        rows = {}
        for table in tables:
            cur.execute(f'SELECT to_jsonb(t)::text AS row FROM "{table}" t ORDER BY 1')
            rows[table] = [r["row"] for r in cur.fetchall()]
    store.conn.rollback()
    return rows


def _refusal(call):
    with pytest.raises(ApplicationRejection) as caught:
        call()
    return caught.value.code, str(caught.value), caught.value.http_status


def test_accepted_without_a_use_record_must_be_reconciled(history):
    assert history.state() == UNKNOWN


def test_used_without_terminal_evidence_is_uncertain(history):
    history.act(contract.OPERATION_REDEEM)
    assert history.state() == UNCERTAIN


def test_sealing_does_not_prove_that_nobody_acted(history):
    history.act(contract.OPERATION_SEAL_UNUSED)
    assert history.state() == UNKNOWN


@pytest.mark.parametrize("used", [False, True])
def test_time_and_a_lapsed_reservation_change_nothing(attempts_store, used):  # noqa: F811
    history = History(attempts_store, ttl=1)
    if used:
        history.act(contract.OPERATION_REDEEM)
    before = history.state()
    with attempts_store.conn.cursor() as cur:
        cur.execute("UPDATE reservation SET state='released', released_at=now(), last_activity_at='2026-01-01Z' "
                    "WHERE repo_id=%s AND work_item_id=%s", (attempts_store.repo_id, history.item))
        assert cur.rowcount == 1
    attempts_store.conn.commit()
    time.sleep(1.2)  # the authorization itself has expired now
    assert before == (UNCERTAIN if used else UNKNOWN)
    assert history.state() == history.state(as_of="2036-01-01T00:00:00Z") == before


def test_the_appliers_own_word_resolves_nothing(attempts_store):  # noqa: F811
    history = History(attempts_store, pr=True)
    history.act(contract.OPERATION_REDEEM)
    silent = history.evaluate()
    history.report()
    reported = history.evaluate()
    # The reader is not told that a report exists.
    silent.pop("observed_at"), reported.pop("observed_at")
    assert reported == silent and reported["effect_state"] == "effect_uncertain"
    history.applied(APPLIER)
    assert history.state() == UNCERTAIN


def test_an_independent_application_record_resolves_it_and_a_late_report_does_not_undo_that(attempts_store):  # noqa: F811
    history = History(attempts_store, pr=True)
    history.append(_validity())
    history.act(contract.OPERATION_REDEEM)
    assert history.state() == UNCERTAIN
    application = history.applied(SECOND_ACCEPTOR)["intent"]["application"]
    assert history.state() == APPLIED
    history.report()
    assert history.state() == APPLIED
    kept = _app(attempts_store).invoke(contract.OPERATION_GET, {"attempt_id": history.request["attempt_id"]}, APPLIER)
    assert kept["events"][-1]["event_kind"] == "application_report_received"
    assert kept["authorization"]["principal_id"] == APPLIER.identity.principal_id
    current = pg.get_effect_intent(attempts_store, history.intent["intent_id"])
    assert current["application"] == application


def test_the_proposer_cannot_resolve_its_own_effect(history):
    history.act(contract.OPERATION_REDEEM)
    history.applied(_context(PROPOSER.identity.principal_id, {"work.effect.mark-applied"}))
    assert history.state() == UNCERTAIN


@pytest.mark.parametrize("applied", [False, True])
@pytest.mark.parametrize("lapse", ["expired-evidence", "changed-inputs", "stale-release"])
def test_what_lapses_later_reopens_the_question_but_not_the_effect(attempts_store, applied, lapse):  # noqa: F811
    history = History(attempts_store)
    history.act(contract.OPERATION_REDEEM)
    bounded = lapse == "expired-evidence"
    history.append({"basis": "bounded" if bounded else "until_inputs_change", "valid_from": "2026-12-26T00:00:00Z",
                    "valid_until": "2026-12-26T13:00:00Z" if bounded else None, "component_digests": {"input": "a"}})
    if applied:
        history.applied(SECOND_ACCEPTOR)
    expected = APPLIED if applied else UNCERTAIN
    assert history.state(current_input_digests={"input": "a"}) == expected
    changes = {"current_input_digests": {"input": "b" if lapse == "changed-inputs" else "a"}}
    if bounded:
        changes["as_of"] = "2026-12-26T14:00:00Z"
    if lapse == "stale-release":
        _edit(pg, attempts_store, history.item, "Changed after the effect")
    result = history.evaluate(**changes)
    assert (result["effect_state"], result["effect_reason_code"], result["recommendation"]) == (*expected[:2], "reconcile")
    assert result["reason_codes"][1:] == [
        "release-basis-stale" if lapse == "stale-release" else "evidence-not-currently-sufficient"]


def test_an_application_of_another_commit_resolves_nothing(history):
    history.act(contract.OPERATION_REDEEM)
    history.applied(SECOND_ACCEPTOR, commit="c" * 40)
    assert history.state() == UNCERTAIN


def test_v2_reads_only_and_v1_answers_as_before(history):
    v1 = {k: v for k, v in history.request.items() if k != "attempt_id"}
    app = _owner_application(history.store)
    first = app.invoke(V1, v1, PROPOSER)
    history.act(contract.OPERATION_REDEEM)
    before = _rows(history.store)
    second, v2 = app.invoke(V1, v1, PROPOSER), history.evaluate()
    assert _rows(history.store) == before
    first.pop("observed_at"), second.pop("observed_at")
    assert first == second and second["effect_state"] == "unknown" and second["authority_coverage"] == "unsupported"
    jsonschema.validate({**second, "observed_at": "x"}, SCHEMAS[V1].result_schema)
    # Everything v2 adds or changes, and nothing else.
    assert {k for k in v2 if k not in second or v2[k] != second[k]} == {
        "schema_version", "evaluator_revision", "attempt_id", "snapshot_digest", "authority_coverage",
        "effect_state", "effect_reason_code", "reason_codes", "observed_at"}


def test_no_attempt_fact_reaches_the_reader(attempts_store):  # noqa: F811
    history = History(attempts_store, pr=True)
    history.act(contract.OPERATION_REDEEM)
    history.report()
    facts = _app(attempts_store).invoke(contract.OPERATION_GET, {"attempt_id": history.request["attempt_id"]}, APPLIER)
    shown = str(history.evaluate())
    secret = [APPLIER.identity.principal_id, facts["authorization_digest"], facts["authorization"]["target"]["branch"],
              facts["authorization"]["target_digest"], facts["authorization"]["expires_at"], "pulls/1",
              *(event["event_digest"] for event in facts["events"]), *(event["created_at"] for event in facts["events"])]
    assert [value for value in secret if value in shown] == []
    with pytest.raises(ApplicationRejection):
        _app(attempts_store).invoke(contract.OPERATION_GET, {"attempt_id": history.request["attempt_id"]}, PROPOSER)


def test_foreign_attempts_get_the_answer_of_an_unknown_one(attempts_store):  # noqa: F811
    mine, other = History(attempts_store), History(attempts_store)
    other.act(contract.OPERATION_REDEEM)
    unknown = _refusal(lambda: mine.evaluate(attempt_id="attempt_" + "0" * 26))
    assert unknown[0] == "effect-attempt-not-found" and unknown[2] == 404
    foreign = other.request["attempt_id"]
    # The right run and attempt, but another item is evaluated.
    assert _refusal(lambda: mine.evaluate(basis=other.request["basis"])) == unknown
    # Another item's attempt; then its item too, but from a run that did not propose it.
    assert _refusal(lambda: mine.evaluate(attempt_id=foreign)) == unknown
    assert _refusal(lambda: mine.evaluate(attempt_id=foreign, basis=other.request["basis"])) == unknown
    run = _run(attempts_store, OTHER_PROPOSER)
    assert _refusal(lambda: other.evaluate(OTHER_PROPOSER, run_id=run)) == unknown
    # Also when the rest of the request is wrong: the order of checks tells nothing.
    wrong_tail = {"item_id": "x", "chain_seq": 0, "entry_digest": "sha256:" + "0" * 64}
    assert _refusal(lambda: mine.evaluate(attempt_id=foreign, expected_tail=wrong_tail)) == unknown
    assert _refusal(lambda: other.evaluate(OTHER_PROPOSER))[0] == "run-not-found"


@pytest.mark.parametrize("bad", [{"attempt_id": None}, {"attempt_id": "attempt_x"}, {"attempt_id": 3}, {"state": "redeemed"}])
def test_the_attempt_is_required_and_callers_cannot_supply_facts(history, bad):
    arguments = {**history.request, **bad}
    if bad == {"attempt_id": None}:
        arguments.pop("attempt_id")
    code, _, status = _refusal(lambda: _owner_application(history.store).invoke(V2, arguments, PROPOSER))
    assert (code, status) == ("invalid-arguments", 422)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(arguments, SCHEMAS[V2].input_schema)


@pytest.mark.parametrize("missing", ["work:read", "work:evidence"])
def test_v2_needs_the_authorities_of_v1(history, missing):
    identity = PROPOSER.identity
    context = _context(identity.principal_id, set(identity.authorities) - {missing})
    assert _refusal(lambda: history.evaluate(context))[0] == "authority-required"


def test_a_damaged_attempt_is_refused_not_interpreted(history):
    history.act(contract.OPERATION_REDEEM)
    conn = history.store.conn
    with conn.cursor() as cur:
        cur.execute("ALTER TABLE work_effect_attempt_event DISABLE TRIGGER USER")
        cur.execute("UPDATE work_effect_attempt_event SET event_digest=%s WHERE attempt_id=%s AND event_seq=1",
                    ("0" * 64, history.request["attempt_id"]))
        assert cur.rowcount == 1
        cur.execute("ALTER TABLE work_effect_attempt_event ENABLE TRIGGER USER")
    conn.commit()
    assert _refusal(history.evaluate)[0] == "effect-attempt-integrity-refused"
