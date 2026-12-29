"""Turn auditctl shards at pinned Git commits into reviewed import material.

    names    list the owning names in an archive of shards, one manifest for each
    freeze   copy the shard files out of Git and write the source manifest
    (auditctl 0.4.0 `source-diagnostics` then writes source-report.json)
    review   write review.json: classes, digest status and stream gaps to read
    prepare  after review, write materials.jsonl and import-manifest.json

Steps and the comparison afterwards: docs/guides/s4-evidence-rehearsal.md.
No database, network or live import. The directory holds record text, so keep it
private; the printed output is counts and digests only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path

from sprintctl import historical_import, historical_source, index_source_material
from sprintctl.historical_source import (
    HistoricalSourceError,
    _canonical,
    _fields,
    _need,
    _sha,
    prepare_raw_line,
)
from sprintctl.index_source_material import prepare_index_material_batch

MAPPING_REVISION = "s4-shard-material/v1"
SHARD = re.compile(r"_artifacts/(?:[^/]+/)*audit/[^/]+\.ndjson")
# sources/<installation>/<store>/<path in the store>. The directory that holds
# `audit` is the owning name; the installation and store only say who copied it.
ARCHIVED = re.compile(
    r"sources/[^/]+/[^/]+/(?:[^/]+/)*_artifacts/(?:[^/]+/)*(?P<name>[^/]+)/audit/[^/]+\.ndjson"
)
MAX_LINES = 100_000  # of one manifest, in auditctl and in the import storage
SOURCE_ID = re.compile(r"(?P<repo>[^@]+)@(?P<commit>[0-9a-f]{40}|[0-9a-f]{64}):(?P<path>.+)")
LINE = re.compile(rb"[^\r\n]*(?:\r\n|\r|\n)")
CURRENT = "current-valid"
INCOMPATIBLE = "historical-incompatible"
NO_POSITION = "legacy-no-position"
UNSUPPORTED = "unsupported"
TARGET_FIELDS = {
    "target_repo_id", "target_workspace_id", "import_run_id",
    "import_run_principal_id", "importer_role", "expires_at",
}


def _git(repo: str, *args: str) -> bytes:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True).stdout


def _private(path: Path, data: bytes) -> None:
    path.touch(mode=0o600)
    path.write_bytes(data)


def _blob_id(data: bytes, commit: str) -> str:
    algorithm = hashlib.sha1 if len(commit) == 40 else hashlib.sha256
    return algorithm(b"blob %d\0" % len(data) + data).hexdigest()


def _lines(raw: bytes) -> list[bytes]:
    lines = LINE.findall(raw)
    _need(b"".join(lines) == raw, "shard lacks a final newline")
    return lines


def _tree(git_dir: str, commit: str, top: str) -> list[tuple[str, str, str]]:
    """(path, mode, blob) of every file below one top directory of a commit."""
    found = []
    for item in _git(git_dir, "ls-tree", "-r", "-z", commit, "--", top).split(b"\0"):
        if item:
            meta, path = item.split(b"\t", 1)
            mode, _, blob = meta.decode().split()
            found.append((path.decode(), mode, blob))
    return found


def archive_names(git_dir: str, commit: str) -> dict[str, list[tuple[str, str, str]]]:
    """The archived shards of every owning name. A shard without one stops the freeze."""
    names: dict[str, list] = {}
    for entry in _tree(git_dir, commit, "."):
        if entry[0].lower().endswith(".ndjson"):
            match = ARCHIVED.fullmatch(entry[0])
            _need(match is not None, "archive holds a shard without an owning name")
            names.setdefault(match["name"], []).append(entry)
    _need(names, "no shards in the archive")
    return dict(sorted(names.items()))


def _without_copies(git_dir: str, entries: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """Whole files that hold every distinct line exactly once.

    An archive keeps the same shard from several checkouts, often a shorter, older
    copy. Longest first, a file is taken only if it adds a line. Files are never cut,
    so two files that share only some of their lines cannot be used and are refused.
    """
    lines = {path: [_sha(line) for line in _lines(_git(git_dir, "cat-file", "blob", blob))]
             for path, _, blob in entries}
    held: set[str] = set()
    taken = set()
    for path in sorted(lines, key=lambda path: (-len(lines[path]), path)):
        new = set(lines[path]) - held
        if new:
            _need(len(new) == len(lines[path]), "archived shards repeat some lines, not whole files")
            held |= new
            taken.add(path)
    return [entry for entry in entries if entry[0] in taken]


def freeze(
    sources: Sequence[Sequence[str]], out: Path, digest_domain: str, *, archive: bool = False
) -> dict:
    """Copy every shard at each pinned commit; the manifest names commit and path.

    With `archive`, the one source is an archive of shards and its repo_id is the
    owning name to take. Every distinct line of that name is frozen once.
    """
    _need(not archive or len(sources) == 1, "an archive needs one manifest per owning name")
    out.mkdir(mode=0o700)
    (out / "shards").mkdir(mode=0o700)
    entries, other, copies = [], 0, 0
    for repo_id, git_dir, commit in sorted(sources):
        if archive:
            files = archive_names(git_dir, commit).get(repo_id, [])
            chosen = _without_copies(git_dir, files)
            copies = len(files) - len(chosen)
        else:
            files = _tree(git_dir, commit, "_artifacts")
            chosen = [entry for entry in files if SHARD.fullmatch(entry[0])]
            other += sum(path.endswith(".ndjson") for path, _, _ in files) - len(chosen)
        for name, mode, blob in chosen:
            _need(mode in ("100644", "100755"), "shard is not a regular file")
            data = _git(git_dir, "cat-file", "blob", blob)
            source_id = f"{repo_id}@{commit}:{name}"
            _need(
                SOURCE_ID.fullmatch(source_id) is not None and _blob_id(data, commit) == blob,
                "need a full commit id and matching blob",
            )
            if not data:
                continue
            local = f"shards/{len(entries):05d}.ndjson"
            _private(out / local, data)
            entries.append({
                "source_id": source_id, "source_repo_id": repo_id, "scope": "committed-shard",
                "path": local, "byte_count": len(data), "line_count": len(_lines(data)),
                "sha256": _sha(data), "record_digest_domain": digest_domain,
            })
    _need(
        len({entry["source_id"] for entry in entries}) == len(entries) > 0,
        "no shards, or a source given twice",
    )
    lines = sum(entry["line_count"] for entry in entries)
    _need(lines <= MAX_LINES, f"more than {MAX_LINES} lines for one manifest")
    manifest = _canonical(
        {"schema_version": "auditctl-source-snapshot-manifest/v1", "sources": entries}
    )
    _private(out / "source-manifest.json", manifest)
    return {
        "source_manifest_sha256": _sha(manifest),
        "files": len(entries),
        "lines": lines,
        "ndjson_files_outside_audit": other,
        **({"archive_files_without_new_lines": copies} if archive else {}),
    }


def _load(directory: Path, manifest_sha256: str):
    """The frozen lines, each beside the row auditctl reported for it."""
    raw_manifest = (directory / "source-manifest.json").read_bytes()
    _need(_sha(raw_manifest) == manifest_sha256, "source manifest digest mismatch")
    raw_report = (directory / "source-report.json").read_bytes()
    report = json.loads(raw_report)
    _need(
        report["schema_version"] == "auditctl-source-diagnostics/v1"
        and report["manifest_sha256"] == manifest_sha256,
        "source report belongs to another manifest",
    )
    rows = iter(report["records"])
    records = []
    for source in json.loads(raw_manifest)["sources"]:
        data = (directory / source["path"]).read_bytes()
        _need(_sha(data) == source["sha256"], "frozen shard changed")
        pin = SOURCE_ID.fullmatch(source["source_id"])
        blob = _blob_id(data, pin["commit"])
        offset = 0
        for number, raw in enumerate(_lines(data), 1):
            binding = {
                "stream_state": "committed_shard", "source_repo_id": source["source_repo_id"],
                "source_id": source["source_id"], "source_sha256": source["sha256"],
                "line": number, "byte_offset": offset, "shard_path": pin["path"],
                "git_commit": pin["commit"], "git_blob": blob,
            }
            records.append((raw, binding, next(rows, None), source["record_digest_domain"]))
            offset += len(raw)
    _need(
        next(rows, None) is None
        and all(
            row is not None and row["raw_line_sha256"] == _sha(raw)
            and all(row[key] == binding[key] for key in ("source_id", "line", "byte_offset"))
            for raw, binding, row, _ in records
        ),
        "source report does not cover the frozen lines exactly",
    )
    return records, report, _sha(raw_report)


def _class(raw: bytes, row: dict) -> str:
    if row["event_id"] is None:
        return UNSUPPORTED
    # The store keeps this key as text; auditctl's strict preflight wants a non-empty string.
    key = json.loads(raw).get("idempotency_key", "none")
    if not isinstance(key, str) or not key.strip():
        return UNSUPPORTED
    if row["validation"] == "empty-runtime-session" and row["origin_stream_id"] is not None:
        return INCOMPATIBLE
    if row["validation"] == "current-valid":
        return CURRENT if row["origin_stream_id"] is not None else NO_POSITION
    return UNSUPPORTED


def _cited(manifest_sha256: str, report_sha256: str, review_ref: str) -> dict:
    return {
        "manifest_sha256": manifest_sha256, "source_report_sha256": report_sha256,
        "mapping_revision": MAPPING_REVISION, "review_ref": review_ref,
    }


def _index_materials(index, manifest_sha256: str, review_ref: str) -> list[bytes]:
    """Surviving index rows with every stored value, each citing its own auditctl report."""
    return [
        material
        for repo_id, report, carrier in index
        for material in prepare_index_material_batch(
            carrier_raw=carrier, expected_carrier_sha256=_sha(carrier),
            report_raw=report, expected_report_sha256=_sha(report), source_repo_id=repo_id,
            review=_cited(manifest_sha256, _sha(report), review_ref),
        )
    ]


def review(directory: Path, manifest_sha256: str, index: Sequence[tuple]) -> tuple[bytes, dict]:
    """What a reviewer must accept. The same inputs always give the same bytes.

    `index` holds (repo_id, report, material): auditctl's index-source-preflight
    report and the index-source-material made from it.
    """
    records, report, report_sha256 = _load(directory, manifest_sha256)
    index = sorted(index, key=lambda entry: (entry[0], _sha(entry[1])))
    gaps = report["stream_gaps"]
    seen = set()
    for material in _index_materials(index, manifest_sha256, "not reviewed yet"):
        row = json.loads(material)["source_row"]
        position = row["origin_stream_id"], row["origin_seq"]
        _need(
            position not in seen
            and any(
                gap["origin_stream_id"] == position[0] and gap["after"] < position[1] < gap["before"]
                for gap in gaps
            ),
            "index row is repeated or its position is not missing",
        )
        seen.add(position)
    value = {
        "schema_version": "s4-shard-review/v1",
        "mapping_revision": MAPPING_REVISION,
        "source_manifest_sha256": manifest_sha256,
        "source_report_sha256": report_sha256,
        "lines": len(records),
        "classes": dict(Counter(_class(raw, row) for raw, _, row, _ in records)),
        "exact_duplicate_copies": report["exact_duplicate_copies"],
        "conflicts": {
            key: report[key]
            for key in (
                "event_identity_conflicts", "producer_tuple_conflicts", "idempotency_key_conflicts",
            )
        },
        "stream_gaps": gaps,
        "index_rows": [
            {
                "source_repo_id": repo_id, "report_sha256": _sha(preflight),
                "material_sha256": _sha(carrier), "rows": len(json.loads(carrier)["rows"]),
            }
            for repo_id, preflight, carrier in index
        ],
    }
    summary = {
        **value,
        "stream_gaps": len(gaps),
        "missing_positions": sum(gap["before"] - gap["after"] - 1 for gap in gaps),
        "index_rows": len(seen),
    }
    return _canonical(value), summary


def keep_index(directory: Path, index: Sequence[tuple]) -> None:
    """Keep the auditctl files by digest; review.json names them."""
    (directory / "index").mkdir(mode=0o700, exist_ok=True)
    for _, *artifacts in index:
        for data in artifacts:
            _private(directory / "index" / f"{_sha(data)}.json", data)


def _build_sha256() -> str:
    """The exact code that shapes material and manifest."""
    modules = (historical_source, historical_import, index_source_material)
    files = [Path(__file__), *(Path(module.__file__) for module in modules)]
    return _sha(_canonical([_sha(path.read_bytes()) for path in files]))


def prepare(
    directory: Path, manifest_sha256: str, review_sha256: str, target: dict
) -> tuple[list[bytes], bytes, str]:
    """Material in source order, then index rows, plus the import manifest."""
    reviewed = (directory / "review.json").read_bytes()
    _need(_sha(reviewed) == review_sha256, "review digest mismatch")
    index = [
        (entry["source_repo_id"], *(
            (directory / "index" / f"{entry[key]}.json").read_bytes()
            for key in ("report_sha256", "material_sha256")
        ))
        for entry in json.loads(reviewed)["index_rows"]
    ]
    expected, summary = review(directory, manifest_sha256, index)
    _need(expected == reviewed, "review does not match the frozen source")
    _need(UNSUPPORTED not in summary["classes"], "source has lines without a supported class")
    _need(not any(summary["conflicts"].values()), "source has conflicting identities")
    _fields(target, TARGET_FIELDS)
    binding = _cited(manifest_sha256, summary["source_report_sha256"], f"sha256:{review_sha256}")
    records, _, _ = _load(directory, manifest_sha256)
    materials = [
        prepare_raw_line(
            raw=raw, binding=where, review=binding, source_row=row, record_digest_domain=domain
        )
        for raw, where, row, domain in records
    ]
    materials += _index_materials(index, manifest_sha256, binding["review_ref"])
    manifest, digest = historical_import.prepare_manifest(
        basis={
            **target,
            "source_manifest_sha256": manifest_sha256,
            "mapping_revision": MAPPING_REVISION,
            "importer_build_sha256": _build_sha256(),
            "review_ref": binding["review_ref"],
        },
        materials=materials,
    )
    return materials, manifest, digest


def import_all(conn, manifest_sha256: str, materials: Iterable[bytes]) -> list[dict]:
    """Import an approved manifest as its importer, all of it or nothing.

    One transaction: an interruption leaves no prefix behind. A repeat returns
    the first receipts and writes nothing.
    """
    with conn.transaction():
        return [
            next(iter(conn.execute(
                "SELECT work_evidence.import_historical_material(%s,%s,%s,%s) AS receipt",
                (manifest_sha256, ordinal, historical_source.content_digest(raw), raw),
            ).fetchone().values()))
            for ordinal, raw in enumerate(materials)
        ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    step = commands.add_parser("names")
    step.add_argument("archive", nargs=2, metavar=("GIT_DIR", "COMMIT"))
    step = commands.add_parser("freeze")
    step.add_argument("--archive", action="store_true",
                      help="GIT_DIR is an archive of shards; REPO_ID is the owning name to take")
    step.add_argument("--source", nargs=3, action="append", required=True,
                      metavar=("REPO_ID", "GIT_DIR", "COMMIT"))
    step.add_argument("--record-digest-domain", default="unknown",
                      choices=("unknown", "auditctl-central-v1"))
    step.add_argument("directory", type=Path)
    for name in ("review", "prepare"):
        step = commands.add_parser(name)
        step.add_argument("--source-manifest-sha256", required=True)
        if name == "review":
            step.add_argument("--index", nargs=3, action="append", default=[],
                              metavar=("REPO_ID", "REPORT", "MATERIAL"))
        else:
            step.add_argument("--review-sha256", required=True)
            step.add_argument("--target", type=Path, required=True, help="JSON import target")
        step.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "names":
            result = {name: len(files) for name, files in archive_names(*args.archive).items()}
        elif args.command == "freeze":
            result = freeze(
                args.source, args.directory, args.record_digest_domain, archive=args.archive
            )
        elif args.command == "review":
            index = [
                (repo_id, Path(report).read_bytes(), Path(material).read_bytes())
                for repo_id, report, material in args.index
            ]
            data, result = review(args.directory, args.source_manifest_sha256, index)
            keep_index(args.directory, index)
            _private(args.directory / "review.json", data)
            result = {"review_sha256": _sha(data), **result}
        else:
            materials, manifest, digest = prepare(
                args.directory, args.source_manifest_sha256, args.review_sha256,
                json.loads(args.target.read_bytes()),
            )
            # Canonical JSON escapes newlines, so one material is one line.
            _private(args.directory / "materials.jsonl", b"".join(m + b"\n" for m in materials))
            _private(args.directory / "import-manifest.json", manifest)
            result = {"import_manifest_sha256": digest, "materials": len(materials)}
    except HistoricalSourceError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print(f"refused: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
