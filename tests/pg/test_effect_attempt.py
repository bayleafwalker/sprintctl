"""Actual owner transactions on isolated disposable PostgreSQL schemas."""
from __future__ import annotations

import copy
import threading
import time
import uuid

import pytest
import jsonschema

from sprintctl import effect_attempt as contract, effect_attempt_pg, effect_attempt_schema, pg, pg_migrations
from sprintctl.application import ApplicationRejection
from tests.pg._shared import PG_MARKS, _PG_URL, assert_disposable_connection, dict_row, psycopg
from tests.pg.test_effect_intent import _accept, _app as _owner_application, _context, _get
from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS
from tests.pg.test_protected_artifact_acceptance import setup, receipt, accept
from tests.pg.test_releases import _edit

pytestmark = PG_MARKS
APPLIER = _context("fixture-pure-applier", {"work.effect.mark-applied"})
CONTRACTS = {c.name: c for c in WORK_OPERATION_CONTRACTS}


class ContractApplication:
    def __init__(self, store):
        self.application = _owner_application(store)

    def invoke(self, operation, arguments, context):
        jsonschema.validate(arguments, CONTRACTS[operation].input_schema)
        result = self.application.invoke(operation, arguments, context)
        jsonschema.validate(result, CONTRACTS[operation].result_schema)
        return result


def _app(store):
    return ContractApplication(store)


@pytest.fixture(scope="module")
def attempts_store(pg_test_scope, store):
    schema = "attempt_oracle_" + uuid.uuid4().hex
    conn = psycopg.connect(_PG_URL, row_factory=dict_row)
    assert_disposable_connection(conn)
    with conn.cursor() as cur:
        cur.execute(f'CREATE SCHEMA "{schema}"')
        cur.execute(f'SET search_path TO "{schema}"')
    conn.commit()

    def factory():
        sibling = psycopg.connect(_PG_URL, row_factory=dict_row)
        assert_disposable_connection(sibling)
        with sibling.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema}"')
        sibling.commit()
        return sibling

    isolated = pg.PgStore(conn, pg_test_scope("attempt-oracle"), connection_factory=factory)
    try:
        pg_migrations.migrate_schema(isolated)
        yield isolated
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SET search_path TO public")
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        conn.commit()
        conn.close()


def prepared(store, *, pr=False):
    item, reservation, intent = setup(store, required=False)
    _accept(store, intent)
    release = pg.get_release(store, reservation["release_digest"])
    target = {"operation": "open_pull_request" if pr else "push_branch",
              "branch": "custom/prefix/" + intent["intent_id"], "commit_sha": "b" * 40}
    if pr:
        target["base_branch"] = "main"
    arguments = {k: intent[k] for k in ("intent_id", "revision", "canonical_intent_digest")}
    arguments.update(expected_revision=release["item_revision"], release_digest=release["release_digest"],
                     target=target, idempotency_key="open-" + uuid.uuid4().hex)
    return item, intent, arguments


def opened(store, *, pr=False):
    item, intent, arguments = prepared(store, pr=pr)
    result = _app(store).invoke(contract.OPERATION_OPEN, arguments, APPLIER)
    consume = {"attempt_id": result["authorization"]["attempt_id"],
               "authorization_digest": result["authorization_digest"],
               "idempotency_key": "consume-" + uuid.uuid4().hex}
    return item, intent, arguments, result, consume


def current(store, consume, context=APPLIER):
    return _app(store).invoke(contract.OPERATION_GET, {"attempt_id": consume["attempt_id"]}, context)


def test_pure_applier_is_bound_without_proposer_run_and_targets_have_separate_grants(attempts_store):
    store = attempts_store
    _, intent, args, result, consume = opened(store)
    assert result["authorization"]["principal_id"] == APPLIER.identity.principal_id
    assert result["authorization"]["acceptance"] == _get(store, intent["intent_id"])["acceptance"]
    assert current(store, consume)["state"] == "accepted"
    with store.conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM run WHERE repo_id=%s AND principal_id=%s",
                    (store.repo_id, APPLIER.identity.principal_id))
        assert cur.fetchone()["n"] == 0
    store.conn.rollback()
    pr_args = {**args, "target": {**args["target"], "operation": "open_pull_request", "base_branch": "main"},
               "idempotency_key": "pr-" + uuid.uuid4().hex}
    pr = _app(store).invoke(contract.OPERATION_OPEN, pr_args, APPLIER)
    assert pr["authorization_digest"] != result["authorization_digest"]


def test_required_protected_verification_is_frozen_for_pure_applier(attempts_store):
    store = attempts_store
    item, reservation, intent = setup(store, required=True)
    release = pg.get_release(store, reservation["release_digest"])
    ref, _, _ = receipt(store, intent, release)
    accepted = accept(_owner_application(store), intent, ref)
    with store.conn.cursor() as cur:
        cur.execute("SELECT row_to_json(e) AS row FROM evidence_item e WHERE repo_id=%s ORDER BY item_id", (store.repo_id,))
        before_evidence = cur.fetchall()
    store.conn.rollback()
    arguments = {k: intent[k] for k in ("intent_id", "revision", "canonical_intent_digest")}
    arguments.update(expected_revision=release["item_revision"], release_digest=release["release_digest"],
        target={"operation": "push_branch", "branch": "verified/" + intent["intent_id"], "commit_sha": "b" * 40},
        idempotency_key="verified-open-" + uuid.uuid4().hex)
    result = _app(store).invoke(contract.OPERATION_OPEN, arguments, APPLIER)
    frozen = accepted["acceptance"]["verification"]
    assert frozen is not None and result["authorization"]["verification_binding"] == frozen
    consume = {"attempt_id": result["authorization"]["attempt_id"],
               "authorization_digest": result["authorization_digest"], "idempotency_key": "verified-redeem-" + uuid.uuid4().hex}
    assert _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)["dispatch_permitted"] is True
    assert current(store, consume)["authorization"]["verification_binding"] == frozen
    assert APPLIER.identity.authorities == {"work.effect.mark-applied"}
    assert _get(store, intent["intent_id"]) == accepted
    with store.conn.cursor() as cur:
        cur.execute("SELECT row_to_json(e) AS row FROM evidence_item e WHERE repo_id=%s ORDER BY item_id", (store.repo_id,))
        assert cur.fetchall() == before_evidence
    store.conn.rollback()


def test_lost_redemption_reply_replay_never_regrants_dispatch(attempts_store):
    store = attempts_store
    _, _, _, _, args = opened(store)
    fresh = _app(store).invoke(contract.OPERATION_REDEEM, args, APPLIER)
    assert fresh["dispatch_permitted"] is True and fresh["delivery"] == "fresh"
    replay = _app(store).invoke(contract.OPERATION_REDEEM, args, APPLIER)
    assert replay["dispatch_permitted"] is False and replay["delivery"] == "replay"
    assert replay["receipt"] == fresh["receipt"]
    with store.conn.cursor() as cur:
        cur.execute("SELECT result FROM work_idempotency_ledger WHERE repo_id=%s AND tool=%s AND idempotency_key=%s",
                    (store.repo_id, contract.OPERATION_REDEEM, args["idempotency_key"]))
        saved = cur.fetchone()["result"]
        assert "dispatch_permitted" not in saved and "delivery" not in saved
    store.conn.rollback()
    with pytest.raises(ApplicationRejection, match="already redeemed"):
        _app(store).invoke(contract.OPERATION_REDEEM, {**args, "idempotency_key": "different-" + uuid.uuid4().hex}, APPLIER)
    assert len(current(store, args)["events"]) == 2


@pytest.mark.parametrize("field,value", [("principal_id", "foreign-applier"), ("workspace_id", "foreign-workspace"),
    ("client_id", "foreign-client"), ("grant_id", "foreign-grant")])
def test_foreign_authenticated_binding_cannot_read_or_consume(attempts_store, field, value):
    store = attempts_store
    _, _, _, _, args = opened(store)
    context = copy.deepcopy(APPLIER)
    setattr(context.identity, field, value)
    for operation, arguments in ((contract.OPERATION_GET, {"attempt_id": args["attempt_id"]}),
                                 (contract.OPERATION_REDEEM, args), (contract.OPERATION_SEAL_UNUSED, args)):
        with pytest.raises(ApplicationRejection) as exc:
            _app(store).invoke(operation, arguments, context)
        assert exc.value.code == "effect-attempt-not-found" and exc.value.http_status == 404
    assert current(store, args)["state"] == "accepted"


def test_normal_work_scope_and_outer_cache_key_cannot_authorize(attempts_store):
    store = attempts_store
    _, _, args = prepared(store)
    ordinary = _context("ordinary", {"work:read", "work:write", "work:claim"})
    with pytest.raises(ApplicationRejection) as exc:
        _app(store).invoke(contract.OPERATION_OPEN, args, ordinary)
    assert exc.value.code == "authority-required"
    cached = copy.deepcopy(APPLIER)
    cached.idempotency_key = "outer-cache-key"
    with pytest.raises(ApplicationRejection, match="outer envelope"):
        _app(store).invoke(contract.OPERATION_OPEN, args, cached)


def test_current_basis_change_refuses_new_permission_but_allows_sealing_and_replay(attempts_store):
    store = attempts_store
    item, _, args, authorization, consume = opened(store)
    _edit(pg, store, item, "changed after authorization")
    with pytest.raises(ApplicationRejection) as exc:
        _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    assert exc.value.code == "effect-release-mismatch"
    sealed = _app(store).invoke(contract.OPERATION_SEAL_UNUSED, consume, APPLIER)
    assert sealed["receipt"]["event_kind"] == "attempt_closed_without_redemption"
    replay = _app(store).invoke(contract.OPERATION_OPEN, args, APPLIER)
    assert replay["authorization_digest"] == authorization["authorization_digest"] and replay["delivery"] == "replay"
    assert current(store, consume)["state"] == "sealed_unused"


def test_authenticated_report_is_immutable_and_does_not_mark_legacy_intent_applied(attempts_store):
    store = attempts_store
    item, intent, _, _, consume = opened(store, pr=True)
    _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    _edit(pg, store, item, "basis changed after possible provider invocation")
    report = {**consume, "idempotency_key": "report-" + uuid.uuid4().hex,
              "commit_sha": "b" * 40, "pr_url": "https://forge.example/fixture/repository/pulls/1"}
    result = _app(store).invoke(contract.OPERATION_REPORT, report, APPLIER)
    assert result["receipt"]["event_kind"] == "application_report_received"
    assert _get(store, intent["intent_id"])["state"] == "accepted"
    assert _app(store).invoke(contract.OPERATION_REPORT, report, APPLIER)["delivery"] == "replay"
    with pytest.raises(ApplicationRejection):
        _app(store).invoke(contract.OPERATION_REPORT, {**report, "pr_url": report["pr_url"] + "2"}, APPLIER)
    assert len(current(store, consume)["events"]) == 3


def test_redeem_seal_race_has_one_committed_consumer(attempts_store):
    store = attempts_store
    _, _, _, _, consume = opened(store)
    barrier = threading.Barrier(2)
    results, errors = [], []

    def call(operation):
        conn = store.connection_factory()
        sibling = pg.PgStore(conn, store.repo_id, connection_factory=store.connection_factory)
        try:
            app = _app(sibling)
            barrier.wait(timeout=10)
            results.append(app.invoke(operation, {**consume, "idempotency_key": "race-" + uuid.uuid4().hex}, APPLIER))
        except Exception as exc:
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=call, args=(op,)) for op in (contract.OPERATION_REDEEM, contract.OPERATION_SEAL_UNUSED)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
        assert not t.is_alive()
    assert len(results) == 1 and len(errors) == 1
    assert isinstance(errors[0], ApplicationRejection) and errors[0].code == "effect-attempt-already-consumed"
    assert len(current(store, consume)["events"]) == 2


def test_redemption_rollback_removes_state_fact_and_cached_result(attempts_store, monkeypatch):
    store = attempts_store
    _, _, _, _, consume = opened(store)
    event = effect_attempt_pg._event

    def fail_after_transition(*args, **kwargs):
        raise RuntimeError("injected before fact append")

    monkeypatch.setattr(effect_attempt_pg, "_event", fail_after_transition)
    with pytest.raises(RuntimeError, match="before fact append"):
        _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    assert current(store, consume)["state"] == "accepted"
    with store.conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM work_idempotency_ledger WHERE repo_id=%s AND tool=%s "
                    "AND idempotency_key=%s", (store.repo_id, contract.OPERATION_REDEEM, consume["idempotency_key"]))
        assert cur.fetchone()["n"] == 0
    store.conn.rollback()
    monkeypatch.setattr(effect_attempt_pg, "_event", event)
    assert _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)["dispatch_permitted"] is True
    assert len(current(store, consume)["events"]) == 2


def test_same_key_concurrent_redemption_has_one_fresh_delivery(attempts_store):
    store = attempts_store
    _, _, _, _, consume = opened(store)
    barrier = threading.Barrier(2)
    results, errors = [], []

    def call():
        conn = store.connection_factory()
        sibling = pg.PgStore(conn, store.repo_id, connection_factory=store.connection_factory)
        try:
            app = _app(sibling)
            barrier.wait(timeout=10)
            results.append(app.invoke(contract.OPERATION_REDEEM, consume, APPLIER))
        except Exception as exc:
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
        assert not t.is_alive()
    assert errors == [] and len(results) == 2
    assert sorted(r["dispatch_permitted"] for r in results) == [False, True]
    assert results[0]["receipt"] == results[1]["receipt"]
    assert len(current(store, consume)["events"]) == 2


def test_replay_after_basis_change_does_not_wait_for_item_or_attempt_locks(attempts_store):
    store = attempts_store
    item, _, _, _, consume = opened(store)
    _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    _edit(pg, store, item, "changed after committed redemption")
    blocker = store.connection_factory()
    worker = store.connection_factory()
    try:
        with blocker.cursor() as cur:
            cur.execute("SELECT id FROM work_item WHERE repo_id=%s AND id=%s FOR UPDATE", (store.repo_id, item))
            cur.execute("SELECT attempt_id FROM work_effect_attempt WHERE repo_id=%s AND attempt_id=%s FOR UPDATE",
                        (store.repo_id, consume["attempt_id"]))
        with worker.cursor() as cur:
            cur.execute("SET statement_timeout='1s'")
        worker.commit()
        sibling = pg.PgStore(worker, store.repo_id, connection_factory=store.connection_factory)
        replay = _app(sibling).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
        assert replay["delivery"] == "replay" and replay["dispatch_permitted"] is False
    finally:
        blocker.rollback()
        blocker.close()
        worker.close()


@pytest.mark.parametrize("field", ["client_id", "grant_id"])
def test_changed_grant_cannot_adopt_committed_replay_key(attempts_store, field):
    store = attempts_store
    _, _, _, _, consume = opened(store)
    _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    foreign = copy.deepcopy(APPLIER)
    setattr(foreign.identity, field, "changed-binding")
    with pytest.raises(ApplicationRejection) as exc:
        _app(store).invoke(contract.OPERATION_REDEEM, consume, foreign)
    assert exc.value.code == "idempotency-conflict"
    assert len(current(store, consume)["events"]) == 2


@pytest.mark.parametrize("assignment", ["target='{}'::jsonb", "principal_id='foreign'",
    "authorization_digest='" + "0" * 64 + "'", "expected_revision=expected_revision||'0'",
    "state='redeemed',redeemed_at=clock_timestamp()"])
def test_direct_sql_immutability_and_missing_fact_commit_refusals(attempts_store, assignment):
    store = attempts_store
    _, _, _, _, consume = opened(store)
    with pytest.raises(psycopg.errors.CheckViolation):
        with store.conn.cursor() as cur:
            cur.execute(f"UPDATE work_effect_attempt SET {assignment} WHERE repo_id=%s AND attempt_id=%s",
                        (store.repo_id, consume["attempt_id"]))
        store.conn.commit()
    store.conn.rollback()
    assert current(store, consume)["state"] == "accepted" and len(current(store, consume)["events"]) == 1


@pytest.mark.parametrize("table,operation", [("work_effect_attempt", "DELETE FROM"),
    ("work_effect_attempt_event", "DELETE FROM"), ("work_effect_attempt", "TRUNCATE"),
    ("work_effect_attempt_event", "TRUNCATE")])
def test_attempt_and_events_cannot_be_removed(attempts_store, table, operation):
    store = attempts_store
    _, _, _, _, consume = opened(store)
    with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.FeatureNotSupported)):
        with store.conn.cursor() as cur:
            cur.execute(operation + " " + table + (" CASCADE" if operation == "TRUNCATE" else ""))
        store.conn.commit()
    store.conn.rollback()
    assert current(store, consume)["state"] == "accepted"


@pytest.mark.parametrize("opening", [True, False])
def test_different_key_concurrent_authorization_or_redemption_has_measured_intent_blocker(attempts_store, opening):
    store = attempts_store
    if opening:
        _, intent, args = prepared(store)
        operation = contract.OPERATION_OPEN
    else:
        _, intent, _, _, args = opened(store)
        operation = contract.OPERATION_REDEEM
    blocker = store.connection_factory()
    monitor = store.connection_factory()
    results, errors, pids = [], [], []
    barrier = threading.Barrier(3)

    def call(n):
        conn = store.connection_factory()
        sibling = pg.PgStore(conn, store.repo_id, connection_factory=store.connection_factory)
        try:
            app = _app(sibling)
            pids.append(conn.info.backend_pid)
            context = _context("other-pure-applier", {"work.effect.mark-applied"}) if opening and n else APPLIER
            barrier.wait(timeout=10)
            results.append(app.invoke(operation, {**args, "idempotency_key": "distinct-" + uuid.uuid4().hex}, context))
        except Exception as exc:
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=call, args=(n,)) for n in range(2)]
    try:
        with blocker.cursor() as cur:
            cur.execute("SELECT intent_id FROM work_effect_intent WHERE repo_id=%s AND intent_id=%s FOR UPDATE",
                        (store.repo_id, intent["intent_id"]))
        for t in threads:
            t.start()
        barrier.wait(timeout=10)
        observed = set()
        limit = time.monotonic() + 5
        while time.monotonic() < limit and len(observed) != 2:
            with monitor.cursor() as cur:
                cur.execute("SELECT pid,pg_blocking_pids(pid) AS blockers FROM pg_stat_activity "
                            "WHERE pid=ANY(%s)", (pids,))
                graph = {r["pid"]: r["blockers"] for r in cur.fetchall()}
                # A later tuple-lock waiter can wait on the earlier waiter,
                # which itself waits on the held transaction. Measure that
                # actual blocker chain rather than assuming two direct edges.
                for pid in pids:
                    pending, seen = list(graph.get(pid, [])), set()
                    while pending:
                        blocking = pending.pop()
                        if blocking == blocker.info.backend_pid:
                            observed.add(pid)
                            break
                        if blocking not in seen:
                            seen.add(blocking)
                            pending.extend(graph.get(blocking, []))
            monitor.rollback()
            if len(observed) != 2:
                time.sleep(0.01)
        assert observed == set(pids) and len(observed) == 2
    finally:
        blocker.rollback()
        blocker.close()
        monitor.close()
        for t in threads:
            if t.ident is not None:
                t.join(timeout=15)
    assert all(not t.is_alive() for t in threads)
    assert len(results) == 1 and len(errors) == 1
    assert isinstance(errors[0], ApplicationRejection)
    assert errors[0].code == ("effect-attempt-already-authorized" if opening else "effect-attempt-already-consumed")
    if not opening:
        assert results[0]["dispatch_permitted"] is True
        assert len(current(store, args)["events"]) == 2


def test_get_snapshot_cannot_mix_old_state_with_new_history(attempts_store, monkeypatch):
    store = attempts_store
    _, _, _, _, consume = opened(store)
    entered, resume = threading.Event(), threading.Event()
    owned = effect_attempt_pg._owned
    results, errors = [], []

    def pause_after_parent_read(*args, **kwargs):
        row = owned(*args, **kwargs)
        if threading.current_thread().name == "attempt-snapshot-reader":
            entered.set()
            assert resume.wait(timeout=10)
        return row

    monkeypatch.setattr(effect_attempt_pg, "_owned", pause_after_parent_read)

    def read():
        conn = store.connection_factory()
        sibling = pg.PgStore(conn, store.repo_id, connection_factory=store.connection_factory)
        try:
            app = _app(sibling)
            with conn.cursor() as cur:
                cur.execute("SELECT 42 AS caller_transaction")
            status = conn.info.transaction_status
            results.append(app.invoke(contract.OPERATION_GET, {"attempt_id": consume["attempt_id"]}, APPLIER))
            assert conn.info.transaction_status == status
        except Exception as exc:
            errors.append(exc)
        finally:
            conn.close()

    thread = threading.Thread(target=read, name="attempt-snapshot-reader")
    thread.start()
    try:
        assert entered.wait(timeout=10)
        _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    finally:
        resume.set()
        thread.join(timeout=15)
    assert not thread.is_alive() and errors == []
    assert results[0]["state"] == "accepted" and len(results[0]["events"]) == 1
    assert current(store, consume)["state"] == "redeemed" and len(current(store, consume)["events"]) == 2


# --- expiry (vuoro#2235) ----------------------------------------------------


def _advance_clock(monkeypatch, *attempt_ids):
    """Make the owner read these authorizations as past their stored expiry."""
    real = effect_attempt_pg._expired

    def expired(cur, attempt):
        real(cur, attempt)  # the real query still has to run
        return attempt["attempt_id"] in attempt_ids

    monkeypatch.setattr(effect_attempt_pg, "_expired", expired)


def _open_with_ttl(store, ttl, *, pr=False):
    item, intent, arguments = prepared(store, pr=pr)
    arguments["ttl_seconds"] = ttl
    result = _app(store).invoke(contract.OPERATION_OPEN, arguments, APPLIER)
    return item, arguments, result, {
        "attempt_id": result["authorization"]["attempt_id"],
        "authorization_digest": result["authorization_digest"],
        "idempotency_key": "consume-" + uuid.uuid4().hex}


def _expired_events(store, item):
    with store.conn.cursor() as cur:
        cur.execute("SELECT actor, source_type, payload FROM event WHERE repo_id=%s AND work_item_id=%s "
                    "AND event_type=%s ORDER BY id", (store.repo_id, item, contract.EXPIRED_EVENT_TYPE))
        rows = cur.fetchall()
    store.conn.rollback()
    return rows


def _seconds_left(store, expires_at):
    with store.conn.cursor() as cur:
        cur.execute("SELECT extract(epoch FROM %s::timestamptz - clock_timestamp())::float AS s", (expires_at,))
        seconds = cur.fetchone()["s"]
    store.conn.rollback()
    return seconds


def test_open_applies_the_owner_maximum_and_the_digest_covers_the_expiry(attempts_store):
    store = attempts_store
    _, _, arguments, default, _ = opened(store)
    assert "ttl_seconds" not in arguments
    left = _seconds_left(store, default["authorization"]["expires_at"])
    assert contract.MAX_TTL_SECONDS - 60 < left <= contract.MAX_TTL_SECONDS
    _, arguments, short, consume = _open_with_ttl(store, 600)
    assert 540 < _seconds_left(store, short["authorization"]["expires_at"]) <= 600
    changed = {**short["authorization"], "expires_at": default["authorization"]["expires_at"]}
    assert effect_attempt_pg.digest(effect_attempt_pg.AUTHORIZATION_SCHEMA, short["authorization"]) == \
        short["authorization_digest"] != effect_attempt_pg.digest(effect_attempt_pg.AUTHORIZATION_SCHEMA, changed)
    replay = _app(store).invoke(contract.OPERATION_OPEN, arguments, APPLIER)
    assert replay["delivery"] == "replay" and replay["authorization"] == short["authorization"]
    assert current(store, consume)["authorization"] == short["authorization"]


def test_expired_redemption_is_refused_recorded_and_the_authorization_can_be_sealed(attempts_store):
    store = attempts_store
    item, _, _, consume = _open_with_ttl(store, 1)
    time.sleep(1.2)
    for _ in range(2):  # the same key gets the same refusal and is recorded once
        with pytest.raises(ApplicationRejection) as exc:
            _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
        assert (exc.value.code, exc.value.http_status) == ("effect-attempt-expired", 409)
    (event,) = _expired_events(store, item)
    assert event["actor"] == APPLIER.identity.principal_id and event["source_type"] == "system"
    assert event["payload"]["attempt_id"] == consume["attempt_id"]
    after = current(store, consume)
    assert after["state"] == "accepted" and len(after["events"]) == 1
    # Changing the basis too does not hide the reason.
    _edit(pg, store, item, "changed after expiry")
    with pytest.raises(ApplicationRejection) as exc:
        _app(store).invoke(contract.OPERATION_REDEEM,
                           {**consume, "idempotency_key": "later-" + uuid.uuid4().hex}, APPLIER)
    assert exc.value.code == "effect-attempt-expired" and len(_expired_events(store, item)) == 2
    sealed = _app(store).invoke(contract.OPERATION_SEAL_UNUSED, consume, APPLIER)
    assert sealed["receipt"]["event_kind"] == "attempt_closed_without_redemption"
    with pytest.raises(ApplicationRejection) as exc:
        _app(store).invoke(contract.OPERATION_REDEEM,
                           {**consume, "idempotency_key": "sealed-" + uuid.uuid4().hex}, APPLIER)
    assert exc.value.code == "effect-attempt-already-consumed" and len(_expired_events(store, item)) == 2


def test_a_clock_that_steps_back_cannot_redeem_without_the_basis_check(attempts_store, monkeypatch):
    store = attempts_store
    item, _, _, consume = _open_with_ttl(store, 600)
    _edit(pg, store, item, "changed, so the basis check would refuse")
    answers = [True, False]
    monkeypatch.setattr(effect_attempt_pg, "_expired", lambda cur, attempt: answers.pop(0) if answers else False)
    with pytest.raises(ApplicationRejection) as exc:
        _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    assert exc.value.code == "effect-attempt-expired"
    assert current(store, consume)["state"] == "accepted" and len(_expired_events(store, item)) == 1


def test_expired_redemption_with_another_digest_or_identity_records_nothing(attempts_store, monkeypatch):
    store = attempts_store
    item, _, _, consume = _open_with_ttl(store, 600)
    _advance_clock(monkeypatch, consume["attempt_id"])
    with pytest.raises(ApplicationRejection) as exc:
        _app(store).invoke(contract.OPERATION_REDEEM, {**consume, "authorization_digest": "0" * 64}, APPLIER)
    assert exc.value.code == "effect-attempt-digest-mismatch"
    foreign = copy.deepcopy(APPLIER)
    foreign.identity.grant_id = "foreign-grant"
    with pytest.raises(ApplicationRejection) as exc:
        _app(store).invoke(contract.OPERATION_REDEEM, consume, foreign)
    assert exc.value.code == "effect-attempt-not-found"
    assert _expired_events(store, item) == []


def test_redeemed_before_expiry_replays_and_reports_afterwards(attempts_store, monkeypatch):
    store = attempts_store
    item, _, _, consume = _open_with_ttl(store, 600, pr=True)
    fresh = _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    _advance_clock(monkeypatch, consume["attempt_id"])
    replay = _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    assert replay["receipt"] == fresh["receipt"] and replay["dispatch_permitted"] is False
    report = {**consume, "idempotency_key": "report-" + uuid.uuid4().hex,
              "commit_sha": "b" * 40, "pr_url": "https://forge.example/fixture/repository/pulls/1"}
    assert _app(store).invoke(contract.OPERATION_REPORT, report, APPLIER)["delivery"] == "fresh"
    assert _expired_events(store, item) == []


def test_interrupted_refusal_leaves_neither_event_nor_ledger_result(attempts_store, monkeypatch):
    store = attempts_store
    item, _, _, consume = _open_with_ttl(store, 600)
    _advance_clock(monkeypatch, consume["attempt_id"])
    insert = pg._insert_event

    def fail_after_insert(*args, **kwargs):
        insert(*args, **kwargs)
        raise RuntimeError("injected after the refusal event")

    monkeypatch.setattr(pg, "_insert_event", fail_after_insert)
    with pytest.raises(RuntimeError, match="after the refusal event"):
        _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    monkeypatch.setattr(pg, "_insert_event", insert)
    assert _expired_events(store, item) == []
    with pytest.raises(ApplicationRejection) as exc:
        _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    assert exc.value.code == "effect-attempt-expired" and len(_expired_events(store, item)) == 1


def test_redemption_that_waits_past_the_expiry_is_refused(attempts_store):
    store = attempts_store
    item, _, _, consume = _open_with_ttl(store, 3)
    blocker = store.connection_factory()
    outcome = []

    def redeem():
        conn = store.connection_factory()
        try:
            sibling = pg.PgStore(conn, store.repo_id, connection_factory=store.connection_factory)
            outcome.append(_app(sibling).invoke(contract.OPERATION_REDEEM, consume, APPLIER))
        except Exception as exc:
            outcome.append(exc)
        finally:
            conn.close()

    try:
        with blocker.cursor() as cur:
            cur.execute("SELECT id FROM work_item WHERE repo_id=%s AND id=%s FOR UPDATE", (store.repo_id, item))
        thread = threading.Thread(target=redeem)
        thread.start()
        # It must be waiting for the item before the expiry, or this proves nothing.
        with blocker.cursor() as cur:
            waiting = False
            while not waiting:
                cur.execute("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE pg_backend_pid()="
                            "ANY(pg_blocking_pids(pid))) AS w, clock_timestamp() < %s::timestamptz AS early",
                            (current(store, consume)["authorization"]["expires_at"],))
                row = cur.fetchone()
                waiting = row["w"]
                assert row["early"], "the redemption never waited for the item lock"
            cur.execute("SELECT pg_sleep(3.2)")
        assert outcome == []
        blocker.rollback()
        thread.join(timeout=15)
        assert not thread.is_alive()
    finally:
        blocker.close()
    (refused,) = outcome
    assert isinstance(refused, ApplicationRejection) and refused.code == "effect-attempt-expired"
    assert current(store, consume)["state"] == "accepted" and len(_expired_events(store, item)) == 1


def test_concurrent_expired_redemptions_with_one_key_record_one_refusal(attempts_store, monkeypatch):
    store = attempts_store
    item, _, _, consume = _open_with_ttl(store, 600)
    _advance_clock(monkeypatch, consume["attempt_id"])
    barrier = threading.Barrier(2)
    codes = []

    def call():
        conn = store.connection_factory()
        try:
            sibling = pg.PgStore(conn, store.repo_id, connection_factory=store.connection_factory)
            barrier.wait(timeout=10)
            _app(sibling).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
            codes.append("redeemed")
        except Exception as exc:
            codes.append(getattr(exc, "code", repr(exc)))
        finally:
            conn.close()

    threads = [threading.Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive()
    assert codes == ["effect-attempt-expired"] * 2 and len(_expired_events(store, item)) == 1


def test_authorization_stored_without_an_expiry_stays_readable_and_redeemable(attempts_store, monkeypatch):
    """What 0.35.0 stored: the same digest domain and no ``expires_at``."""
    store = attempts_store
    real = effect_attempt_pg.digest

    def before(domain, body):
        if domain == effect_attempt_pg.AUTHORIZATION_SCHEMA:
            body.pop("expires_at", None)
        return real(domain, body)

    monkeypatch.setattr(effect_attempt_pg, "digest", before)
    _, _, _, result, consume = opened(store)
    monkeypatch.setattr(effect_attempt_pg, "digest", real)
    assert "expires_at" not in result["authorization"]
    assert "expires_at" not in current(store, consume)["authorization"]
    assert _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)["dispatch_permitted"] is True
