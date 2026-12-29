"""Typed owner admission and legacy compatibility, without authority transport."""

from types import SimpleNamespace

import jsonschema
import pytest

from sprintctl.application import ApplicationRejection
from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS
from tests.test_work_application import _application
from sprintctl.agent_inbox import OPERATIONS as AGENT_INBOX_OPERATIONS
#: Schema 26: run resolution facts and structured approvals.
SCHEMA26_OPERATIONS = {"work.run.resolve-v2", "work.approval.record-v1", "work.approval.get-v1"}
SCHEMA27_OPERATIONS = {"work.run.delegate-v1", "work.run.delegation-revoke-v1", "work.run.delegation-get-v1"}
SCHEMA28_OPERATIONS = {
    "work.completion.assess-v1",
    "work.request.steps-v1",
    "work.request.attention-v1", "work.request.defer-v1", "work.request.defer-clear-v1",
    "work.request.publish-v1", "work.request.get-v1", "work.request.list-v1",
    "work.request.revise-v1", "work.request.dependent-add-v1",
    "work.request.dependent-withdraw-v1", "work.request.events-v1",
    "work.request.progress-v1",
    "work.request.progress-v2", "work.request.report-performed-v1",
    "work.request.attest-v1", "work.request.decline-v1", "work.request.supersede-v1",
}


def context(*, bound=True, authority=True, key="native-key-1"):
    return SimpleNamespace(
        identity=SimpleNamespace(
            actor="native-test",
            authorities={"work:write"} if authority else set(),
            principal_id="github:1:0" if bound else None,
            workspace_id="ws-test" if bound else None,
        ),
        idempotency_key=key,
        repo_id=None,
    )


@pytest.mark.parametrize(
    "bound,authority,code",
    [
        (False, False, "authority-required"),
        (False, True, "identity-unbound"),
        (True, True, "reservation-replay-unavailable"),
    ],
)
def test_native_reserve_refuses_without_bound_owner_backend(bound, authority, code):
    with pytest.raises(ApplicationRejection) as exc:
        _application().invoke(
            "work.reservation.reserve-v1", {}, context(bound=bound, authority=authority)
        )
    assert exc.value.code == code


def test_native_reserve_contract_is_separate_and_closed():
    contracts = {entry.name: entry for entry in WORK_OPERATION_CONTRACTS}
    native = contracts["work.reservation.reserve-v1"]
    legacy = contracts["work.reservation.reserve"]
    assert native.input_schema == legacy.input_schema
    assert native.result_schema == legacy.result_schema
    assert native.required_authority == "work:write"
    assert native.execution_semantics == "write" and native.idempotency == "required"
    args = {"item_id": 1, "actor": "native-test", "session_id": "session"}
    jsonschema.validate(args, native.input_schema)
    for extra in (
        {"role": None},
        {"idempotency_key": "native-key-1"},
        {"acceptance_contract": None},
    ):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**args, **extra}, native.input_schema)
    jsonschema.validate(
        {
            "repo_id": "test",
            "reservation": {"admission_snapshot": {}, "replayed": False},
        },
        native.result_schema,
    )


def test_native_reserve_is_only_catalog_addition_with_all_legacy_bytes_preserved():
    import hashlib
    import json
    from pathlib import Path
    from sprintctl.vuoro_adapter import catalog_operation_specs

    fixture = json.loads(
        (Path(__file__).parent / "fixtures/reserve-v1-base-catalog.json").read_text()
    )
    actual = {
        entry["name"]: hashlib.sha256(
            json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        for entry in catalog_operation_specs(resource_schema_available=True)
    }
    expected = fixture["operation_sha256"]
    from sprintctl.effect_attempt import OPERATION_AUTHORITIES
    assert set(actual) - set(expected) == {
        "work.reservation.reserve-v1", "work.effect.propose-bound-v1",
        "work.evidence.entry-v1", "work.lease.parking-context-v1", "work.read.repositories", "work.read.write-scope-overlaps",
        "work.evidence.evaluate-v1", "work.evidence.evaluate-v2", "work.effect.preview-v1",
        "work.effect.acceptance-snapshot-v1", "work.effect.export-proposal-v2", "work.effect.export-proposal-v3", "work.effect.basis-v1",
        "work.effect.export-proposal-v4", "work.effect.basis-v2",
        "work.run.continuation-delta-v1", "work.lease.report-outcome-v2", "work.lease.currentness-v1",
        "work.run.register-correlated-v1", "work.run.invocation-receipt-get-v1",
        "work.item.create-v1", "work.outcome.accept-v1", "work.outcome.verify-v1",
            "work.item.create-v2", "work.item.update-v1", "work.item.comment-v1",
            "work.lease.acquire-v2", "work.lease.heartbeat-v2", "work.lease.report-outcome-v3",
        "work.project.dep.add-v1", "work.project.dep.list-v1", "work.project.dep.remove-v1",
        "work.archive.export-v1", "work.archive.restore-v1", "work.archive.restored-source-v1", "work.outcome.review-v1", "work.outcome.review-queue-v1",
    } | set(OPERATION_AUTHORITIES) | AGENT_INBOX_OPERATIONS | SCHEMA26_OPERATIONS | SCHEMA27_OPERATIONS | SCHEMA28_OPERATIONS | {"work.request.continuation-v1", "work.request.continuation-receipt-v1"} | {"work.sprint.kind"}
    assert not set(expected) - set(actual)
    # Schema 29 adds the captured basis to lease acquire, heartbeat, and read
    # results; #2596 also bounds the existing note and context arguments. All
    # other descriptors stay byte-identical to this attested release.
    # #2096 adds the optional authorities to the identity read.
    budgeted = {
        "work.identity.current",
        "work.run.predecessor-context-v1", "work.session-note.write-v1",
        "work.lease.acquire-v1", "work.lease.heartbeat-v1", "work.lease.read-v1",
        "work.read.next-work",  # optional waiting_on_other_repositories (#2215)
        "work.project.next-work-explain",  # optional summary (#2075)
    }
    preserved = set(expected) - budgeted
    assert {name: actual[name] for name in preserved} == {
        name: expected[name] for name in preserved
    }
