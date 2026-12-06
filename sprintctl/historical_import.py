"""Operator-side exact manifest preparation for the schema36 import functions.

These are pure source preparations. No credential lookup, implicit role
activation, database connection, or ordinary served operation is performed.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from .historical_source import (
    _canonical,
    _fields,
    _hash,
    _need,
    _sha,
    _text,
    content_digest,
)


def prepare_manifest(*, basis: dict, materials: Sequence[bytes]) -> tuple[bytes, str]:
    """Bind a reviewed destination scope and exact ordinal digest list.

    Repo/workspace/import-run mappings are independently reviewed operator
    inputs. Never infer them from index owner identity or stored SQLite fields.
    The caller must preserve the independently reviewed exact manifest digest
    and must separately authorize the owner-admin approval transaction.
    """
    _fields(
        basis,
        {
            "target_repo_id",
            "target_workspace_id",
            "import_run_id",
            "import_run_principal_id",
            "importer_role",
            "source_manifest_sha256",
            "mapping_revision",
            "importer_build_sha256",
            "review_ref",
            "expires_at",
        },
    )
    _need(
        all(_text(value) for value in basis.values())
        and _hash(basis["source_manifest_sha256"])
        and _hash(basis["importer_build_sha256"]),
        "invalid manifest review basis",
    )
    _need(0 < len(materials) <= 100_000, "invalid manifest selection bound")
    entries = []
    seen = set()
    for ordinal, raw in enumerate(materials):
        digest = content_digest(raw)
        value = json.loads(raw)
        _need(
            value["review"]["manifest_sha256"] == basis["source_manifest_sha256"]
            and value["review"]["mapping_revision"] == basis["mapping_revision"],
            "material reviewed source basis differs",
        )
        _need(
            digest not in seen, "duplicate exact material belongs to existing ordinal"
        )
        seen.add(digest)
        entries.append(
            {
                "ordinal": ordinal,
                "content_digest": digest,
                "event_id": value["source_row"]["event_id"],
            }
        )
    encoded = _canonical(
        {
            "schema_version": "s4-historical-import-manifest/v1",
            **basis,
            "entries": entries,
        }
    )
    _need(len(encoded) <= 32 * 1024 * 1024, "manifest exceeds bound")
    return encoded, _sha(encoded)
