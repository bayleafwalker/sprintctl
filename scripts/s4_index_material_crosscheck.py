"""Exercise exact Auditctl source carrier -> independent Sprintctl binding.

Supply explicit source-pinned Auditctl and Sprintctl roots on PYTHONPATH
using Auditctl's package dependencies. Creates synthetic temporary files only.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from auditctl import db
from auditctl.index_source_material import (
    prepare_material,
    verify_material,
    write_private_material,
)
from auditctl.index_source_preflight import preflight
from auditctl.validation import with_observation_envelope

from sprintctl.historical_source import content_digest
from sprintctl.index_source_material import prepare_index_material_batch

STREAM = "b37cddf2-8c61-46ad-a89b-f2ac878fe342"
NOW = "2026-01-01T00:00:00Z"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def make_snapshot(path, version):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version VALUES (?)", (version,))
        for migration in db._MIGRATIONS[:version]:
            migration(conn)
        for seq, session in ((1, None), (2, "")):
            event = with_observation_envelope(
                {
                    "id": "ad:" + str(seq) * 26,
                    "ts": NOW,
                    "type": "fixture.event",
                    "actor": "fixture",
                    "summary": "é雪",
                    "detail": None,
                    "refs": [],
                    "source": "fixture",
                    "metadata": {},
                    "created_at": NOW,
                },
                origin_stream_id=STREAM,
                origin_seq=seq,
                record_class="observation" if seq == 1 else "decision",
            )
            values = {
                key: event[key]
                for key in (
                    "id",
                    "ts",
                    "type",
                    "actor",
                    "summary",
                    "detail",
                    "source",
                    "created_at",
                    "origin_stream_id",
                    "origin_seq",
                    "schema_version",
                    "record_class",
                    "basis_revision",
                    "correlation_id",
                    "causation_id",
                    "payload_sha256",
                )
            }
            values.update(
                refs=" [ ] ",
                metadata=sqlite3.Binary(b" { } "),
                runtime_session_id=session,
            )
            if version == 4:
                values["stream_class"] = "fixture"
            columns = ",".join(values)
            placeholders = ",".join("?" for _ in values)
            conn.execute(
                f"INSERT INTO audit_event ({columns}) VALUES ({placeholders})",
                tuple(values.values()),
            )
        conn.commit()


def check(version):
    with tempfile.TemporaryDirectory(prefix="synthetic-s4-index-") as scratch:
        root = Path(scratch)
        source = root / "index.sqlite"
        make_snapshot(source, version)
        source_raw = source.read_bytes()
        positions = [(STREAM, 1), (STREAM, 2)]
        report = preflight(source, sha(source_raw), positions)
        report_raw = (
            json.dumps(report, sort_keys=True, ensure_ascii=False).encode() + b"\n"
        )
        report_path = root / "report.json"
        report_path.write_bytes(report_raw)
        carrier = prepare_material(
            source, sha(source_raw), positions, report_path, sha(report_raw)
        )
        carrier_path = root / "material.json"
        assert write_private_material(carrier_path, carrier) == sha(carrier)
        carrier = carrier_path.read_bytes()
        assert verify_material(carrier, report_raw, sha(report_raw)) == sha(carrier)
        review = {
            "manifest_sha256": "1" * 64,
            "source_report_sha256": sha(report_raw),
            "mapping_revision": "synthetic/v1",
            "review_ref": "synthetic-review",
        }
        records = prepare_index_material_batch(
            carrier_raw=carrier,
            expected_carrier_sha256=sha(carrier),
            report_raw=report_raw,
            expected_report_sha256=sha(report_raw),
            source_repo_id="synthetic-repo",
            review=review,
        )
        assert len(records) == 2
        for record, entry in zip(records, json.loads(carrier)["rows"], strict=True):
            value = json.loads(record)
            assert value["index_material"]["row_material"] == entry["row_material"]
            assert value["source_row"] == entry["report_row"]
            assert value["original_event"] is None and not value["raw_line_available"]
            assert (
                not value["establishes_terminal_decision"]
                and not value["establishes_stream_completeness"]
            )
            assert content_digest(record).startswith("sha256:")
        assert report["covered_positions"][0]["validation"] == "valid-current"
        assert (
            report["covered_positions"][1]["validation"]
            == "historical-rejected-current"
        )
        assert (
            source.read_bytes() == source_raw and report_path.read_bytes() == report_raw
        )
        print(
            f"schema-v{version}: exact typed source-to-destination verified, current-valid and historical-rejected-current"
        )


if __name__ == "__main__":
    for schema_version in (2, 4):
        check(schema_version)
