"""Closed bound basis and preservation of the attested 0.14.2 catalog."""
import copy
import hashlib
import json
from pathlib import Path
import jsonschema
import pytest
from sprintctl.effect_causal import validate_basis
from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS, catalog_operation_specs
from tests.test_effect_intent_contract import PROPOSE_ARGS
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

BOUND = 'work.effect.propose-bound-v1'
REVISION = 'item:00000000-0000-0000-0000-000000000001@description:v0@sha256:' + 'a' * 64 + '@revise:0'
BASIS = {'expected_revision': REVISION, 'release_digest': 'a' * 64,
         'reserve_idempotency_key': 'reserve-key-1', 'commit_sha': 'b' * 40,
         'evidence_tail': {'item_id': 'tail-1', 'chain_seq': 0, 'entry_digest': 'sha256:' + 'c' * 64}}

@pytest.mark.parametrize('field,value', [
    ('expected_revision', REVISION.rsplit('@revise:', 1)[0]),
    ('release_digest', 'sha256:' + 'a' * 64),
    ('reserve_idempotency_key', 'short'), ('commit_sha', 'b' * 64),
    ('evidence_tail', {'item_id': 'tail-1', 'chain_seq': True, 'entry_digest': 'sha256:' + 'c' * 64}),
    ('evidence_tail', {'item_id': 'tail-1', 'chain_seq': 0, 'entry_digest': 'c' * 64}),
    ('evidence_tail', {'item_id': 'tail-1', 'chain_seq': 0, 'entry_digest': 'sha256:' + 'c' * 64, 'extra': 1}),
])
def test_invalid_basis_is_refused(field, value):
    with pytest.raises(ValueError): validate_basis({**BASIS, field: value})


def test_closed_basis_and_copied_tail():
    for bad in ({}, {**BASIS, 'extra': 1}, None):
        with pytest.raises(ValueError): validate_basis(bad)
    result = validate_basis(BASIS)
    result['evidence_tail']['item_id'] = 'changed'
    assert BASIS['evidence_tail']['item_id'] == 'tail-1'


def test_bound_contract_requires_all_guards_and_proposal_authority():
    contracts = {c.name: c for c in WORK_OPERATION_CONTRACTS}
    contract = contracts[BOUND]
    assert contract.required_authority == contracts['work.effect.propose-v1'].required_authority == 'work.effect.propose'
    args = {**PROPOSE_ARGS, 'causal_basis': copy.deepcopy(BASIS)}
    jsonschema.validate(args, contract.input_schema)
    for field in BASIS:
        bad = copy.deepcopy(args); del bad['causal_basis'][field]
        with pytest.raises(jsonschema.ValidationError): jsonschema.validate(bad, contract.input_schema)
    with pytest.raises(jsonschema.ValidationError): jsonschema.validate(PROPOSE_ARGS, contract.input_schema)
    with pytest.raises(jsonschema.ValidationError): jsonschema.validate(args, contracts['work.effect.propose-v1'].input_schema)


def test_only_catalog_addition_and_every_existing_descriptor_byte_preserved():
    baseline = json.loads((Path(__file__).parent / 'fixtures/bound-proposal-v0142-base-catalog.json').read_text())
    actual = {entry['name']: hashlib.sha256(json.dumps(entry, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
              for entry in catalog_operation_specs(resource_schema_available=True)}
    from sprintctl.effect_attempt import OPERATION_AUTHORITIES
    assert set(actual) - set(baseline['operation_sha256']) == {
        BOUND, "work.sprint.kind", "work.evidence.evaluate-v1", "work.evidence.evaluate-v2", "work.effect.preview-v1",
        "work.evidence.entry-v1", "work.lease.parking-context-v1", "work.read.repositories", "work.read.write-scope-overlaps",
        "work.effect.acceptance-snapshot-v1", "work.effect.export-proposal-v2", "work.effect.export-proposal-v3", "work.effect.basis-v1",
        "work.effect.export-proposal-v4", "work.effect.basis-v2",
        "work.run.continuation-delta-v1", "work.lease.report-outcome-v2", "work.lease.currentness-v1",
        "work.run.register-correlated-v1", "work.run.invocation-receipt-get-v1",
        "work.item.create-v1", "work.item.create-v2", "work.item.update-v1", "work.item.comment-v1",
        "work.lease.acquire-v2", "work.lease.heartbeat-v2", "work.lease.report-outcome-v3",
        "work.outcome.accept-v1", "work.outcome.verify-v1",
        "work.project.dep.add-v1", "work.project.dep.list-v1", "work.project.dep.remove-v1",
        "work.archive.export-v1", "work.archive.restore-v1", "work.archive.restored-source-v1", "work.outcome.review-v1", "work.outcome.review-queue-v1",
    } | set(OPERATION_AUTHORITIES) | AGENT_INBOX_OPERATIONS | SCHEMA26_OPERATIONS | SCHEMA27_OPERATIONS | SCHEMA28_OPERATIONS | {"work.request.continuation-v1", "work.request.continuation-receipt-v1"}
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
    preserved = set(baseline['operation_sha256']) - budgeted
    assert {k: actual[k] for k in preserved} == {
        k: baseline['operation_sha256'][k] for k in preserved
    }
