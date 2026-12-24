"""PostgreSQL half of the ADR invariants: break the owner, expect its test to fail."""
import pytest

from tests._seeded_violation import Seed, assert_detected, assert_unseeded_passes
from tests.pg._shared import PG_MARKS

pytestmark = PG_MARKS

_INGEST = "tests/pg/test_outbox.py::TestProducerOutboxIngestion::"
SEEDS = (
    Seed(2, "sprintctl.pg", (("existing = cur.fetchone()\n                if existing is not None:\n"
                              '                    if existing["record_sha256"] != item.record_sha256:',
                              "existing = None\n                if existing is not None:\n"
                              '                    if existing["record_sha256"] != item.record_sha256:'),),
         _INGEST + "test_retry_returns_original_offset_and_cursor_orders_new_records"),
    Seed(3, "sprintctl.pg", (("if origin_seq == expected:", "if True:"),),
         _INGEST + "test_gap_rejects_whole_batch_without_advancing_stream"),
    Seed(6, "sprintctl.authority", (("if envelope.basis_revision != current:", "if False:"),),
         "tests/pg/test_authority.py::TestAuthorityCommandArbitration::"
         "test_item_transition_retry_and_stale_rejection_are_durable"),
    Seed(7, "sprintctl.pg", (('raise LeaseRefused(*dead)\n            cur.execute(\n'
                              '                "UPDATE work_lease SET heartbeat_at = %s WHERE',
                              'pass\n            cur.execute(\n'
                              '                "UPDATE work_lease SET heartbeat_at = %s WHERE'),),
         "tests/pg/test_work_lease.py::TestHeartbeat::"
         "test_an_expired_lease_cannot_heartbeat_even_when_nobody_took_it"),
    Seed(8, "sprintctl.pg", (('if stored["request_digest"] != request_digest:\n                raise IdempotencyConflict(\n'
                              '                    "this idempotency_key was already used with different arguments"\n'
                              '                )\n            result = stored["result"]\n            if after_result',
                              'result = stored["result"]\n            if after_result'),),
         "tests/pg/test_effect_intent.py::TestPropose::"
         "test_the_same_key_with_other_content_is_an_idempotency_conflict"),
)


@pytest.mark.parametrize("seed", SEEDS, ids=lambda seed: f"invariant-{seed.invariant}")
def test_a_broken_invariant_is_detected(seed, tmp_path):
    assert_detected(seed, tmp_path)


def test_the_same_checks_pass_without_a_seed(tmp_path):
    assert_unseeded_passes(SEEDS, tmp_path)
