"""PostgreSQL: a declared or malformed write scope never blocks an effect (agentops#2433)."""
import uuid

import jsonschema
import pytest

from sprintctl import db, effect_basis, pg, releases, reserve_intake as intake, work_archive, write_scope
from sprintctl.application import ApplicationRejection
from sprintctl.effect_verification_export import RESULT_SCHEMA_V4
from tests.pg._shared import PG_MARKS, _PG_URL, dict_row, psycopg
from tests.pg.test_effect_intent import ACCEPTOR, PROPOSER, _app, _items, _propose, _run
from tests.pg.test_native_reserve_intake import invoke, setup as carrier, sync
from tests.pg.test_owner_read_snapshots import _acceptance_snapshot
from tests.pg.test_protected_artifact_acceptance import CHECKER, accept, receipt
from tests.test_native_reserve_intake import capture, capture_as_before
from tests.test_write_scope import STORED_INVALID, _reserve_as_before

pytestmark = PG_MARKS
EXPORT_V2 = "work.effect.export-proposal-v2"
BASIS, BASIS_V2 = "work.effect.basis-v1", "work.effect.basis-v2"
EXPORT, EXPORT_V4 = "work.effect.export-proposal-v3", "work.effect.export-proposal-v4"


@pytest.fixture(autouse=True)
def snapshot_connection_factory(store):
    store.connection_factory = lambda: psycopg.connect(_PG_URL, row_factory=dict_row)


def _reserve(store, item, **kwargs):
    return pg.reserve(store, item, actor="operator", session_id=uuid.uuid4().hex, role="execution", **kwargs)


def _read(store, operation, intent):
    result = _app(store).invoke(operation, {
        "intent_id": intent["intent_id"], "intent_revision": intent["revision"]}, ACCEPTOR)
    schema = {BASIS: effect_basis.RESULT_SCHEMA, BASIS_V2: effect_basis.RESULT_SCHEMA_V2,
              EXPORT_V4: RESULT_SCHEMA_V4}.get(operation)
    if schema is not None:
        jsonschema.validate(result, schema)
    return result


def _refused(call):
    with pytest.raises(ApplicationRejection) as caught:
        call()
    return caught.value.code


def _digest_of(store, release, item):
    return releases.release_digest(pg.get_work_item(store, item)["aggregate_uuid"], release["item_revision"],
                                   release["acceptance_contract"], release["context_refs"])


@pytest.mark.parametrize("required", [False, True])
def test_a_declared_scope_goes_through_export_accept_and_basis(store, required):
    item = _items(store)[0]
    _reserve(store, item, acceptance_contract={
        "effect_verification_required": required, "write_scope": ["src/", "docs/*"]})
    intent = _propose(store, item, _run(store, PROPOSER))
    ref = None
    if required:
        ref, _, _ = receipt(store, intent, pg.current_release(store, item))
    for closed in (EXPORT_V2, EXPORT):
        assert _refused(lambda: _read(store, closed, intent)) == "proposal-export-unsupported-contract"
    exported = _read(store, EXPORT_V4, intent)
    assert exported["schema"] == "sprintctl-effect-proposal-export/v4"
    assert accept(_app(store), intent, ref)["state"] == "accepted"
    basis = _read(store, BASIS_V2, intent)
    assert basis["schema"] == "sprintctl-effect-basis/v2"
    for release in (exported["release"], basis["release"]):
        assert release["declared_write_scope"] == ["docs/*", "src"] and release["warnings"] == []
        assert _digest_of(store, release, item) == release["release_digest"]
    # The published v1 result is closed and has no place for the field.
    assert _refused(lambda: _read(store, BASIS, intent)) == "effect-basis-invalid"


def test_without_a_scope_the_new_versions_add_only_an_undeclared_scope(store):
    item = _items(store)[0]
    _reserve(store, item)
    intent = _propose(store, item, _run(store, PROPOSER))
    for old, new in ((BASIS, BASIS_V2), (EXPORT, EXPORT_V4)):
        before, after = _read(store, old, intent), _read(store, new, intent)
        assert after["release"].pop("declared_write_scope") is None
        assert after["release"].pop("warnings") == []
        assert {**after, "schema": before["schema"]} == before


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("value", STORED_INVALID)
def test_a_stored_invalid_scope_blocks_no_reader(store, tmp_path, value, required):
    item = _items(store)[0]
    pg.set_work_item_status(store, item, "active", actor="operator")
    row = _reserve_as_before(store, item, value, lambda store, item, **kwargs: _reserve(
        store, item, acceptance_contract={**kwargs["acceptance_contract"], "effect_verification_required": required}))
    digest = row["release_digest"]

    def stored():
        raw = store.conn.execute("SELECT acceptance_contract::text AS c, release_digest FROM work_release "
                                 "WHERE repo_id=%s AND release_digest=%s", (store.repo_id, digest)).fetchone()
        store.conn.rollback()
        return raw

    before = stored()
    intent = _propose(store, item, _run(store, PROPOSER))
    assert _acceptance_snapshot(store, intent)["current_release"]["effect_verification_required"] is required
    ref = None
    if required:
        assert _refused(lambda: accept(_app(store), intent)) == "effect-verification-required"
        ref, _, _ = receipt(store, intent, pg.get_release(store, digest))
    for operation in (EXPORT_V4, BASIS_V2):
        release = _read(store, operation, intent)["release"]
        assert release["acceptance_contract"]["write_scope"] == value
        assert release["declared_write_scope"] is None and release["warnings"] == [write_scope.INVALID_STORED]
        assert _digest_of(store, release, item) == digest
    assert accept(_app(store), intent, ref)["state"] == "accepted"
    served = _app(store).invoke("work.read.release", {"release_digest": digest}, CHECKER)["release"]
    assert served["warnings"] == [write_scope.INVALID_STORED]

    pg.record_decision(store, item, "accept", actor="operator", release_digest=digest)
    archive = work_archive.export_repository(store, workspace_id="ws")
    from sprintctl.work_archive_validation import validate_archive
    validate_archive(archive, expected_repo_id=store.repo_id)
    archived = next(r for r in archive["releases"] if r["release_digest"] == digest)
    assert archived["acceptance_contract"]["write_scope"] == value
    assert stored() == before

    local = db.get_connection(tmp_path / "recovered.db")
    try:
        db.init_db(local)
        db.write_recovery_snapshot(local, pg.recover_repo_snapshot(store))
        recovered = db.get_release(local, digest)
        assert recovered["acceptance_contract"]["write_scope"] == value
        assert releases.release_warnings(recovered) == [write_scope.INVALID_STORED]
    finally:
        local.close()


@pytest.mark.parametrize("value", [["../up"], ["src/", "docs"]])
def test_an_old_accepted_request_still_replays_and_confirms(store, tmp_path, pg_test_scope, value):
    store, app, ctx, binding, path, request = carrier(store, tmp_path, pg_test_scope)
    request["arguments"]["acceptance_contract"] = {"write_scope": value}
    captured = capture_as_before(path, request, binding)
    call = invoke(app, ctx)

    def lost(operation, args, key):
        result = call(operation, args, key)
        if operation == intake.OPERATION:
            raise OSError("reply lost")
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(write_scope, "normalize", lambda patterns: patterns)
        assert sync(path, binding, lost)["reserve_attempts"][0]["phase"] == "unknown"
    result = sync(path, binding, call)
    assert result["confirmed_reserve_request_ids"] == [captured["request_id"]]
    assert len(pg.list_reservations(store, request["arguments"]["item_id"])) == 1
    # The confirmation stays readable.
    assert intake.status(path)["pending_reserve_request_ids"] == []


def test_an_old_invalid_request_is_refused_and_the_next_one_confirmed(store, tmp_path, pg_test_scope):
    store, app, ctx, binding, path, request = carrier(store, tmp_path, pg_test_scope)
    old = {**request, "arguments": {**request["arguments"], "acceptance_contract": {"write_scope": "src"}}}
    first = capture_as_before(path, old, binding)
    spelled = {**request, "idempotency_key": "spelled-key",
               "arguments": {**request["arguments"], "acceptance_contract": {"write_scope": ["src/"]}}}
    second = capture_as_before(path, spelled, binding)
    third = capture(path, {**request, "idempotency_key": "unrelated-key"}, binding)
    result = sync(path, binding, invoke(app, ctx))
    assert result["reserve_attempts"][0] == {"request_id": first["request_id"], "phase": "rejected",
                                             "operation": intake.OPERATION, "code": "invalid-arguments"}
    assert result["confirmed_reserve_request_ids"] == [second["request_id"], third["request_id"]]
    assert result["pending_reserve_request_ids"] == [first["request_id"]]
    item = request["arguments"]["item_id"]
    assert [r["acceptance_contract"].get("write_scope") for r in pg.list_releases(store, item)].count("src") == 0
    assert len(pg.list_reservations(store, item)) == 2


def test_an_ordinary_refusal_still_holds_back_the_later_requests(store, tmp_path, pg_test_scope):
    store, app, ctx, binding, path, request = carrier(store, tmp_path, pg_test_scope)
    unknown = {**request, "arguments": {**request["arguments"], "item_id": 2**31 - 1}}
    first = capture(path, unknown, binding)
    second = capture(path, {**request, "idempotency_key": "later-key"}, binding)
    result = sync(path, binding, invoke(app, ctx))
    assert [(row["request_id"], row["phase"]) for row in result["reserve_attempts"]] == [
        (first["request_id"], "rejected")]
    assert result["pending_reserve_request_ids"] == [first["request_id"], second["request_id"]]
    assert pg.list_reservations(store, request["arguments"]["item_id"]) == []
