"""Synthetic source-owner diagnostic and destination digest interop (explicit PYTHONPATH)."""

import base64
import hashlib
import json
import pathlib
import tempfile

from auditctl.central import prepare_observation
from auditctl.source_diagnostics import diagnose_manifest
from auditctl.validation import with_observation_envelope

from sprintctl.historical_source import content_digest, prepare_raw_line


def sha(x):
    return hashlib.sha256(x).hexdigest()


def canonical(x):
    return json.dumps(
        x, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()


rows = []
for n, cls, session in [
    (1, "observation", "fake"),
    (2, "decision", "fake"),
    (3, "observation", ""),
]:
    event = with_observation_envelope(
        {
            "id": "ad:" + str(n) * 26,
            "ts": "2026-01-01T00:00:00Z",
            "type": "fixture.event",
            "actor": "fixture",
            "summary": "é雪",
            "detail": None,
            "refs": [],
            "source": "fixture",
            "metadata": {"runtime_session_id": session},
            "created_at": "2026-01-01T00:00:01Z",
        },
        origin_stream_id="b37cddf2-8c61-46ad-a89b-f2ac878fe342",
        origin_seq=n,
        record_class=cls,
    )
    if session:
        event["record_sha256"] = prepare_observation(event).record_sha256
    rows.append(event)
with tempfile.TemporaryDirectory(prefix="s4-source-synthetic-") as tmp:
    p = pathlib.Path(tmp)
    lines = [canonical(x) + b"\r\n" for x in rows]
    raw = b"".join(lines)
    (p / "source.ndjson").write_bytes(raw)
    manifest = {
        "schema_version": "auditctl-source-snapshot-manifest/v1",
        "sources": [
            {
                "source_id": "fixture",
                "source_repo_id": "fixture-repo",
                "scope": "committed-shard",
                "path": "source.ndjson",
                "byte_count": len(raw),
                "line_count": len(lines),
                "sha256": sha(raw),
                "record_digest_domain": "auditctl-central-v1",
            }
        ],
    }
    m = canonical(manifest)
    (p / "manifest.json").write_bytes(m)
    report = diagnose_manifest(p / "manifest.json", sha(m))
    for x, line, row in zip(rows, lines, report["records"]):
        binding = {
            "stream_state": "committed_shard",
            "source_repo_id": "fixture-repo",
            "source_id": "fixture",
            "source_sha256": sha(raw),
            "line": row["line"],
            "byte_offset": row["byte_offset"],
            "shard_path": "source.ndjson",
            "git_commit": "a" * 40,
            "git_blob": "b" * 40,
        }
        review = {
            "manifest_sha256": sha(m),
            "source_report_sha256": sha(canonical(report)),
            "mapping_revision": "fixture",
            "review_ref": "fixture-review",
        }
        material = prepare_raw_line(
            raw=line,
            binding=binding,
            review=review,
            source_row=row,
            record_digest_domain="auditctl-central-v1",
        )
        obj = json.loads(material)
        assert (
            obj["original_event"] == x
            and base64.b64decode(obj["raw_line_base64"]) == line
        )
        assert content_digest(material)
        print(row["validation"], obj["original_record_digest"]["status"])
