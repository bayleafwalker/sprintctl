"""Approve, import and walk back one prepared shard manifest in PostgreSQL.

    python scripts/s4_shard_import.py approve WORK_DIR --import-manifest-sha256 DIGEST
    python scripts/s4_shard_import.py import  WORK_DIR --import-manifest-sha256 DIGEST
    python scripts/s4_shard_import.py undo    --import-manifest-sha256 DIGEST --expect-state STATE

`approve` and `undo` connect as the role that owns the storage, `import` as the
importer. Each is one transaction, and `--dry-run` does the same work and then
rolls it back. The connection comes from libpq's own environment, so no secret
is an argument. Only counts and digests are printed. Exit status 0 means done.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from scripts.s4_shard_material import import_all
from sprintctl import historical_import_schema as schema


class Refused(Exception):
    """Nothing was changed."""


def _need(condition, reason: str) -> None:
    if not condition:
        raise Refused(reason)


def _all(conn, query, params=None) -> list[tuple]:
    from psycopg.rows import tuple_row

    with conn.cursor(row_factory=tuple_row) as cur:
        return cur.execute(query, params).fetchall()


def _one(conn, query, params=None) -> tuple:
    return _all(conn, query, params)[0]


def _prepare(conn) -> None:
    conn.execute("SET LOCAL search_path=work")
    conn.execute("SET LOCAL timezone='UTC'")
    conn.execute("SET LOCAL lock_timeout='3s'")
    with conn.cursor() as cur:
        found = schema.inspect_catalog(cur)
    _need(found["available"] and found["complete"], "import storage is missing or altered")


def state(conn) -> str:
    """One digest over every row that any import has written, in every table."""
    tables = [(f"work_evidence.{name}", "true") for name in schema.TABLES]
    tables.append(("work.evidence_item", "kind='historical-source/v1'"))
    return hashlib.sha256("".join(
        _one(conn, "SELECT encode(sha256(convert_to(coalesce(string_agg(h,'' ORDER BY h),''),"
             "'UTF8')),'hex') FROM (SELECT encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),"
             f"'hex') COLLATE \"C\" AS h FROM {table} t WHERE {rows}) hashes")[0]
        for table, rows in tables
    ).encode()).hexdigest()


def approve(conn, manifest: bytes, digest: str, *, dry_run: bool = False) -> dict:
    """Approve a manifest none of whose events is already in another one."""
    with conn.transaction(force_rollback=dry_run):
        _prepare(conn)
        # No second approval can slip in between this check and the insert.
        conn.execute("LOCK TABLE work_evidence.historical_expected IN SHARE ROW EXCLUSIVE MODE")
        events = [entry["event_id"] for entry in json.loads(manifest)["entries"]]
        repeated = _one(
            conn, "SELECT count(DISTINCT event_id) FROM work_evidence.historical_expected "
            "WHERE manifest_sha256<>%s AND event_id=ANY(%s)", (digest, events),
        )[0]
        _need(not repeated, f"{repeated} events are already in another import; undo that one first")
        before = state(conn)
        approved = _one(
            conn, "SELECT work_evidence.approve_historical_manifest(%s,%s)", (manifest, digest)
        )[0]
        return {**approved, "state_before": before, "state_after": state(conn)}


def run_import(conn, digest: str, materials: list[bytes], *, dry_run: bool = False) -> dict:
    with conn.transaction(force_rollback=dry_run):
        repeat = bool(materials) and _one(
            conn, "SELECT work_evidence.historical_import_receipt(%s,%s) IS NOT NULL",
            (digest, len(materials) - 1),
        )[0]
        receipts = import_all(conn, digest, materials)
    return {"records": len(receipts), "already_imported": repeat, "receipts": receipts}


def _cited(conn, digest: str, repo_id: str, run_id: str) -> dict:
    """Tables with rows outside this import that hold a digest of its records, with counts."""
    from psycopg import sql

    found = {}
    for (table,) in _all(
        conn, "SELECT relname FROM pg_class WHERE relkind='r' "
        "AND relnamespace='work'::regnamespace ORDER BY relname"
    ):
        rows = sql.SQL("SELECT * FROM work.{}").format(sql.Identifier(table))
        if table == "evidence_item":
            rows += sql.SQL(" WHERE (repo_id,run_id)<>({},{})").format(repo_id, run_id)
        count = _one(conn, sql.SQL(
            "SELECT count(*) FROM ({}) t WHERE EXISTS(SELECT 1 FROM "
            "regexp_matches(to_jsonb(t)::text,'[0-9a-f]{{64}}','g') m "
            "JOIN work_evidence.historical_receipt r ON r.manifest_sha256={} "
            "AND m[1] IN (split_part(r.item_id,':',2),split_part(r.content_digest,':',2),"
            "split_part(r.entry_digest,':',2)))"
        ).format(rows, digest))[0]
        if count:
            found[table] = count
    return found


def undo(conn, digest: str, *, expect_state: str | None = None, dry_run: bool = False) -> dict:
    """Remove one approved manifest and everything imported under it, or nothing.

    The storage refuses every deletion, so its owner suspends those guards inside
    this transaction. Nobody else ever sees them suspended.
    """
    with conn.transaction(force_rollback=dry_run):
        _prepare(conn)
        found = _all(
            conn, "SELECT repo_id,run_id FROM work_evidence.historical_manifest "
            "WHERE manifest_sha256=%s", (digest,)
        )
        _need(found, "no such import")
        repo_id, run_id = found[0]
        cited = _cited(conn, digest, repo_id, run_id)
        _need(not cited, "other records name the imported ones: " + json.dumps(cited))
        guards = [(f"work_evidence.{name}", "immutable_row") for name in schema.TABLES
                  if name != "import_policy"]
        guards.append(("work.evidence_item", "sprintctl_historical_guard_row"))
        for table, _ in guards:
            conn.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
        before = state(conn)
        for table, guard in guards:
            conn.execute(f"ALTER TABLE {table} DISABLE TRIGGER {guard}")
        removed = {
            table: conn.execute(f"DELETE FROM {table} t WHERE {rows}", values).rowcount
            for table, rows, values in (
                ("work_evidence.historical_receipt", "manifest_sha256=%s", (digest,)),
                ("work_evidence.historical_material", "content_digest IN (SELECT content_digest "
                 "FROM work_evidence.historical_expected WHERE manifest_sha256=%s)", (digest,)),
                # Another import made without `approve` may share an event.
                ("work_evidence.historical_identity", "event_id IN (SELECT event_id "
                 "FROM work_evidence.historical_expected WHERE manifest_sha256=%s) AND NOT EXISTS("
                 "SELECT 1 FROM work_evidence.historical_material m WHERE m.event_id=t.event_id)",
                 (digest,)),
                ("work.evidence_item", "(repo_id,run_id)=(%s,%s)", (repo_id, run_id)),
                ("work_evidence.historical_expected", "manifest_sha256=%s", (digest,)),
                ("work_evidence.historical_manifest_close", "manifest_sha256=%s", (digest,)),
                ("work_evidence.historical_manifest", "manifest_sha256=%s", (digest,)),
            )
        }
        for table, guard in guards:
            conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER {guard}")
        _prepare(conn)  # the guards are back, exactly as installed
        after = state(conn)
        _need(expect_state in (None, after), "the result is not the expected state")
        return {"removed": removed, "state_before": before, "state_after": after}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("approve", "import", "undo"):
        step = commands.add_parser(name)
        if name != "undo":
            step.add_argument("directory", type=Path)
        else:
            step.add_argument("--expect-state", help="state_before, as `approve` printed it; "
                              "any other result is rolled back")
        step.add_argument("--import-manifest-sha256", required=True)
        step.add_argument("--dry-run", action="store_true", help="do it, report, and roll back")
    args = parser.parse_args(argv)
    import psycopg
    from psycopg.rows import dict_row

    digest = args.import_manifest_sha256
    try:
        with psycopg.connect("", autocommit=True, row_factory=dict_row) as conn:
            if args.command == "approve":
                manifest = (args.directory / "import-manifest.json").read_bytes()
                result = approve(conn, manifest, digest, dry_run=args.dry_run)
            elif args.command == "import":
                lines = (args.directory / "materials.jsonl").read_bytes().split(b"\n")
                _need(lines.pop() == b"" and lines, "materials.jsonl is incomplete")
                entries = json.loads((args.directory / "import-manifest.json").read_bytes())["entries"]
                _need(len(lines) == len(entries), "materials and manifest differ in length")
                result = run_import(conn, digest, lines, dry_run=args.dry_run)
                receipts = json.dumps(result.pop("receipts"), sort_keys=True).encode()
                result["receipts_sha256"] = hashlib.sha256(receipts).hexdigest()
            else:
                result = undo(conn, digest, expect_state=args.expect_state, dry_run=args.dry_run)
    except Refused as error:
        print(f"refused, nothing changed: {error}", file=sys.stderr)
        return 1
    except psycopg.Error as error:
        # The server's text can hold record content.
        print(f"failed: {type(error).__name__}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"refused, nothing changed: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps({"dry_run": args.dry_run, **result}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
