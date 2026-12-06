"""Offline verification of an independently reviewed historical import selection.

No connection, role activation, write, or authority derivation. The caller
supplies trusted manifest digest and complete ordinal-indexed owner receipt
reads, including explicit nulls. A failed read is not a null receipt.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from .historical_import import prepare_manifest
from .historical_source import _canonical, _fields, _hash, _need, _sha

_AUTHORITY = {
    "establishes_execution_fact",
    "establishes_terminal_decision",
    "establishes_stream_completeness",
}
_RECEIPT_FIELDS = _AUTHORITY | {
    "schema_version", "manifest_sha256", "ordinal", "content_digest",
    "item_id", "chain_seq", "entry_digest", "recorded_at",
}


def _verify_selection(
    manifest: bytes, expected_manifest_sha256: str, materials: Sequence[bytes]
) -> tuple[dict, list[str]]:
    """Internal canonical review-basis and coverage check."""
    _need(
        type(manifest) is bytes and len(manifest) <= 32 * 1024 * 1024
        and _hash(expected_manifest_sha256)
        and _sha(manifest) == expected_manifest_sha256,
        "reviewed manifest digest mismatch",
    )
    # Reconstruct using the canonical owner preparation rather than accepting
    # a plausible ordinal list from an independently altered local bundle.
    try:
        decoded = json.loads(manifest)
    except (ValueError, UnicodeError, RecursionError):
        _need(False, "invalid manifest JSON")
    _need(isinstance(decoded, dict), "invalid manifest object")
    basis = {k: v for k, v in decoded.items() if k not in ("schema_version", "entries")}
    encoded, digest = prepare_manifest(basis=basis, materials=materials)
    _need(encoded == manifest and digest == expected_manifest_sha256, "manifest selection mismatch")
    coverage = []
    for material in materials:
        value = json.loads(material)
        representation = value["representation"]
        coverage.append(
            value["historical_validation"] if representation == "raw-line" else representation
        )
    return decoded, coverage


def verify_selection(
    *, manifest: bytes, expected_manifest_sha256: str, materials: Sequence[bytes]
) -> dict:
    """Verify exact material selection offline, without asserting receipt absence."""
    _, coverage = _verify_selection(manifest, expected_manifest_sha256, materials)
    return {
        "manifest_sha256": expected_manifest_sha256,
        "selected_count": len(materials),
        "selected_coverage": dict(sorted(Counter(coverage).items())),
        **{k: False for k in sorted(_AUTHORITY)},
    }


def _receipt_time(value: str) -> datetime:
    try:
        timestamp = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
        _need(timestamp.strftime("%Y-%m-%dT%H:%M:%S.%fZ") == value,
              "noncanonical owner timestamp")
        return timestamp
    except (ValueError, TypeError):
        _need(False, "invalid owner timestamp")


def reconcile_selection(
    *,
    manifest: bytes,
    expected_manifest_sha256: str,
    materials: Sequence[bytes],
    approval: dict,
    receipts: Sequence[dict | None],
    previously_confirmed: Mapping[int, dict] | None = None,
) -> dict:
    """Compare every selected material and every authoritative receipt.

    The manifest digest must come from the independent reviewer, not be
    recomputed as authorization by the importer. This verifies the selected
    manifest, never completeness of the historical source inventory.
    A null receipt marks only an unconfirmed ordinal, not non-invocation.
    The result must not be treated as permission to send an import request.
    """
    decoded, selected = _verify_selection(manifest, expected_manifest_sha256, materials)
    digest = expected_manifest_sha256
    _fields(approval, {"manifest_sha256", "approved_at", "expires_at", "item_count"})
    _need(
        approval["manifest_sha256"] == digest
        and type(approval["item_count"]) is int
        and approval["item_count"] == len(materials),
        "owner approval binding mismatch",
    )
    try:
        approved_at = _receipt_time(approval["approved_at"])
        expires_at = _receipt_time(approval["expires_at"])
        manifest_expiry = datetime.fromisoformat(decoded["expires_at"].removesuffix("Z"))
        _need(
            decoded["expires_at"].endswith("Z")
            and approved_at < expires_at <= approved_at + timedelta(hours=24)
            and manifest_expiry == expires_at,
            "owner approval expiry mismatch",
        )
    except (ValueError, TypeError, OverflowError):
        _need(False, "invalid owner approval time or expiry")
    _need(len(receipts) == len(materials), "incomplete receipt read coverage")
    confirmed = {} if previously_confirmed is None else previously_confirmed
    _need(
        all(type(k) is int and 0 <= k < len(materials) for k in confirmed),
        "invalid previous receipt ordinal",
    )

    coverage = Counter(selected)
    committed = Counter()
    previous = None
    prefix = 0
    for ordinal, (key, receipt, entry) in enumerate(
        zip(selected, receipts, decoded["entries"], strict=True)
    ):
        if ordinal in confirmed:
            _need(
                receipt is not None and _canonical(receipt) == _canonical(confirmed[ordinal]),
                "previously confirmed receipt changed or disappeared",
            )
        if receipt is None:
            continue
        _need(prefix == ordinal, "receipt prefix has a gap")
        _fields(receipt, _RECEIPT_FIELDS)
        item_id = "historical:" + _sha(f"{digest}:{ordinal}".encode())
        entry_digest = "sha256:" + _sha(_canonical({
            "chain_prev_digest": previous,
            "chain_seq": ordinal,
            "digest": entry["content_digest"],
            "item_id": item_id,
        }))
        _need(
            receipt["schema_version"] == "s4-historical-import-receipt/v1"
            and receipt["manifest_sha256"] == digest
            and type(receipt["ordinal"]) is int and receipt["ordinal"] == ordinal
            and type(receipt["chain_seq"]) is int and receipt["chain_seq"] == ordinal
            and receipt["content_digest"] == entry["content_digest"]
            and receipt["item_id"] == item_id
            and receipt["entry_digest"] == entry_digest
            and all(receipt[k] is False for k in _AUTHORITY),
            "receipt binding, chain or nonauthority mismatch",
        )
        timestamp = _receipt_time(receipt["recorded_at"])
        _need(approved_at <= timestamp < expires_at, "receipt outside approved interval")
        previous = entry_digest
        prefix += 1
        committed[key] += 1
    return {
        "manifest_sha256": digest,
        "selected_count": len(materials),
        "confirmed_prefix": prefix,
        "all_selected_receipts_confirmed": prefix == len(materials),
        "selected_coverage": dict(sorted(coverage.items())),
        "confirmed_coverage": dict(sorted(committed.items())),
        "confirmed_chain_tail": previous,
        **{k: False for k in sorted(_AUTHORITY)},
    }
