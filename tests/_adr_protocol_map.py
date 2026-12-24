"""Which contexts and tests exercise each failure case and invariant of the ADR.

Governing list: docs/plans/adr-outbox-sync-model.md, "Failure cases and
invariants". ``restated`` says what the requirement means now where a later
design replaced its wording. ``gap`` names a protocol part that is not built;
the tests then cover the refusal that stands in for it.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Row:
    requirement: str
    contexts: tuple[str, ...]
    tests: tuple[str, ...]
    restated: str | None = None
    gap: str | None = None


_INGEST = "tests/pg/test_outbox.py::TestProducerOutboxIngestion::"
_AUTHORITY = "tests/pg/test_authority.py::TestAuthorityCommandArbitration::"
_LEASE = "tests/pg/test_work_lease.py::"
_FAULT = "tests/test_authority_fault_protocol.py::"
_CORE = "tests/test_core.py::TestStatusTransitions::"

FAILURES = (
    Row("Crash before and after local outbox fsync.",
        ("outbox-fsync-boundaries", "abrupt-process-recovery"),
        ("tests/test_outbox_fsync.py::test_kernel_boundary",
         "tests/test_abrupt_process_recovery.py::test_sigkill_recovers_exact_committed_state_and_retry"),
        restated="Process death around the kernel sync call. Power loss and storage failure are not simulated."),
    Row("Producer restart with pending (unsynchronized) records.",
        ("producer-restart-sync", "outbox-producer-sequencing"),
        ("tests/pg/test_producer_restart_sync.py::test_sigkill_pending_producer_restarts_into_actual_sync",)),
    Row("Duplicate batch upload.", ("outbox-remote-ingestion",),
        (_INGEST + "test_retry_returns_original_offset_and_cursor_orders_new_records",
         _INGEST + "test_concurrent_same_stream_retry_admits_once")),
    Row("Lost server response after an accepted ingest.",
        ("outbox-remote-ingestion", "projection-fault-recovery"),
        (_INGEST + "test_lost_response_retry_does_not_advance_repository_cursor",
         "tests/test_sync.py::test_sync_recovers_after_lost_response_or_projection_apply_failure")),
    Row("Missing origin sequence (gap in a producer stream).", ("outbox-remote-ingestion",),
        (_INGEST + "test_gap_rejects_whole_batch_without_advancing_stream",)),
    Row("Cursor application crash (mid projection apply).",
        ("projection-fault-recovery", "abrupt-process-recovery"),
        ("tests/test_projection.py::test_failed_record_application_rolls_back_records_and_watermark",
         "tests/test_abrupt_process_recovery.py::test_sigkill_recovers_exact_committed_state_and_retry")),
    Row("Remote state advancing while local is offline.", ("projection-fault-recovery",),
        ("tests/test_projection.py::test_offline_catch_up_and_full_log_rebuild_converge",
         "tests/pg/test_projection_rebuild.py::test_projection_rebuild_stops_at_captured_high_water_while_remote_advances")),
    Row("Claim expiration during a partition.", ("authority-claim-partition-expiry",),
        (_FAULT + "test_sqlite_partition_reassignment_rejects_stale_reservation_touch",
         "tests/pg/test_authority.py::TestAuthorityFaultHistories::test_partition_reassignment_then_stale_touch_is_rejected",
         _LEASE + "TestHeartbeat::test_an_expired_lease_cannot_heartbeat_even_when_nobody_took_it"),
        restated="Reservations never expire; a takeover displaces them. Only the hosted work lease expires."),
    Row("Stale item-completion or sprint-close command.",
        ("authority-stale-commands", "authority-command-arbitration", "direct-status-cas"),
        (_CORE + "test_item_status_rejects_stale_revision_without_row_or_event_effect",
         _AUTHORITY + "test_item_transition_retry_and_stale_rejection_are_durable",
         "tests/pg/test_sprint_track.py::TestSprint::test_close_rejects_stale_revision_without_second_boundary_event")),
    Row("Artifact pointer unavailable remotely.",
        ("mi1-protected-artifact-binding", "result-read-packet"),
        (_FAULT + "test_sqlite_retired_capability_receipt_events_are_refused_without_event",
         _AUTHORITY + "test_retired_capability_receipt_commands_are_refused",
         "tests/pg/test_protected_artifact_acceptance.py::test_required_receipt_cannot_be_omitted"),
        restated="Sprintctl never fetches artifacts. A required receipt that is missing refuses acceptance."),
    Row("Session start without a clean end.", ("resume-handoff-read-snapshot",),
        ("tests/test_handoff_checkpoint.py::test_the_resumability_outcome_end_to_end",
         _LEASE + "TestResume::test_a_restarted_holder_whose_lease_was_taken_over_is_told_so")),
    Row("Duplicate or conflicting scribe proposals.",
        ("authority-proposal-idempotency", "s4-native-proposal-intake"),
        (_FAULT + "test_bounded_proposal_model_is_idempotent_and_rejects_conflicting_payloads",
         "tests/pg/test_effect_intent.py::TestPropose::test_the_same_key_replays_one_proposal",
         "tests/pg/test_effect_intent.py::TestPropose::test_the_same_key_with_other_content_is_an_idempotency_conflict"),
        restated="Proposals are effect intents, deduplicated by the write-tool ledger key and request digest."),
    Row("Projection schema upgrade and rebuild.",
        ("projection-rebuild-high-water", "projection-fault-recovery"),
        ("tests/test_projection.py::test_schema_v1_cache_fails_closed_until_atomic_rebuild",
         "tests/pg/test_projection_rebuild.py::test_projection_rebuild_upgrades_schema_v1_from_real_remote")),
    Row("Remote log retention or snapshot recovery.", ("projection-fault-recovery",),
        ("tests/test_projection.py::test_retained_suffix_cannot_advance_an_empty_projection",
         "tests/pg/test_projection_rebuild.py::test_projection_rebuild_retained_suffix_preserves_live_cache"),
        gap="Installing a trusted snapshot at a base offset is not implemented. A missing prefix is refused."),
)

INVARIANTS = (
    Row("No locally committed outbox record is lost across producer restart.",
        ("outbox-fsync-boundaries", "outbox-producer-sequencing"),
        ("tests/test_outbox.py::test_record_survives_restart_with_required_provenance",)),
    Row("One `(origin_stream_id, origin_seq)` is ingested at most once.", ("outbox-remote-ingestion",),
        (_INGEST + "test_retry_returns_original_offset_and_cursor_orders_new_records",)),
    Row("Sequence gaps are detected.", ("outbox-remote-ingestion", "projection-fault-recovery"),
        ("tests/test_projection.py::test_gaps_and_out_of_order_inputs_are_rejected_without_advancing_watermark",
         _INGEST + "test_gap_rejects_whole_batch_without_advancing_stream")),
    Row("The watermark never advances beyond unapplied remote events.", ("projection-fault-recovery",),
        ("tests/test_projection.py::test_failed_record_application_rolls_back_records_and_watermark",
         "tests/test_projection.py::test_offline_catch_up_and_full_log_rebuild_converge")),
    Row("Authority state changes only from remote-authored decisions.", ("authority-command-arbitration",),
        ("tests/test_authority_outbox.py::test_append_record_rejects_remote_decisions",
         _AUTHORITY + "test_decision_insert_failure_rolls_back_request_and_effect"),
        restated="Served state changes only through the owner's decision. Local SQLite is its own authority."),
    Row("Stale commands produce rejection, not mutation.",
        ("authority-stale-commands", "direct-status-cas"),
        (_CORE + "test_item_status_rejects_stale_revision_without_row_or_event_effect",
         _AUTHORITY + "test_item_transition_retry_and_stale_rejection_are_durable")),
    Row("Claims are shown as valid only while backed by an unexpired remote grant.",
        ("authority-claim-partition-expiry",),
        (_FAULT + "test_sqlite_partition_reassignment_rejects_stale_reservation_touch",
         _LEASE + "TestHeartbeat::test_an_expired_lease_cannot_heartbeat_even_when_nobody_took_it"),
        restated="An interrupted reservation stays interrupted, and an expired hosted lease cannot be renewed."),
    Row("Accepted/rejected proposal processing is idempotent.",
        ("authority-proposal-idempotency", "s4-native-proposal-intake"),
        ("tests/pg/test_effect_intent.py::TestPropose::test_the_same_key_with_other_content_is_an_idempotency_conflict",
         "tests/pg/test_native_proposal_intake.py::test_actual_commit_lost_reply_replays_current_state")),
    Row("Shadow projections remain equivalent to current authoritative state during migration.",
        ("projection-rebuild-high-water",),
        ("tests/test_projection.py::test_high_water_rebuild_replaces_cache_only_after_contiguous_capture",
         "tests/pg/test_projection_rebuild.py::test_projection_rebuild_replaces_current_cache_from_real_remote"),
        restated="The migration pilot is over. The cache equals the ingest ledger up to a captured offset."),
)
