"""Wire calls cannot weaken Release binding or supply owner authority."""
import copy
import hashlib
import json
from pathlib import Path

import pytest

from sprintctl import effect_attempt as contract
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

REVISION = "item:11111111-1111-1111-1111-111111111111@description:v1@sha256:" + "a" * 64 + "@revise:0"
OPEN = {"intent_id": "intent_" + "1" * 26, "revision": 1,
        "canonical_intent_digest": "a" * 64, "expected_revision": REVISION,
        "release_digest": "b" * 64, "target": {"operation": "push_branch"},
        "idempotency_key": "attempt-key-1"}
REDEEM = {"attempt_id": "attempt_" + "2" * 26, "authorization_digest": "c" * 64,
          "idempotency_key": "consume-key-1"}
CALLS = [
    (contract.OPERATION_OPEN, OPEN),
    (contract.OPERATION_REDEEM, REDEEM),
    (contract.OPERATION_SEAL_UNUSED, REDEEM),
    (contract.OPERATION_REPORT, {**REDEEM, "commit_sha": "d" * 40,
                               "pr_url": "https://forge.example/fixture/repository/pulls/1"}),
    (contract.OPERATION_GET, {"attempt_id": REDEEM["attempt_id"]}),
]


@pytest.mark.parametrize("operation,args", CALLS)
def test_valid_exact_calls_do_not_mutate_caller_arguments(operation, args):
    original = copy.deepcopy(args)
    assert contract.validate_arguments(operation, args) == original
    assert args == original


@pytest.mark.parametrize("field", ["principal_id", "workspace_id", "client_id", "grant_id",
    "trusted", "dispatch_permitted", "delivery", "state", "created_at", "acceptor_principal"])
@pytest.mark.parametrize("operation,args", CALLS)
def test_identity_state_and_dispatch_authority_cannot_be_supplied(operation, args, field):
    with pytest.raises(ValueError):
        contract.validate_arguments(operation, {**args, field: "injected"})


@pytest.mark.parametrize("operation,args", CALLS)
def test_every_declared_argument_is_required(operation, args):
    for omitted in args:
        with pytest.raises(ValueError):
            contract.validate_arguments(operation, {k: v for k, v in args.items() if k != omitted})


@pytest.mark.parametrize("change", [
    {"revision": True}, {"revision": 0}, {"revision": "1"},
    {"intent_id": "intent_" + "I" * 26},
    {"canonical_intent_digest": "A" * 64}, {"release_digest": "sha256:" + "b" * 64},
    {"expected_revision": REVISION.rsplit("@revise:", 1)[0]},
    {"expected_revision": REVISION + "\n"}, {"target": []},
    {"idempotency_key": "short"}, {"idempotency_key": "key\nnewline"},
])
def test_open_cannot_weaken_basis_or_malformed_identifiers(change):
    with pytest.raises(ValueError):
        contract.validate_arguments(contract.OPERATION_OPEN, {**OPEN, **change})


@pytest.mark.parametrize("change", [{"attempt_id": "attempt_" + "2" * 26 + "\n"},
    {"authorization_digest": True}, {"authorization_digest": "c" * 63},
    {"idempotency_key": []}])
def test_redemption_requires_exact_authorization_identity(change):
    with pytest.raises(ValueError):
        contract.validate_arguments(contract.OPERATION_REDEEM, {**REDEEM, **change})


@pytest.mark.parametrize("commit,url", [("D" * 40, "https://forge.example/pulls/1"),
    (True, "https://forge.example/pulls/1"), ("d" * 40, ""),
    ("d" * 40, "https://forge.example/pulls/1\n"), ("d" * 40, "\ud800"),
    ("d" * 40, "not-a-url"), ("d" * 40, "javascript:report")])
def test_report_rejects_malformed_claims_without_claiming_independent_success(commit, url):
    with pytest.raises(ValueError):
        contract.validate_arguments(contract.OPERATION_REPORT, {**REDEEM, "commit_sha": commit, "pr_url": url})


def test_only_attempt_and_declared_preview_descriptors_are_added_to_released_catalog():
    from sprintctl.vuoro_adapter import catalog_operation_specs
    baseline = json.loads((Path(__file__).parent / "fixtures/attempt-v0170-base-catalog.json").read_text())
    actual = {r["name"]: hashlib.sha256(json.dumps(r, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
              for r in catalog_operation_specs(resource_schema_available=True)}
    from sprintctl.effect_intent import OPERATION_PREVIEW
    assert set(actual) - set(baseline["operation_sha256"]) == (
        set(contract.OPERATION_AUTHORITIES)
        | {
            OPERATION_PREVIEW, "work.evidence.evaluate-v2",
            "work.evidence.entry-v1", "work.lease.parking-context-v1", "work.read.repositories", "work.read.write-scope-overlaps",
            "work.effect.acceptance-snapshot-v1",
            "work.effect.export-proposal-v2",
            "work.effect.export-proposal-v3", "work.effect.basis-v1",
            "work.effect.export-proposal-v4", "work.effect.basis-v2",
            "work.run.continuation-delta-v1", "work.lease.report-outcome-v2", "work.lease.currentness-v1",
            "work.run.register-correlated-v1",
            "work.run.invocation-receipt-get-v1",
            "work.item.create-v1", "work.outcome.accept-v1", "work.outcome.verify-v1",
            "work.item.create-v2", "work.item.update-v1", "work.item.comment-v1",
            "work.lease.acquire-v2", "work.lease.heartbeat-v2", "work.lease.report-outcome-v3",
            "work.project.dep.add-v1", "work.project.dep.list-v1", "work.project.dep.remove-v1",
            "work.archive.export-v1", "work.archive.restore-v1", "work.archive.restored-source-v1", "work.outcome.review-v1", "work.outcome.review-queue-v1",
        }
        | AGENT_INBOX_OPERATIONS
        | SCHEMA26_OPERATIONS
        | SCHEMA27_OPERATIONS | SCHEMA28_OPERATIONS | {"work.request.continuation-v1", "work.request.continuation-receipt-v1"} | {"work.sprint.kind"}
    )
    # Schema 29 adds the captured basis to lease acquire, heartbeat, and read
    # results; #2596 also tightens these two existing payload schemas. Every
    # other descriptor remains byte-identical to the attested release.
    # #2096 adds the optional authorities to the identity read.
    budgeted = {
        "work.identity.current",
        "work.run.predecessor-context-v1", "work.session-note.write-v1",
        "work.lease.acquire-v1", "work.lease.heartbeat-v1", "work.lease.read-v1",
        "work.read.next-work",  # optional waiting_on_other_repositories (#2215)
        "work.project.next-work-explain",  # optional summary (#2075)
    }
    preserved = set(baseline["operation_sha256"]) - budgeted
    assert {k: actual[k] for k in preserved} == {
        k: baseline["operation_sha256"][k] for k in preserved
    }


def test_catalog_attempt_capability_and_outer_idempotency_are_exact():
    from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS
    operations = {c.name: c for c in WORK_OPERATION_CONTRACTS}
    for name in contract.OPERATION_AUTHORITIES:
        descriptor = operations[name]
        assert descriptor.required_authority == "work.effect.mark-applied"
        assert descriptor.idempotency == "not-allowed"
        assert descriptor.execution_semantics == ("read" if name in (contract.OPERATION_GET, contract.OPERATION_STATE) else "write")


@pytest.mark.parametrize("ttl", [0, -1, contract.MAX_TTL_SECONDS + 1, True, 1.0, "60", None])
def test_a_lifetime_outside_the_owner_bound_is_refused_not_shortened(ttl):
    with pytest.raises(ValueError, match="ttl_seconds"):
        contract.validate_arguments(contract.OPERATION_OPEN, {**OPEN, "ttl_seconds": ttl})


@pytest.mark.parametrize("ttl", [1, contract.MAX_TTL_SECONDS])
def test_a_lifetime_within_the_owner_bound_is_kept(ttl):
    assert contract.validate_arguments(contract.OPERATION_OPEN, {**OPEN, "ttl_seconds": ttl})["ttl_seconds"] == ttl


def test_only_open_takes_a_lifetime_and_its_maximum_is_published():
    from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS
    for operation, args in CALLS[1:]:
        with pytest.raises(ValueError):
            contract.validate_arguments(operation, {**args, "ttl_seconds": 60})
    schema = next(c for c in WORK_OPERATION_CONTRACTS if c.name == contract.OPERATION_OPEN).input_schema
    assert schema["properties"]["ttl_seconds"]["maximum"] == contract.MAX_TTL_SECONDS
    assert "ttl_seconds" not in schema["required"]
