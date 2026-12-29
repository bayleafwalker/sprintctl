"""Compare a historical import in PostgreSQL with Git, whole row by whole row.

From the pinned shards, the review and the target, this derives every row the
import should have written, in every table, and the whole stored material. Then
it compares them with what is stored. It shares no code with the importer. It
only reads, and prints the target, field names, counts and digests.

    PGSERVICE=... python scripts/s4_shard_compare.py \\
        --source REPO_ID GIT_DIR COMMIT --review review.json --target target.json \\
        --approved-by ROLE --import-manifest-sha256 DIGEST

With --archive, GIT_DIR is an archive of shards and REPO_ID the owning name to read.

The connection comes from libpq's own environment, so no secret is an argument.
It needs a role that may read `work_evidence`; the importer may not.
Exit status: 0 only if everything matches, 1 otherwise.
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
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

# The only stored values that no input determines: the database's own clock.
# Each is still held to the order the clock must have run in (see _clock).
NOT_DERIVED = {
    "historical_manifest.approved_at": "when the owner approved",
    "historical_receipt.receipt.recorded_at": "when the record was written; valid_from repeats it",
    "evidence_item.created_at": "when the import transaction began",
}
# importer_build_sha256 comes from the stored manifest, and only if those bytes
# have the digest given as an argument.
MAPPING_REVISION = "s4-shard-material/v1"
MATERIAL = "s4-historical-source/v1"
LINE_DOMAIN, ROW_DOMAIN = "auditctl-raw-line/v1", "auditctl-index-row/v1"
ENVELOPE = {
    "event_id", "schema_version", "record_class", "origin_stream_id", "origin_seq",
    "event_type", "runtime_session_id", "occurred_at", "basis_revision",
    "correlation_id", "causation_id", "payload", "payload_sha256",
}
# auditctl docs/contracts/canonical-digests.md; created_at joins as producer_created_at.
CENTRAL_V1 = ENVELOPE | {"actor"}
NO_CLAIM = {
    "establishes_execution_fact": False,
    "establishes_terminal_decision": False,
    "establishes_stream_completeness": False,
}
TARGET = {
    "target_repo_id", "target_workspace_id", "import_run_id",
    "import_run_principal_id", "importer_role", "expires_at",
}
# Table: (key columns, rows to read). A row is left out only if a receipt of
# another manifest explains it, so a stray or copied row is always read.
_OTHER = "SELECT 1 FROM work_evidence.historical_receipt r WHERE r.manifest_sha256<>%(manifest)s AND "
TABLES = {
    "historical_manifest": (("manifest_sha256",), "work_evidence.historical_manifest t "
        "WHERE manifest_sha256=%(manifest)s OR (repo_id,run_id)=(%(repo)s,%(run)s)"),
    "historical_expected": (("manifest_sha256", "ordinal"), "work_evidence.historical_expected t "
        "WHERE manifest_sha256=%(manifest)s"),
    "historical_identity": (("event_id",), "work_evidence.historical_identity t "
        "WHERE event_id=ANY(%(events)s) OR event_id NOT IN (SELECT m.event_id FROM "
        "work_evidence.historical_material m JOIN work_evidence.historical_receipt r "
        "USING (content_digest) WHERE r.manifest_sha256<>%(manifest)s)"),
    "historical_material": (("content_digest",), "work_evidence.historical_material t "
        "WHERE NOT EXISTS(" + _OTHER + "r.content_digest=t.content_digest)"),
    "historical_receipt": (("manifest_sha256", "ordinal"), "work_evidence.historical_receipt t "
        "WHERE manifest_sha256=%(manifest)s OR (repo_id,run_id)=(%(repo)s,%(run)s)"),
    "evidence_item": (("repo_id", "run_id", "item_id"), "work.evidence_item t WHERE "
        "((repo_id,run_id)=(%(repo)s,%(run)s) OR kind='historical-source/v1' "
        "OR collector='historical-import' OR ref LIKE 'historical-material:%%') AND NOT EXISTS("
        + _OTHER + "(r.repo_id,r.run_id,r.item_id)=(t.repo_id,t.run_id,t.item_id))"),
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def _git(git_dir: str, *args: str) -> bytes:
    return subprocess.run(["git", "-C", git_dir, *args], check=True, capture_output=True).stdout


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def describe(raw: bytes, digest_domain: str) -> dict:
    """What one line is, derived from its bytes alone."""
    out = {"class": "unsupported", "payload_status": "absent", "record_status": "absent", "event": {}}
    try:
        event = json.loads(raw.decode(), object_pairs_hook=_unique)
        canonical(event)
    except ValueError:
        return out
    key = event.get("idempotency_key", "none") if isinstance(event, dict) else None
    if not (
        isinstance(key, str) and key.strip()
        and isinstance(event.get("id"), str)
        and isinstance(event.get("origin_stream_id"), str | None)
        and type(event.get("origin_seq")) in (int, type(None))
    ):
        return out
    out["event"], derived = event, None
    present = ENVELOPE & event.keys()
    if not present:
        out["class"] = "legacy-no-position"
    elif present == ENVELOPE:
        empty = event["runtime_session_id"] == ""
        out["class"] = "historical-incompatible" if empty else "current-valid"
        matches = sha(canonical(event["payload"])) == event["payload_sha256"]
        out["payload_status"] = "verified" if matches else "mismatch"
        if not empty and {"actor", "created_at"} <= event.keys():
            basis = {name: event[name] for name in CENTRAL_V1}
            derived = sha(canonical(basis | {"producer_created_at": event["created_at"]}))
    if "record_sha256" in event:
        if digest_domain == "unknown":
            out["record_status"] = "unknown-domain"
        elif derived is None:
            out["record_status"] = "unverifiable-domain"
        else:
            matches = derived == event["record_sha256"]
            out["record_status"] = "verified" if matches else "mismatch"
    return out


def _archived_under(parts: list[str], name: str) -> bool:
    """sources/<installation>/<store>/.../_artifacts/.../<name>/audit/<file>"""
    return (
        parts[0] == "sources" and "_artifacts" in parts[3:-3] and parts[-3:-1] == [name, "audit"]
    )


def _whole_files(shards: list[tuple]) -> list[tuple]:
    """An archive has copies of the same shard. Leave out each file, from the shortest
    up, whose lines the files that are left hold anyway."""
    held = Counter(line for _, _, data in shards for line in set(data.splitlines(keepends=True)))
    left = []
    for shard in sorted(shards, key=lambda s: s[0], reverse=True):
        left.append((shard, set(shard[2].splitlines(keepends=True))))
    left.sort(key=lambda entry: entry[0][2].count(b"\n"))
    dropped = set()
    for (path, _, _), lines in left:
        if all(held[line] > 1 for line in lines):
            held.subtract(lines)
            dropped.add(path)
    return [shard for shard in shards if shard[0] not in dropped]


def read_source(sources, digest_domain: str = "unknown", archive: bool = False):
    """Every shard line in repository, path and line order, and the source manifest digest."""
    records, entries = [], []
    for repo_id, git_dir, commit in sorted(sources):
        listing = _git(git_dir, "ls-tree", "-r", "-z", "--full-tree", commit)
        shards = []
        for item in filter(None, listing.split(b"\0")):
            meta, path = item.decode().split("\t", 1)
            parts = path.split("/")
            wanted = _archived_under(parts, repo_id) if archive else (
                parts[0] == "_artifacts" and parts[-2:-1] == ["audit"]
            )
            if wanted and path[-7:] == ".ndjson":
                blob = meta.split()[2]
                shards.append((path, blob, _git(git_dir, "cat-file", "blob", blob)))
        for path, blob, data in _whole_files(shards) if archive else shards:
            lines = data.splitlines(keepends=True)
            if not lines:
                continue
            source_id, offset = f"{repo_id}@{commit}:{path}", 0
            entries.append({
                "source_id": source_id, "source_repo_id": repo_id, "scope": "committed-shard",
                "path": f"shards/{len(entries):05d}.ndjson", "byte_count": len(data),
                "line_count": len(lines), "sha256": sha(data),
                "record_digest_domain": digest_domain,
            })
            for number, raw in enumerate(lines, 1):
                records.append({
                    "raw": raw, "domain": digest_domain, **describe(raw, digest_domain),
                    "binding": {
                        "stream_state": "committed_shard", "source_repo_id": repo_id,
                        "source_id": source_id, "source_sha256": entries[-1]["sha256"],
                        "line": number, "byte_offset": offset, "shard_path": path,
                        "git_commit": commit, "git_blob": blob,
                    },
                })
                offset += len(raw)
    manifest = {"schema_version": "auditctl-source-snapshot-manifest/v1", "sources": entries}
    return records, sha(canonical(manifest))


def _sound(row: dict) -> bool:
    """The digest and the identity auditctl reported are those of the typed values."""
    report, typed = row["report_row"], row["row_material"]
    cells = dict(zip(typed["columns"], typed["values"], strict=True))
    return sha(canonical(typed)) == report["index_row_sha256"] and [
        cells["id"], cells["origin_stream_id"], cells["origin_seq"]
    ] == [
        ["text", report["event_id"]], ["text", report["origin_stream_id"]],
        ["integer", str(report["origin_seq"])],
    ]


def read_index(index) -> list[dict]:
    """Rows of (repo_id, report, material) that auditctl took from an old index."""
    out = []
    for repo_id, report_raw, material_raw in sorted(index, key=lambda i: (i[0], sha(i[1]))):
        report, carrier = json.loads(report_raw), json.loads(material_raw)
        rows = carrier["rows"]
        out.append({
            "source_repo_id": repo_id, "report_sha256": sha(report_raw),
            "material_sha256": sha(material_raw),
            "sound": carrier["source_report_sha256"] == sha(report_raw)
            and canonical([row["report_row"] for row in rows])
            == canonical(report["covered_positions"])
            and all(map(_sound, rows)),
            "rows": rows,
            "binding": {
                "stream_state": "index_only", "source_repo_id": repo_id,
                "snapshot_sha256": report["snapshot_sha256"],
                "audit_schema_version": report["audit_schema_version"],
                "row_digest_domain": ROW_DOMAIN,
            },
        })
    return out


def survey(records) -> dict:
    """Copies, conflicts and gaps, counted as auditctl counts them."""
    seen, conflicts, copies = {}, Counter(), 0
    positions = defaultdict(set)
    for record in records:
        event = record["event"]
        if not event:
            continue
        this = event["id"], sha(record["raw"])
        names = [("event_identity", event["id"], (record["binding"]["source_repo_id"], this[1]))]
        if event.get("origin_stream_id") is not None:
            position = event["origin_stream_id"], event["origin_seq"]
            positions[position[0]].add(position[1])
            names.append(("producer_tuple", position, this))
        if "idempotency_key" in event:
            names.append(("idempotency_key", event["idempotency_key"], this))
        for kind, name, value in names:
            copies += kind == "event_identity" and seen.get((kind, name)) == value
            conflicts[kind] += seen.setdefault((kind, name), value) != value
    return {
        "exact_duplicate_copies": copies,
        "conflicts": {
            f"{kind}_conflicts": conflicts[kind]
            for kind in ("event_identity", "producer_tuple", "idempotency_key")
        },
        "stream_gaps": [
            {"origin_stream_id": stream, "after": low, "before": high}
            for stream, found in sorted(positions.items())
            for low, high in pairwise([0, *sorted(found)]) if high != low + 1
        ],
    }


def derive_review(records, source_manifest_sha256: str, index, report_sha256: str) -> dict:
    """The review an honest reviewer saw. Only auditctl's report digest is taken as given."""
    return {
        "schema_version": "s4-shard-review/v1", "mapping_revision": MAPPING_REVISION,
        "source_manifest_sha256": source_manifest_sha256, "source_report_sha256": report_sha256,
        "lines": len(records), "classes": dict(Counter(r["class"] for r in records)),
        **survey(records),
        "index_rows": [
            {**{k: entry[k] for k in ("source_repo_id", "report_sha256", "material_sha256")},
             "rows": len(entry["rows"])}
            for entry in index
        ],
    }


def documents(records, index, source_manifest_sha256: str, report_sha256: str, review_ref: str):
    """The whole material of every record, in import order."""
    def base(binding, source_row, report):
        return {
            "schema_version": MATERIAL, "authority": "historical-source-only", **NO_CLAIM,
            "binding": binding, "source_row": source_row,
            "review": {
                "manifest_sha256": source_manifest_sha256, "source_report_sha256": report,
                "mapping_revision": MAPPING_REVISION, "review_ref": review_ref,
            },
        }

    for record in records:
        event, binding = record["event"], record["binding"]
        refused = record["class"] == "historical-incompatible"
        context = event.get("resolved_context") or {}
        yield {
            **base(binding, {
                "raw_line_sha256": sha(record["raw"]), "event_id": event.get("id"),
                "origin_stream_id": event.get("origin_stream_id"),
                "origin_seq": event.get("origin_seq"),
                "validation": "empty-runtime-session" if refused else "current-valid",
                **{key: binding[key] for key in ("source_id", "line", "byte_offset")},
            }, report_sha256),
            "representation": "raw-line",
            "historical_validation": "historical-rejected-current" if refused else "current-valid",
            "raw_line_available": True,
            "raw_line_base64": base64.b64encode(record["raw"]).decode(),
            "original_event": event,
            "original_record_class": {
                "present": "record_class" in event, "value": event.get("record_class"),
            },
            "original_stream_class": {
                "present": "stream_class" in context, "value": context.get("stream_class"),
            },
            "original_payload_digest": {
                "present": "payload_sha256" in event, "sha256": event.get("payload_sha256"),
            },
            "original_record_digest": {
                "present": "record_sha256" in event, "sha256": event.get("record_sha256"),
                "domain": record["domain"], "status": record["record_status"],
            },
        }
    for entry in index:
        for row in entry["rows"]:
            yield {
                **base(entry["binding"], row["report_row"], entry["report_sha256"]),
                "representation": "index-only-material", "raw_line_available": False,
                **dict.fromkeys((
                    "raw_line_base64", "original_event", "original_record_class",
                    "original_stream_class", "original_payload_digest", "original_record_digest",
                )),
                "index_material": {
                    "source_material_sha256": entry["material_sha256"],
                    "row_material": row["row_material"],
                },
            }


def _clock(value, low=None, high=None):
    """A stored time if it is one and lies in order; otherwise None, which never matches."""
    try:
        time = value
        if isinstance(value, str):
            time = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        return time if (low is None or low <= time) and (high is None or time < high) else None
    except (TypeError, ValueError):
        return None


def derive_tables(docs, target: dict, approved_by: str, manifest_sha256: str, stored) -> dict:
    """Every row the import should have written. `stored` gives only the NOT_DERIVED values."""
    held = next(iter(stored["historical_manifest"]), {})
    held_bytes = held.get("manifest_bytes", b"")
    build = None
    if sha(held_bytes) == manifest_sha256:
        build = json.loads(held_bytes).get("importer_build_sha256")
    expires = datetime.fromisoformat(target["expires_at"])
    approved = _clock(held.get("approved_at"), high=expires)
    receipts = {row["ordinal"]: row.get("receipt") for row in stored["historical_receipt"]}
    began = {row["item_id"]: row.get("created_at") for row in stored["evidence_item"]}
    where = {"repo_id": target["target_repo_id"], "run_id": target["import_run_id"]}
    workspace = target["target_workspace_id"]
    tables, entries, previous = {name: [] for name in TABLES}, [], None
    identities = {}
    for ordinal, doc in enumerate(docs):
        data, src, event = canonical(doc), doc["source_row"], doc["original_event"] or {}
        digest = "sha256:" + sha(MATERIAL.encode() + b"\0" + data)
        item_id = "historical:" + sha(f"{manifest_sha256}:{ordinal}".encode())
        entry = "sha256:" + sha(canonical({
            "chain_prev_digest": previous, "chain_seq": ordinal, "digest": digest,
            "item_id": item_id,
        }))
        receipt = receipts.get(ordinal)
        recorded = receipt.get("recorded_at") if isinstance(receipt, dict) else None
        time = _clock(recorded, approved, expires) if approved else None
        recorded = recorded if time else None
        created = began.get(item_id)
        entries.append({"ordinal": ordinal, "content_digest": digest, "event_id": src["event_id"]})
        tables["historical_expected"].append({"manifest_sha256": manifest_sha256, **entries[-1]})
        tables["historical_material"].append({
            "content_digest": digest, "event_id": src["event_id"], "material_bytes": data,
        })
        line = doc["raw_line_available"]
        identities.setdefault(src["event_id"], {
            "event_id": src["event_id"], "repo_id": where["repo_id"], "workspace_id": workspace,
            "source_scope": doc["binding"]["source_repo_id"],
            "origin_stream_id": src["origin_stream_id"], "origin_seq": src["origin_seq"],
            "source_idempotency_key": event.get("idempotency_key"),
            "integrity_domain": LINE_DOMAIN if line else ROW_DOMAIN,
            "integrity_sha256": src["raw_line_sha256" if line else "index_row_sha256"],
        })
        tables["historical_receipt"].append({
            "manifest_sha256": manifest_sha256, "ordinal": ordinal, "content_digest": digest,
            **where, "item_id": item_id, "entry_digest": entry,
            "receipt": {
                "schema_version": "s4-historical-import-receipt/v1",
                "manifest_sha256": manifest_sha256, "ordinal": ordinal, "content_digest": digest,
                "item_id": item_id, "chain_seq": ordinal, "entry_digest": entry,
                "recorded_at": recorded, **NO_CLAIM,
            },
        })
        tables["evidence_item"].append({
            **where, "item_id": item_id, "idempotency_key": item_id,
            "request_digest": digest.removeprefix("sha256:"), "chain_seq": ordinal,
            "chain_prev_digest": previous, "kind": "historical-source/v1",
            "ref": f"historical-material:{digest}", "digest": digest,
            "collector": "historical-import",
            "validity": {
                "basis": "indefinite", "valid_from": recorded, "valid_until": None,
                "component_digests": {},
            },
            "claims": [],
            "provenance": {
                "historical_source": True, "manifest_sha256": manifest_sha256, "ordinal": ordinal,
            },
            "created_at": created if time and created and created <= time else None,
        })
        previous = entry
    cited = doc["review"]
    basis = {
        "source_manifest_sha256": cited["manifest_sha256"], "mapping_revision": MAPPING_REVISION,
        "importer_build_sha256": build, "review_ref": cited["review_ref"],
    }
    tables["historical_identity"] = list(identities.values())
    tables["historical_manifest"] = [{
        "manifest_sha256": manifest_sha256,
        "manifest_bytes": canonical({
            "schema_version": "s4-historical-import-manifest/v1", **target, **basis,
            "entries": entries,
        }),
        **where, "workspace_id": workspace, "importer_role": target["importer_role"],
        "approved_by": approved_by, **basis, "item_count": len(entries),
        "approved_at": approved, "expires_at": expires,
    }]
    return tables


def read_tables(conn, manifest_sha256: str, target: dict, events: list[str]) -> dict:
    """All columns, so a column this script does not know also counts as a difference."""
    from psycopg.rows import dict_row

    values = {
        "manifest": manifest_sha256, "repo": target["target_repo_id"],
        "run": target["import_run_id"], "events": events,
    }
    with conn.cursor(row_factory=dict_row) as cur:
        return {
            name: cur.execute(f"SELECT t.* FROM {query}", values).fetchall()
            for name, (_, query) in TABLES.items()
        } | {"repeated": cur.execute(
            "SELECT DISTINCT event_id FROM work_evidence.historical_expected "
            "WHERE manifest_sha256<>%(manifest)s AND event_id=ANY(%(events)s)", values,
        ).fetchall()}


def _differences(name: str, wanted: dict, found: dict):
    """The names of the fields that differ, never their values."""
    for field in wanted.keys() | found.keys():
        if field not in wanted or field not in found:
            yield f"{name}: unknown or missing field"
            continue
        a, b = wanted[field], found[field]
        if type(a) is type(b) and (
            canonical(a) == canonical(b) if isinstance(a, dict | list) else a == b
        ):
            continue
        yield f"{name}.{field}"
        if field == "material_bytes":
            try:
                yield from _differences("material", json.loads(a), json.loads(b))
            except (ValueError, AttributeError):
                yield "material: unreadable"


def compare(source, index, stored_in, *, review: bytes, target: dict, approved_by: str,
            manifest_sha256: str) -> dict:
    """`stored_in(events)` returns the stored rows; `source` and `index` come from the readers."""
    records, source_manifest_sha256 = source
    reviewed = json.loads(review)
    report_sha256 = reviewed["source_report_sha256"]
    honest = derive_review(records, source_manifest_sha256, index, report_sha256)
    problems = Counter(_differences("review", honest, reviewed))
    problems["review: not canonical"] = canonical(reviewed) != review
    problems["source: unsupported line"] = honest["classes"].get("unsupported", 0)
    problems["source: conflict"] = sum(honest["conflicts"].values())
    problems["source: digest mismatch"] = sum(
        "mismatch" in (r["payload_status"], r["record_status"]) for r in records
    )
    problems["source: index row"] = sum(not entry["sound"] for entry in index)
    docs = list(documents(
        records, index, source_manifest_sha256, report_sha256, f"sha256:{sha(review)}"
    ))
    if not docs or set(target) != TARGET:
        raise ValueError("no source records, or not a target")
    stored = stored_in([doc["source_row"]["event_id"] for doc in docs])
    wanted = derive_tables(docs, target, approved_by, manifest_sha256, stored)
    problems["event is in another import too"] = len(stored.get("repeated", ()))
    rows = {}
    for name, (key, _) in TABLES.items():
        left, right = (
            {tuple(row[column] for column in key): row for row in side[name]}
            for side in (wanted, stored)
        )
        rows[name] = len(stored[name])
        problems[f"{name}: missing row"] = len(left.keys() - right.keys())
        problems[f"{name}: extra row"] = len(right.keys() - left.keys())
        for shared in left.keys() & right.keys():
            problems.update(_differences(name, left[shared], right[shared]))

    def digest(side):
        return sha(canonical(sorted(sha(row.get("material_bytes", b"")) for row in side)))

    gaps = honest["stream_gaps"]
    found = {name: int(count) for name, count in sorted(problems.items()) if count}
    return {
        "match": not found,
        "problems": found,
        "target": {**target, "approved_by": approved_by},
        "lines": len(records),
        "classes": honest["classes"],
        "payload_digest": dict(Counter(r["payload_status"] for r in records)),
        "record_digest": dict(Counter(r["record_status"] for r in records)),
        "exact_copies": honest["exact_duplicate_copies"],
        "stream_gaps": len(gaps),
        "missing_positions": sum(gap["before"] - gap["after"] - 1 for gap in gaps),
        "index_rows": len(docs) - len(records),
        "stored_rows": rows,
        "materials_sha256": {
            "source": digest(wanted["historical_material"]),
            "database": digest(stored["historical_material"]),
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", nargs=3, action="append", required=True,
                        metavar=("REPO_ID", "GIT_DIR", "COMMIT"))
    parser.add_argument("--archive", action="store_true",
                        help="GIT_DIR is an archive of shards; REPO_ID is the owning name to read")
    parser.add_argument("--index", nargs=3, action="append", default=[],
                        metavar=("REPO_ID", "REPORT", "MATERIAL"))
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True, help="the JSON given to prepare")
    parser.add_argument("--approved-by", required=True, help="database role that approved")
    parser.add_argument("--import-manifest-sha256", required=True)
    parser.add_argument("--record-digest-domain", default="unknown",
                        choices=("unknown", "auditctl-central-v1"))
    args = parser.parse_args(argv)
    if any(not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) for _, _, commit in args.source):
        parser.error("--source needs a full commit id")
    import psycopg

    try:
        target = json.loads(args.target.read_bytes())
        source = read_source(args.source, args.record_digest_domain, args.archive)
        index = read_index(
            [(repo, Path(a).read_bytes(), Path(b).read_bytes()) for repo, a, b in args.index]
        )
        with psycopg.connect("") as conn:
            conn.read_only = True
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            result = compare(
                source, index,
                lambda events: read_tables(conn, args.import_manifest_sha256, target, events),
                review=args.review.read_bytes(), target=target, approved_by=args.approved_by,
                manifest_sha256=args.import_manifest_sha256,
            )
    except (psycopg.Error, OSError, LookupError, TypeError, ValueError,
            subprocess.CalledProcessError) as error:
        print(f"comparison did not run: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
