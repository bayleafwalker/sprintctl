"""Offline selection gate; no owner credentials or database required."""

import json

import pytest

from sprintctl.historical_import import prepare_manifest
from sprintctl.historical_reconciliation import reconcile_selection, verify_selection
from sprintctl.historical_source import HistoricalSourceError, prepare_index_gap
from tests.test_historical_source import INDEX, REVIEW, event, index_row, prepare, row, raw_line


def test_offline_coverage_retains_rejected_and_gap_classes():
    original = event(session="")
    raw = raw_line(original)
    rejected = prepare(original, source_row=row(raw, original, validation="empty-runtime-session"))
    gap = prepare_index_gap(
        binding=INDEX,
        review=REVIEW,
        source_row=index_row(event_id="ad:" + "E" * 26, origin_seq=3),
    )
    materials = [rejected, gap]
    basis = {
        "target_repo_id": "fixture-target",
        "target_workspace_id": "fixture-workspace",
        "import_run_id": "fixture-run",
        "import_run_principal_id": "fixture-operator",
        "importer_role": "fixture-importer",
        "source_manifest_sha256": REVIEW["manifest_sha256"],
        "mapping_revision": REVIEW["mapping_revision"],
        "importer_build_sha256": "a" * 64,
        "review_ref": "fixture-review",
        "expires_at": "2026-01-01T00:00:00.000000Z",
    }
    manifest, digest = prepare_manifest(basis=basis, materials=materials)
    args = dict(manifest=manifest, expected_manifest_sha256=digest, materials=materials)
    result = verify_selection(**args)
    assert result["selected_coverage"] == {
        "historical-rejected-current": 1,
        "index-only-gap": 1,
    }
    assert "confirmed_prefix" not in result
    assert json.loads(rejected)["original_event"]["runtime_session_id"] == ""
    assert json.loads(gap)["raw_line_available"] is False
    assert result["establishes_stream_completeness"] is False
    assert result["establishes_execution_fact"] is False
    assert result["establishes_terminal_decision"] is False
    with pytest.raises(HistoricalSourceError, match="selection mismatch"):
        verify_selection(**{**args, "materials": [gap]})
    with pytest.raises(HistoricalSourceError, match="receipt read coverage"):
        reconcile_selection(
            **args, receipts=[None], approval={
                "manifest_sha256": digest, "item_count": 2,
                "approved_at": "2025-12-31T23:00:00.000000Z",
                "expires_at": basis["expires_at"],
            },
        )
