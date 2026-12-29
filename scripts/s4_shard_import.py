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
import time
from pathlib import Path

from scripts.s4_shard_material import import_all
from sprintctl import historical_import_schema as schema

PATIENCE_SECONDS = 5
STATEMENT_SECONDS = 10
# Two references of the storage have no index on the referring side. Without one,
# every deleted row makes PostgreSQL read the whole referring table.
UNDO_INDEXES = {
    "s4_undo_receipt_item": "work_evidence.historical_receipt (repo_id,run_id,item_id)",
    "s4_undo_material_event": "work_evidence.historical_material (event_id)",
}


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
        return {**approved, "state_before": before, "state_after": state(conn),
                "event_ids_elsewhere": _cited(conn, digest)[1]}


def run_import(conn, digest: str, materials: list[bytes], *, dry_run: bool = False) -> dict:
    with conn.transaction(force_rollback=dry_run):
        repeat = bool(materials) and _one(
            conn, "SELECT work_evidence.historical_import_receipt(%s,%s) IS NOT NULL",
            (digest, len(materials) - 1),
        )[0]
        receipts = import_all(conn, digest, materials)
    return {"records": len(receipts), "already_imported": repeat, "receipts": receipts}


def _cited(conn, digest: str, written: str = "true") -> tuple[dict, dict]:
    """Rows of Work that name this import, and rows that name an event id in it.

    Two counts for each table. An event id belongs to the event, so rows may have
    named it before the import. Everything else exists only because of the import.
    `written` is a condition on when a row `r` was written.
    """
    from psycopg import sql

    imported, events = {}, {}
    for (table,) in _all(
        conn, "SELECT relname FROM pg_class WHERE relkind IN ('r','p') "
        "AND relnamespace='work'::regnamespace ORDER BY relname"
    ):
        rows = sql.SQL(written)
        if table == "evidence_item":  # not the import's own items, nor what the importer wrote
            rows += sql.SQL(
                " AND r.kind<>'historical-source/v1' AND (r.repo_id,r.run_id) NOT IN (SELECT "
                "repo_id,run_id FROM work_evidence.historical_manifest WHERE manifest_sha256={})"
            ).format(digest)
        # Each row is read once and looked up in two hashed lists, so the time
        # follows the size of Work and not the size of the import.
        found = _all(conn, sql.SQL(
            "SELECT count(*) FILTER (WHERE named.import),count(*) FILTER (WHERE named.event) "
            "FROM work.{1} r CROSS JOIN LATERAL (SELECT "
            "bool_or(m[1] IN (SELECT split_part(content_digest,':',2) "
            "FROM work_evidence.historical_expected WHERE manifest_sha256={0} "
            "UNION ALL SELECT split_part(v,':',2) FROM work_evidence.historical_receipt, "
            "unnest(ARRAY[item_id,entry_digest]) v WHERE manifest_sha256={0} "
            "UNION ALL SELECT {0})) AS import, "
            "bool_or(m[1] IN (SELECT event_id FROM work_evidence.historical_expected "
            "WHERE manifest_sha256={0})) AS event FROM regexp_matches(to_jsonb(r)::text,"
            "'[0-9a-f]{{64}}|ad:[0-9A-HJKMNP-TV-Z]{{26}}','g') m) named WHERE {2}"
        ).format(digest, sql.Identifier(table), rows))[0]
        for count, where in zip(found, (imported, events), strict=True):
            if count:
                where[table] = count
    return imported, events


def _hold_tables(conn) -> None:
    """Let nothing in Work or the import storage be written until the undo has ended.

    All or nothing and without waiting, so this cannot be part of a deadlock.
    """
    tables = ", ".join(row[0] for row in _all(
        conn, "SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n "
        "ON n.oid=c.relnamespace WHERE n.nspname IN ('work','work_evidence') "
        "AND c.relkind IN ('r','p') ORDER BY n.nspname,c.relname"
    ))
    conn.execute(f"LOCK TABLE {tables} IN SHARE ROW EXCLUSIVE MODE NOWAIT")


def undo(conn, digest: str, **options) -> dict:
    """Remove one approved manifest and everything imported under it, or nothing."""
    from psycopg.errors import LockNotAvailable

    # Work can hold a million rows, and reading them all takes long. So that is
    # done before anything is locked, for every row whose transaction had ended
    # by then. The rest, later rows included, are read under the lock.
    with conn.transaction():
        _prepare(conn)
        _need(_all(conn, "SELECT 1 FROM work_evidence.historical_manifest "
                   "WHERE manifest_sha256=%s", (digest,)), "no such import")
        oldest = _one(conn, "SELECT pg_snapshot_xmin(pg_current_snapshot())::xid::text")[0]
        earlier = _cited(conn, digest, f"age(r.xmin)>age('{int(oldest)}'::xid)")
    options["searched"] = oldest, earlier
    until = time.monotonic() + PATIENCE_SECONDS
    while True:
        try:
            return _undo(conn, digest, **options)
        except LockNotAvailable:
            _need(time.monotonic() < until, "the database is busy; run the command again")
            time.sleep(0.05)


def _undo(conn, digest: str, *, searched: tuple, expect_state: str | None = None,
          allow_event_ids: dict | None = None, dry_run: bool = False,
          statement_seconds: int = STATEMENT_SECONDS) -> dict:
    """The storage refuses every deletion, so its owner suspends those guards inside
    this transaction. Nobody else ever sees them suspended.
    """
    with conn.transaction(force_rollback=dry_run):
        # Statements after the lock must see what was committed before it.
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        _prepare(conn)
        # Give up on a row lock before PostgreSQL looks for a deadlock and ends
        # the service's transaction, and do not hold up the service for long.
        conn.execute("SET LOCAL lock_timeout='500ms'")
        conn.execute("SELECT set_config('statement_timeout',%s,true)", (f"{statement_seconds}s",))
        _hold_tables(conn)
        found = _all(
            conn, "SELECT repo_id,run_id FROM work_evidence.historical_manifest "
            "WHERE manifest_sha256=%s", (digest,)
        )
        _need(found, "no such import")
        repo_id, run_id = found[0]
        # A row that was changed or removed since the search counts there too, so
        # it can only cause a refusal. The next run then sees it as it is.
        oldest, earlier = searched
        later = _cited(conn, digest, f"age(r.xmin)<=age('{int(oldest)}'::xid)")
        imported, events = (
            {table: a.get(table, 0) + b.get(table, 0) for table in sorted({*a, *b})}
            for a, b in zip(earlier, later, strict=True)
        )
        _need(not imported, "other records name the imported ones: " + json.dumps(imported))
        _need(events == (allow_event_ids or {}),
              "other records name imported event ids: " + json.dumps(events))
        guards = [(f"work_evidence.{name}", "immutable_row") for name in schema.TABLES
                  if name != "import_policy"]
        guards.append(("work.evidence_item", "sprintctl_historical_guard_row"))
        before = state(conn)
        for name, columns in UNDO_INDEXES.items():
            conn.execute(f"CREATE INDEX {name} ON {columns}")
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
                 "FROM work_evidence.historical_expected WHERE manifest_sha256=%s EXCEPT "
                 "SELECT event_id FROM work_evidence.historical_material)", (digest,)),
                ("work.evidence_item", "(repo_id,run_id)=(%s,%s)", (repo_id, run_id)),
                ("work_evidence.historical_expected", "manifest_sha256=%s", (digest,)),
                ("work_evidence.historical_manifest_close", "manifest_sha256=%s", (digest,)),
                ("work_evidence.historical_manifest", "manifest_sha256=%s", (digest,)),
            )
        }
        for table, guard in guards:
            conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER {guard}")
        after = state(conn)
        # Late, because from here until the commit nobody else can read these tables.
        for name in UNDO_INDEXES:
            conn.execute(f"DROP INDEX work_evidence.{name}")
        _prepare(conn)  # the storage is back, exactly as installed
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
            step.add_argument("--allow-event-ids", type=json.loads, metavar="JSON",
                              help="event_ids_elsewhere, as `approve` printed it: rows that "
                              "named these events before the import; any other count refuses")
            step.add_argument("--statement-seconds", type=int, default=STATEMENT_SECONDS,
                              choices=range(1, 601), metavar="1-600",
                              help="give up if one statement takes longer; writes to Work wait "
                              "all that time (default %(default)s)")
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
                result = undo(conn, digest, expect_state=args.expect_state,
                              allow_event_ids=args.allow_event_ids, dry_run=args.dry_run,
                              statement_seconds=args.statement_seconds)
    except Refused as error:
        print(f"refused, nothing changed: {error}", file=sys.stderr)
        return 1
    except psycopg.errors.LockNotAvailable:
        print("refused, nothing changed: the database is busy; run the command again",
              file=sys.stderr)
        return 1
    except psycopg.errors.QueryCanceled:
        print("refused, nothing changed: a statement took too long; see --statement-seconds",
              file=sys.stderr)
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
