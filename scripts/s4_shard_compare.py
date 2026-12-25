"""Read imported evidence back from PostgreSQL and compare it with Git, line by line.

Shares no code with the importer. It reads the pinned shards from Git again,
classes and digests every line itself, and does the same for the stored bytes.
Import receipts are checked, never trusted. Reads only; prints counts and digests.

    PGSERVICE=... python scripts/s4_shard_compare.py \\
        --source REPO_ID GIT_DIR COMMIT ... --review review.json \\
        --import-manifest-sha256 DIGEST

The connection comes from libpq's own environment, so no secret is an argument.
It needs a role that may read `work_evidence`; the importer may not.
Exit status: 0 only if every record matches, 1 otherwise.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path

ENVELOPE = {
    "event_id", "schema_version", "record_class", "origin_stream_id", "origin_seq",
    "event_type", "runtime_session_id", "occurred_at", "basis_revision",
    "correlation_id", "causation_id", "payload", "payload_sha256",
}
# auditctl-central-v1, from auditctl docs/contracts/canonical-digests.md.
CENTRAL_V1 = ENVELOPE | {"actor"}  # and created_at, as producer_created_at
VALIDATION = {
    "current-valid": "current-valid",
    "legacy-no-position": "current-valid",
    "historical-incompatible": "historical-rejected-current",
}
SAFE = {
    "establishes_execution_fact": False,
    "establishes_terminal_decision": False,
    "establishes_stream_completeness": False,
}
ROWS = """
SELECT x.ordinal, x.content_digest AS expected_digest, x.event_id AS expected_event_id,
       r.content_digest AS receipt_digest, r.item_id AS receipt_item_id,
       r.entry_digest, r.receipt, m.event_id AS material_event_id, m.material_bytes,
       i.source_scope, i.origin_stream_id, i.origin_seq, i.integrity_domain, i.integrity_sha256,
       v.item_id, v.chain_seq, v.chain_prev_digest, v.kind, v.ref, v.digest, v.claims
FROM work_evidence.historical_expected x
LEFT JOIN work_evidence.historical_receipt r USING (manifest_sha256, ordinal)
LEFT JOIN work_evidence.historical_material m ON m.content_digest = r.content_digest
LEFT JOIN work_evidence.historical_identity i ON i.event_id = m.event_id
LEFT JOIN work.evidence_item v
  ON (v.repo_id, v.run_id, v.item_id) = (r.repo_id, r.run_id, r.item_id)
WHERE x.manifest_sha256 = %s ORDER BY x.ordinal
"""
# Anything the rows above cannot reach.
STRAYS = """
SELECT (SELECT count(*) FROM work_evidence.historical_material m WHERE NOT EXISTS
          (SELECT 1 FROM work_evidence.historical_receipt r WHERE r.content_digest = m.content_digest))
     + (SELECT count(*) FROM work_evidence.historical_identity i WHERE NOT EXISTS
          (SELECT 1 FROM work_evidence.historical_material m WHERE m.event_id = i.event_id))
     + (SELECT count(*) FROM work_evidence.historical_receipt r WHERE r.manifest_sha256 = %(m)s
          AND NOT EXISTS (SELECT 1 FROM work_evidence.historical_expected x
          WHERE (x.manifest_sha256, x.ordinal) = (r.manifest_sha256, r.ordinal)))
     + (SELECT count(*) FROM work.evidence_item v JOIN work_evidence.historical_manifest h
          USING (repo_id, run_id) WHERE h.manifest_sha256 = %(m)s AND NOT EXISTS
          (SELECT 1 FROM work_evidence.historical_receipt r
           WHERE (r.repo_id, r.run_id, r.item_id) = (v.repo_id, v.run_id, v.item_id))) AS strays
"""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(git_dir: str, *args: str) -> bytes:
    return subprocess.run(["git", "-C", git_dir, *args], check=True, capture_output=True).stdout


def canonical(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def describe(raw: bytes, digest_domain: str) -> dict:
    """What one line is, derived from its bytes alone."""
    out = {
        "raw_sha256": sha(raw), "class": "unsupported", "event": None, "event_id": None,
        "stream": None, "seq": None, "payload_sha256": None, "payload_status": "absent",
        "record_sha256": None, "record_status": "absent", "derived_central_v1": None,
    }
    try:
        event = json.loads(raw.decode(), object_pairs_hook=_unique)
        canonical(event)
    except ValueError:
        return out
    if not isinstance(event, dict) or not isinstance(event.get("id"), str):
        return out
    if type(event.get("origin_seq")) not in (int, type(None)):
        return out
    out.update(
        event=event, event_id=event.get("id"), stream=event.get("origin_stream_id"),
        seq=event.get("origin_seq"), payload_sha256=event.get("payload_sha256"),
        record_sha256=event.get("record_sha256"),
    )
    present = ENVELOPE & event.keys()
    if not present:
        out["class"] = "legacy-no-position"
    elif present == ENVELOPE:
        empty = event["runtime_session_id"] == ""
        out["class"] = "historical-incompatible" if empty else "current-valid"
        matches = sha(canonical(event["payload"])) == event["payload_sha256"]
        out["payload_status"] = "verified" if matches else "mismatch"
        if not empty and "actor" in event and "created_at" in event:
            basis = {key: event[key] for key in CENTRAL_V1}
            basis["producer_created_at"] = event["created_at"]
            out["derived_central_v1"] = sha(canonical(basis))
    if "record_sha256" in event:
        if digest_domain == "unknown":
            out["record_status"] = "unknown-domain"
        elif out["derived_central_v1"] is None:
            out["record_status"] = "unverifiable-domain"
        else:
            matches = out["derived_central_v1"] == event["record_sha256"]
            out["record_status"] = "verified" if matches else "mismatch"
    return out


def read_source(sources, digest_domain: str = "unknown") -> list[dict]:
    """Every shard line at the pinned commits, in repository, path and line order."""
    records = []
    for repo_id, git_dir, commit in sorted(sources):
        listing = _git(git_dir, "ls-tree", "-r", "-z", "--full-tree", commit)
        for item in filter(None, listing.split(b"\0")):
            meta, path = item.decode().split("\t", 1)
            parts = path.split("/")
            if parts[0] != "_artifacts" or parts[-2:-1] != ["audit"] or path[-7:] != ".ndjson":
                continue
            blob = meta.split()[2]
            data = _git(git_dir, "cat-file", "blob", blob)
            file_sha256 = sha(data)
            offset = 0
            for number, raw in enumerate(data.splitlines(keepends=True), 1):
                records.append({
                    "key": (repo_id, path, number), "commit": commit, "blob": blob,
                    "file_sha256": file_sha256, "offset": offset, **describe(raw, digest_domain),
                })
                offset += len(raw)
    return records


def read_database(conn, manifest_sha256: str) -> tuple[list[dict], int]:
    """Every stored row of one manifest, and the count of rows no receipt explains."""
    from psycopg.rows import dict_row

    with conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(ROWS, (manifest_sha256,)).fetchall()
        return rows, cur.execute(STRAYS, {"m": manifest_sha256}).fetchone()["strays"]


def missing_ranges(records) -> list[dict]:
    positions = defaultdict(set)
    for record in records:
        if record["stream"] is not None:
            positions[record["stream"]].add(record["seq"])
    out = []
    for stream, found in sorted(positions.items()):
        ordered = [0, *sorted(found)]
        out += [
            {"origin_stream_id": stream, "after": low, "before": high}
            for low, high in pairwise(ordered) if high != low + 1
        ]
    return out


def repeats(records) -> dict:
    """Exact copies, and one identity on different bytes, among one side's records."""
    seen, copies, conflicts = {}, 0, 0
    for record in records:
        event = record["event"] or {}
        this = record["key"][0], record["raw_sha256"]
        names = [("event", record["event_id"]), ("idempotency", event.get("idempotency_key"))]
        if record["stream"] is not None:
            names.append(("position", (record["stream"], record["seq"])))
        for kind, name in names:
            if name is None:
                continue
            prior = seen.setdefault((kind, name), this)
            conflicts += prior != this
            copies += kind == "event" and prior == this
    return {"copies": copies - len({n for n in seen if n[0] == "event"}), "conflicts": conflicts}


def _chain(row: dict, manifest_sha256: str, previous: str | None) -> tuple[bool, str]:
    """Is this row the next link, holding the digest of the bytes really stored?"""
    digest = "sha256:" + sha(b"s4-historical-source/v1\0" + bytes(row["material_bytes"]))
    item_id = "historical:" + sha(f"{manifest_sha256}:{row['ordinal']}".encode())
    entry = "sha256:" + sha(canonical({
        "chain_prev_digest": previous, "chain_seq": row["ordinal"],
        "digest": digest, "item_id": item_id,
    }))
    receipt = row["receipt"]
    return (
        {row["expected_digest"], row["receipt_digest"], row["digest"], receipt["content_digest"]}
        == {digest}
        and {row["item_id"], row["receipt_item_id"], receipt["item_id"]} == {item_id}
        and {row["entry_digest"], receipt["entry_digest"]} == {entry}
        and (row["chain_seq"], row["chain_prev_digest"]) == (row["ordinal"], previous)
        and (row["kind"], row["ref"]) == ("historical-source/v1", f"historical-material:{digest}")
        and row["claims"] == []
        and all(receipt[key] is value for key, value in SAFE.items())
    ), entry


def compare(source, rows, strays, *, review: bytes, manifest_sha256: str) -> dict:
    reviewed = json.loads(review)
    review_ref = f"sha256:{sha(review)}"
    problems, stored, stored_gaps = Counter(), [], []
    previous = None
    for row in rows:
        if row["receipt"] is None:
            problems["not-imported"] += 1
            continue
        try:
            linked, previous = _chain(row, manifest_sha256, previous)
            material = json.loads(bytes(row["material_bytes"]))
            binding, src = material["binding"], material["source_row"]
            problems["chain"] += not linked
            problems["authority"] += any(material[k] is not v for k, v in SAFE.items())
            cited = material["review"]
            problems["review-binding"] += (
                cited["review_ref"], cited["manifest_sha256"], cited["source_report_sha256"],
            ) != (review_ref, reviewed["source_manifest_sha256"], reviewed["source_report_sha256"])
            identity = (
                row["source_scope"], row["origin_stream_id"], row["origin_seq"],
                row["integrity_domain"], row["integrity_sha256"],
            )
            same_event = {
                row["expected_event_id"], row["material_event_id"], src["event_id"]
            } == {src["event_id"]}
            if material["representation"] == "index-only-gap":
                stored_gaps.append({"binding": binding, "source_row": src})
                problems["identity"] += not same_event or identity != (
                    binding["source_repo_id"], src["origin_stream_id"], src["origin_seq"],
                    "auditctl-index-row/v1", src["index_row_sha256"],
                )
                problems["invented-bytes"] += any(
                    material[key] is not None for key in ("raw_line_base64", "original_event")
                )
                continue
            if material["representation"] != "raw-line":
                problems["extra"] += 1
                continue
            claimed = material["original_record_digest"]
            record = {
                "key": (binding["source_repo_id"], binding["shard_path"], binding["line"]),
                "commit": binding["git_commit"], "blob": binding["git_blob"],
                "file_sha256": binding["source_sha256"], "offset": binding["byte_offset"],
                **describe(
                    base64.b64decode(material["raw_line_base64"], validate=True),
                    claimed["domain"],
                ),
            }
            problems["identity"] += not same_event or identity != (
                record["key"][0], record["stream"], record["seq"],
                "auditctl-raw-line/v1", record["raw_sha256"],
            )
            # The importer's own statements must agree with the bytes it stored.
            payload = material["original_payload_digest"]
            problems["stored-statement"] += (
                canonical(material["original_event"]) != canonical(record["event"])
                or material["historical_validation"] != VALIDATION.get(record["class"])
                or (src["origin_stream_id"], src["origin_seq"]) != (record["stream"], record["seq"])
                or src["raw_line_sha256"] != record["raw_sha256"]
                or (payload["present"], payload["sha256"])
                != (record["payload_status"] != "absent", record["payload_sha256"])
                or (claimed["present"], claimed["sha256"], claimed["status"])
                != ("record_sha256" in record["event"], record["record_sha256"],
                    record["record_status"])
            )
            stored.append(record)
        except (KeyError, TypeError, ValueError):
            problems["unreadable"] += 1

    by_key = {}
    for record in stored:
        problems["duplicate"] += record["key"] in by_key
        by_key.setdefault(record["key"], record)
    wanted = {record["key"] for record in source}
    problems["missing"] = len(wanted - by_key.keys())
    problems["extra"] += len(by_key.keys() - wanted) + strays
    for record in source:
        other = by_key.get(record["key"])
        if other is None:
            continue
        for problem, fields in {
            "raw-line": ("raw_sha256",),
            "payload-digest": ("payload_sha256", "payload_status"),
            "record-digest": ("record_sha256", "record_status", "derived_central_v1"),
            "location": ("commit", "blob", "file_sha256", "offset"),
            "class": ("class",),
        }.items():
            problems[problem] += any(record[f] != other[f] for f in fields)
    problems["unsupported-source"] = sum(r["class"] == "unsupported" for r in source)
    problems["source-digest"] = sum(
        "mismatch" in (r["payload_status"], r["record_status"]) for r in source
    )
    # Import order is source order, so a swap that keeps every byte still shows.
    problems["order"] = sum(
        a != b for a, b in zip(
            [r["key"] for r in source if r["key"] in by_key],
            [key for key in by_key if key in wanted], strict=True,
        )
    )
    source_repeats, stored_repeats = repeats(source), repeats(stored)
    problems["conflict"] = source_repeats["conflicts"] + stored_repeats["conflicts"]
    problems["copies"] = abs(source_repeats["copies"] - stored_repeats["copies"])
    gaps = missing_ranges(source)
    problems["gap-review"] = gaps != reviewed["stream_gaps"]
    problems["gap-stored"] = gaps != missing_ranges(stored)
    problems["index-gap"] = canonical(stored_gaps) != canonical(reviewed["index_gaps"])

    def side(records):
        lines = [[*r["key"], r["commit"], r["raw_sha256"]] for r in records]
        return {
            "records": len(records),
            "classes": dict(Counter(r["class"] for r in records)),
            "payload_digest": dict(Counter(r["payload_status"] for r in records)),
            "record_digest": dict(Counter(r["record_status"] for r in records)),
            "digest": sha(canonical(lines)),
        }

    found = {name: int(count) for name, count in sorted(problems.items()) if count}
    return {
        "match": not found,
        "problems": found,
        "source": side(source),
        "database": side(stored),
        "exact_copies": source_repeats["copies"],
        "stream_gaps": len(gaps),
        "missing_positions": sum(g["before"] - g["after"] - 1 for g in gaps),
        "index_gaps": len(stored_gaps),
        "chain_tail": previous,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", nargs=3, action="append", required=True,
                        metavar=("REPO_ID", "GIT_DIR", "COMMIT"))
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--import-manifest-sha256", required=True)
    parser.add_argument("--record-digest-domain", default="unknown",
                        choices=("unknown", "auditctl-central-v1"))
    args = parser.parse_args(argv)
    if any(not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) for _, _, commit in args.source):
        parser.error("--source needs a full commit id")
    import psycopg

    try:
        source = read_source(args.source, args.record_digest_domain)
        with psycopg.connect("") as conn:
            conn.read_only = True
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            rows, strays = read_database(conn, args.import_manifest_sha256)
        result = compare(
            source, rows, strays,
            review=args.review.read_bytes(), manifest_sha256=args.import_manifest_sha256,
        )
    except (psycopg.Error, OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"comparison did not run: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
