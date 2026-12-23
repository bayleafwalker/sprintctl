import json
from pathlib import Path

from sprintctl import pg_migrations


ROOT = Path(__file__).resolve().parents[1]


def test_document_link_contract_uses_stable_identity_and_immutable_revision():
    contract = (ROOT / "docs/reference/doc-refs.md").read_text(encoding="utf-8")

    assert "doc_id: my-feature-plan" in contract
    assert "status: draft" in contract
    assert "@git:0123456789abcdef0123456789abcdef01234567" in contract
    assert "--type doc" in contract
    assert "No doc:" in contract
    assert "incomplete execution provenance" in contract


def test_claim_context_records_backend_parity_race_and_stale_proof():
    packet = json.loads(
        (ROOT / "verification/contexts/claim-handoff-backend-parity.json").read_text(encoding="utf-8")
    )

    assert packet["schema_version"] == "test-context/v1"
    assert packet["backends"] == ["sqlite", "postgres"]
    assert packet["depth"] == 2
    assert "SELECT FOR UPDATE" in packet["operations"][0]["synchronization"]
    assert packet["bounds"]["independent_connections"] == 2
    assert "old-token-cannot-mutate-after-rotated-handoff" in packet["invariants"]


def test_reservation_protocol_states_overlap_is_reported_not_enforced():
    # Whitespace-normalized: these are prose claims, so a reflow of the
    # paragraph must not read as the claim having been removed.
    protocol = " ".join(
        (ROOT / "docs/protocols/reservation-model.md").read_text(encoding="utf-8").split()
    )

    # The document must not re-acquire an exclusivity claim: the partial
    # unique index may only be named as something that was removed.
    assert "idx_reservation_active_execute partial unique index is the arbitration point" not in protocol
    assert "Neither backend arbitrates who may reserve" in protocol
    assert "removed in SQLite schema 22 and PostgreSQL schema 12" in protocol
    assert "A reservation is a detector, not a lease." in protocol
    assert "--interrupt-existing" in protocol

    # The surviving serialization and its narrower justification.
    assert "BEGIN IMMEDIATE" in protocol
    assert "pg_advisory_xact_lock" in protocol
    assert "maintenance activation gates on a *count* of active reservations" in protocol
    assert "classified as `concurrency-tested`" in protocol
    assert "general cross-operation linearizability proof" in protocol

    # Activity and staleness are heuristics owned by policy, not the model.
    assert "not a heartbeat and not proof of ownership" in protocol


def test_schema_compatibility_reference_states_the_shipped_range():
    reference = " ".join(
        (ROOT / "docs/reference/postgres-schema-compatibility.md").read_text(encoding="utf-8").split()
    )
    low, high = pg_migrations.MINIMUM_SCHEMA_VERSION, pg_migrations.MAXIMUM_SCHEMA_VERSION
    assert f"accepts remote schema versions {low} through {high}," in reference
    assert f"`MAXIMUM_SCHEMA_VERSION` is {high}" in reference


def test_remote_ingest_context_covers_retry_gap_and_cursor_protocol():
    packet = json.loads(
        (ROOT / "verification/contexts/outbox-remote-ingestion.json").read_text(encoding="utf-8")
    )

    assert packet["schema_version"] == "test-context/v1"
    assert packet["depth"] == 2
    assert packet["backends"] == ["postgres"]
    assert "same-stream-retry-after-lost-response" in [operation["name"] for operation in packet["operations"]]
    assert "sequence-gaps-are-rejected-without-partial-batch-admission" in packet["invariants"]


def test_projection_fault_context_covers_rebuild_offline_and_retention_outcomes():
    packet = json.loads(
        (ROOT / "verification/contexts/projection-fault-recovery.json").read_text(encoding="utf-8")
    )

    operations = {operation["name"] for operation in packet["operations"]}
    assert packet["schema_version"] == "test-context/v1"
    assert packet["depth"] == 2
    assert packet["backends"] == ["sqlite", "postgres"]
    assert operations == {
        "crash-mid-projection-apply",
        "rebuild-projection-schema-from-remote-log",
        "advance-remote-while-reader-is-offline",
        "detect-retention-gap-before-snapshot-recovery",
    }
    assert "retention-gap-is-rejected-before-any-record-or-watermark-advance" in packet["invariants"]
    assert "snapshot-recovery-remains-an-explicit-validated-install-boundary" in packet["invariants"]
