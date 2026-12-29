"""Guards on the published served operation surface.

The byte-exact catalog pins in ``test_vuoro_work_adapter_integration`` are
the stronger check, but that module skips itself unless httpx, vuoro_client
*and* vuoro_service are all installed, and vuoro_service has no published
wheel -- so on an ordinary checkout it never runs. That is how the catalog
pins silently drifted for two days across the claim -> reservation cutover.

This module pins the same surface at the level that always imports:
``WORK_OPERATION_CONTRACTS`` is a plain tuple in ``sprintctl.vuoro_adapter``
with no Vuoro dependency. It cannot catch a schema-shape change inside one
operation, but it does catch an operation being added, removed, or renamed,
which is what actually drifted.

Adding or removing an operation is a change to what every client sees.
Update this list in the same commit as the change, never to make a red test
pass, and update the byte pins in test_vuoro_work_adapter_integration too.
"""

from __future__ import annotations

from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS


PUBLISHED_OPERATIONS = (
        "work.agent.describe-v1",
        "work.agent.list-v1",
        "work.agent.observe-v1",
        "work.agent.register-v1",
        "work.agent.retire-v1",
        "work.approval.get-v1",
        "work.approval.record-v1",
        "work.archive.export-v1",
        "work.archive.restore-v1",
        "work.archive.restored-source-v1",
        "work.batch.apply",
        "work.completion.assess-v1",
        "work.decision.record",
        "work.effect.accept-v1",
        "work.effect.acceptance-snapshot-v1",
        "work.effect.attempt-get-v1",
        "work.effect.attempt-open-v1",
        "work.effect.attempt-redeem-v1",
        "work.effect.attempt-report-applied-v1",
        "work.effect.attempt-seal-unused-v1",
        "work.effect.basis-v1",
        "work.effect.basis-v2",
        "work.effect.export-proposal-v2",
        "work.effect.export-proposal-v3",
        "work.effect.export-proposal-v4",
        "work.effect.get-v1",
        "work.effect.list-accepted-v1",
        "work.effect.list-proposed-v1",
        "work.effect.mark-applied-v1",
        "work.effect.preview-v1",
        "work.effect.propose-bound-v1",
        "work.effect.propose-v1",
        "work.effect.reject-v1",
        "work.effect.state-v1",
        "work.event.add",
        "work.evidence.append-v1",
        "work.evidence.entry-v1",
        "work.evidence.evaluate-v1",
        "work.evidence.evaluate-v2",
        "work.evidence.ingest",
        "work.evidence.tail-v1",
        "work.handoff.record",
        "work.identity.current",
        "work.item.comment-v1",
        "work.item.create",
        "work.item.create-v1",
        "work.item.create-v2",
        "work.item.dep.add",
        "work.item.dep.remove",
        "work.item.edit",
        "work.item.note",
        "work.item.priority",
        "work.item.ref.add",
        "work.item.ref.remove",
        "work.item.update-v1",
        "work.lease.acquire-v1",
        "work.lease.acquire-v2",
        "work.lease.complete-v1",
        "work.lease.currentness-v1",
        "work.lease.heartbeat-v1",
        "work.lease.heartbeat-v2",
        "work.lease.parking-context-v1",
        "work.lease.read-v1",
        "work.lease.report-outcome-v1",
        "work.lease.report-outcome-v2",
        "work.lease.report-outcome-v3",
        "work.lifecycle.arbitrate",
        "work.maintain.check",
        "work.maintenance.prepare",
        "work.maintenance.recovery-record",
        "work.maintenance.resource.changes",
        "work.maintenance.resource.get",
        "work.maintenance.resource.prepare",
        "work.maintenance.transition",
        "work.message.cancel-v1",
        "work.message.read-v1",
        "work.message.receipt-v1",
        "work.message.send-v1",
        "work.message.status-v1",
        "work.outcome.accept-v1",
        "work.outcome.review-queue-v1",
        "work.outcome.review-v1",
        "work.outcome.verify-v1",
        "work.project.batch",
        "work.project.context",
        "work.project.dep.add-v1",
        "work.project.dep.list-v1",
        "work.project.dep.remove-v1",
        "work.project.items",
        "work.project.next-work",
        "work.project.next-work-explain",
        "work.project.sprints",
        "work.public.item-v1",
        "work.public.list-v1",
        "work.read.context",
        "work.read.context-candidates",
        "work.read.decisions",
        "work.read.events",
        "work.read.handoff",
        "work.read.item",
        "work.read.item-decisions",
        "work.read.item-projection",
        "work.read.items",
        "work.read.maintenance-capability",
        "work.read.next-work",
        "work.read.next-work-explain",
        "work.read.records",
        "work.read.release",
        "work.read.repositories",
        "work.read.reservation",
        "work.read.reservations",
        "work.read.sprint",
        "work.read.sprint-detail",
        "work.read.sprints",
        "work.read.unbound",
        "work.read.write-scope-overlaps",
        "work.request.attention-v1",
        "work.request.attest-v1",
        "work.request.continuation-receipt-v1",
        "work.request.continuation-v1",
        "work.request.decline-v1",
        "work.request.defer-clear-v1",
        "work.request.defer-v1",
        "work.request.dependent-add-v1",
        "work.request.dependent-withdraw-v1",
        "work.request.events-v1",
        "work.request.get-v1",
        "work.request.list-v1",
        "work.request.progress-v1",
        "work.request.progress-v2",
        "work.request.publish-v1",
        "work.request.report-performed-v1",
        "work.request.revise-v1",
        "work.request.steps-v1",
        "work.request.supersede-v1",
        "work.reservation.reassign",
        "work.reservation.release",
        "work.reservation.reserve",
        "work.reservation.reserve-v1",
        "work.reservation.touch",
        "work.run.continuation-delta-v1",
        "work.run.delegate-v1",
        "work.run.delegation-get-v1",
        "work.run.delegation-revoke-v1",
        "work.run.invocation-receipt-get-v1",
        "work.run.predecessor-context-v1",
        "work.run.register-correlated-v1",
        "work.run.register-v1",
        "work.run.resolve-v1",
        "work.run.resolve-v2",
        "work.session-note.write-v1",
        "work.sprint.create",
        "work.sprint.kind",
        "work.validate.item-status-mutation",
)


def test_published_operation_names_are_pinned():
    assert sorted(c.name for c in WORK_OPERATION_CONTRACTS) == list(PUBLISHED_OPERATIONS)


def test_no_retired_surface_reappears():
    """claim and pilot operations were withdrawn; they must not come back."""
    names = {c.name for c in WORK_OPERATION_CONTRACTS}
    assert not [n for n in names if n.startswith("work.claim.")]
    assert not [n for n in names if ".pilot." in n]
    assert not [n for n in names if n in {"work.read.claims", "work.read.claim"}]


def test_no_operation_schema_carries_claim_proof():
    """Reservations are credential-free: no input or result may name a proof."""
    proof = {
        "credential_ref", "proposed_credential_ref", "coordinate_credential_ref",
        "claim_token", "ownership_proof", "transient_credentials",
    }

    def names(schema):
        if isinstance(schema, dict):
            for key, value in schema.items():
                if key == "properties":
                    yield from value
                if key == "required":
                    yield from value
                yield from names(value)
        elif isinstance(schema, (list, tuple)):
            for value in schema:
                yield from names(value)

    found = {
        (contract.name, name)
        for contract in WORK_OPERATION_CONTRACTS
        for schema in (contract.input_schema, contract.result_schema)
        for name in names(schema)
        if name in proof
    }
    assert not found


def test_every_contract_name_is_unique():
    names = [c.name for c in WORK_OPERATION_CONTRACTS]
    assert len(names) == len(set(names))
