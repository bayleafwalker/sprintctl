"""The outbox/sync ADR's failure cases and invariants all have runnable checks."""
from __future__ import annotations

import ast
from functools import cache
import json
from pathlib import Path
import re

import pytest

from tests._adr_protocol_map import FAILURES, INVARIANTS
from tests._seeded_violation import ROOT, Seed, assert_detected, assert_unseeded_passes

CONTEXTS = ROOT / "verification/contexts"
ANCHOR = re.compile(r"((?:sprintctl|tests|verification|scripts|docs)/[\w./-]+\.\w+)(?:::?(.+))?")

_OUTBOX, _PROJECTION = "sprintctl.outbox", "sprintctl.projection"
SEEDS = (
    Seed(1, _OUTBOX, (("(origin_seq + 1,),\n        )\n        conn.commit()",
                       "(origin_seq + 1,),\n        )\n        conn.rollback()"),),
         "tests/test_outbox.py::test_record_survives_restart_with_required_provenance"),
    Seed(3, _PROJECTION, (("if record.ingest_offset != expected:", "if False:"),),
         "tests/test_projection.py::test_gaps_and_out_of_order_inputs_are_rejected_without_advancing_watermark"),
    Seed(4, _PROJECTION, (("new_offset = expected - 1", "new_offset = expected"),),
         "tests/test_projection.py::test_offline_catch_up_and_full_log_rebuild_converge"),
    Seed(4, _PROJECTION, (("        conn.commit()\n    except Exception:\n        conn.rollback()\n        raise\n"
                           "    return get_watermark(conn)",
                           "        conn.commit()\n    except Exception:\n        conn.commit()\n        raise\n"
                           "    return get_watermark(conn)"),),
         "tests/test_projection.py::test_failed_record_application_rolls_back_records_and_watermark"),
    Seed(5, _OUTBOX, (("if record.record_class is contracts.RecordClass.REMOTE_DECISION:", "if False:"),
                      ("if classified != record_class or record_class not in _PRODUCER_RECORD_CLASSES:", "if False:")),
         "tests/test_authority_outbox.py::test_append_record_rejects_remote_decisions"),
    Seed(6, "sprintctl.workitemcore",
         (('expected_revision != current_revision:\n        raise StatusConflict(\n'
           '            f"Item #{item_id} status revision mismatch: "\n'
           '            f"expected {expected_revision}, current {current_revision}"\n        )\n'
           '    if new_status not in transitions[current]:',
           'False:\n        pass\n    if new_status not in transitions[current]:'),),
         "tests/test_core.py::TestStatusTransitions::"
         "test_item_status_rejects_stale_revision_without_row_or_event_effect"),
    Seed(7, "sprintctl.reservationcore",
         (("    if row['state'] != 'active':\n        raise ValueError(f\"Reservation #{ident} is {row['state']}\")\n",
           ""),),
         "tests/test_authority_fault_protocol.py::"
         "test_sqlite_partition_reassignment_rejects_stale_reservation_touch"),
    Seed(9, _PROJECTION, (("while watermark.ingest_offset < captured_high_water:", "while False:"),
                          ("if watermark.ingest_offset != captured_high_water:", "if False:")),
         "tests/test_projection.py::test_high_water_rebuild_replaces_cache_only_after_contiguous_capture"),
)


@cache
def _symbols(path: Path) -> frozenset[str]:
    found: set[str] = set()

    def walk(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                found.add(prefix + child.name)
                walk(child, f"{prefix}{child.name}::")
            elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                found.update(prefix + target.id for target in targets if isinstance(target, ast.Name))

    walk(ast.parse(path.read_text(encoding="utf-8")), "")
    return frozenset(found)


def _broken(anchor: str) -> bool:
    match = ANCHOR.fullmatch(anchor)
    if match is None:  # a prose anchor, or a path in another repository
        return False
    path, symbol = ROOT / match[1], match[2]
    if not path.exists():
        return True
    if symbol is None or path.suffix != ".py":
        return False
    name = re.sub(r"(?<!:):(?!:)|\.", "::", symbol.split("[")[0])
    return name not in _symbols(path)


def _adr_list(heading: str) -> list[str]:
    text = (ROOT / "docs/plans/adr-outbox-sync-model.md").read_text(encoding="utf-8")
    block = text.split(heading, 1)[1]
    items = re.findall(r"^\d+\. (.+(?:\n {3}.+)*)", re.split(r"\n\n(?!\d+\. )", block.lstrip(), maxsplit=1)[0], re.M)
    return [" ".join(item.split()) for item in items]


def test_every_adr_requirement_has_a_context_and_tests_that_exist():
    assert _adr_list("deferred, a formal-model or verification-context backlog item.") == [
        row.requirement for row in FAILURES
    ]
    assert _adr_list("Required invariants:") == [row.requirement for row in INVARIANTS]
    for row in FAILURES + INVARIANTS:
        assert row.contexts and row.tests, row.requirement
        assert [name for name in row.contexts if not (CONTEXTS / f"{name}.json").is_file()] == []
        assert [test for test in row.tests if _broken(test)] == []


def test_every_context_anchor_resolves():
    broken = [
        f"{path.name}: {anchor}"
        for path in sorted(CONTEXTS.glob("*.json"))
        for anchor in json.loads(path.read_text(encoding="utf-8"))["implementation_anchors"]
        if _broken(anchor)
    ]
    assert not broken, "verification contexts point at code that is gone:\n" + "\n".join(broken)


@pytest.mark.parametrize("seed", SEEDS, ids=lambda seed: f"invariant-{seed.invariant}-{seed.module.split('.')[1]}")
def test_a_broken_invariant_is_detected(seed, tmp_path):
    assert_detected(seed, tmp_path)


def test_the_same_checks_pass_without_a_seed(tmp_path):
    assert_unseeded_passes(SEEDS, tmp_path)
