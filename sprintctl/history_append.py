"""Add one repository's older history beside the rows it already has.

``remote-backfill`` copies a repository into a database that has none of its
rows. ``--append`` is for the other case: the repository moved without its
history and has been in use since. Every row gets a new id and keeps its dates;
sprints and items also keep their UUIDs, which is how a repeat is recognised.

Two kinds of event are added. Each appended item gets one that gives its old
number. One receipt gives the old and new id of every row, for the later check
and for the undo.

Unlike ``import_ndjson`` this never sets an identity sequence. The destination
is in use, and a value read before another session commits would move the
sequence back.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from . import contracts, pg

ACTOR = "remote-backfill"
SOURCE_FORMAT = "sprintctl-repository-history/v1"
# These reject a DELETE, so an append that wrote one cannot be undone.
_APPEND_ONLY = ("work_release", "release_commit", "work_decision", "work_legacy_evidence")


class HistoryAppendError(ValueError):
    """The append, check or undo was refused; nothing was written."""


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat() if value.tzinfo else value.isoformat()
    if isinstance(value, (date, UUID)):
        return str(value)
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _digest(value: Any) -> str:
    encoded = json.dumps(_plain(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def read_source(conn: Any, repo_id: str) -> dict:
    """One repository's rows from one read-only snapshot, with what a copy leaves out."""
    conn.read_only = True
    conn.isolation_level = pg.psycopg.IsolationLevel.REPEATABLE_READ
    records = pg.export_from_postgres(conn, repo_id)
    counts = pg.backfill_repo_row_counts(conn, repo_id)
    if sum(counts.values()) != len(records):
        raise HistoryAppendError("the rows read from the source do not add up to its row counts")
    return {"format": SOURCE_FORMAT, "repo_id": repo_id, "source_counts": counts,
            "not_copied": pg.uncopied_row_counts(conn, repo_id),
            "source_digest": _digest(records), "records": records}


def write_source_file(source: dict, path: str) -> None:
    """Store a source where its database cannot be reached. The file holds record contents."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as out:
        json.dump(_plain(source), out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())


def read_source_file(path: str, repo_id: str) -> dict:
    with open(path, encoding="utf-8") as stream:
        source = json.load(stream)
    if not isinstance(source, dict) or source.get("format") != SOURCE_FORMAT:
        raise HistoryAppendError("the source file is not one that remote-backfill --export-file wrote")
    if source["repo_id"] != repo_id:
        raise HistoryAppendError(f"the source file holds {source['repo_id']!r}, not {repo_id!r}")
    if _digest(source["records"]) != source["source_digest"]:
        raise HistoryAppendError("the source file is damaged: its content digest differs")
    return source


def _uuids(records: list[dict]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {"sprint": [], "work_item": []}
    for record in records:
        if record["table"] in found:
            value = record["data"].get("aggregate_uuid")
            if value is None:
                raise HistoryAppendError(
                    f"{record['table']} {record['data'].get('id')} has no aggregate_uuid at the source, "
                    "so a repeat could not be recognised; migrate the source to schema 4 first"
                )
            found[record["table"]].append(str(value))
    return found


def _check_references(records: list[dict]) -> None:
    """Refuse a row whose parent is not in the copy: its old id may be another row's here."""
    known: dict[str, set[int]] = {}
    for record in records:
        if record["data"].get("id") is not None:
            known.setdefault(record["table"], set()).add(int(record["data"]["id"]))
    for record in records:
        for column, parent in pg._IMPORT_FK_COLUMNS.get(record["table"], []):
            value = record["data"].get(column)
            if value is not None and int(value) not in known.get(parent, set()):
                raise HistoryAppendError(
                    f"{record['table']} {record['data'].get('id')} names {parent} {value}, "
                    "which the source does not have for this repository"
                )


def _check_sequences(cur: Any) -> None:
    for table in pg._IDENTITY_TABLES:
        # The maximum is read first: ids taken in between only raise the sequence.
        cur.execute(f"SELECT max(id) AS n FROM {table}")  # noqa: S608
        highest = cur.fetchone()["n"]
        cur.execute("SELECT pg_sequence_last_value(pg_get_serial_sequence(%s, 'id')::regclass) AS n", (table,))
        last = cur.fetchone()["n"]
        if highest is not None and (last is None or last < highest):
            raise HistoryAppendError(
                f"the id sequence of {table} is behind its rows ({last} < {highest}); "
                "repair it while the database is not in use"
            )


def _receipts(cur: Any, repo_id: str) -> list[dict]:
    cur.execute(
        "SELECT id, sprint_id, payload FROM event WHERE repo_id = %s AND event_type = %s ORDER BY id",
        (repo_id, contracts.HISTORY_APPENDED_EVENT_TYPE),
    )
    return [dict(row) for row in cur.fetchall()]


def _receipt(cur: Any, repo_id: str, import_id: str) -> dict:
    found = [row for row in _receipts(cur, repo_id) if row["payload"].get("import_id") == import_id]
    if len(found) != 1:
        raise HistoryAppendError(f"repository {repo_id!r} has no append with import id {import_id!r}")
    return found[0]


def _presence(cur: Any, repo_id: str, records: list[dict], source_digest: str) -> dict | None:
    """None if no row is there yet, the receipt if this exact source was appended, else refuse."""
    present = expected = 0
    for table, values in _uuids(records).items():
        expected += len(values)
        cur.execute(f"SELECT count(*) AS n FROM {table} WHERE aggregate_uuid = ANY(%s::uuid[])", (values,))  # noqa: S608
        present += int(cur.fetchone()["n"])
    for receipt in _receipts(cur, repo_id):
        if receipt["payload"]["source_digest"] == source_digest:
            if present == expected:
                return receipt
            raise HistoryAppendError(
                f"this source was appended as {receipt['payload']['import_id']}, but only {present} of "
                f"{expected} sprints and items are still there; nothing was written"
            )
    if present:
        raise HistoryAppendError(
            f"{present} of {expected} sprints and items are already in the destination, and no append of "
            "this exact source is recorded; nothing was written"
        )
    return None


def _source(store: Any, records: list[dict]) -> tuple[list[dict], str]:
    if not any(record["table"] == "sprint" for record in records):
        raise HistoryAppendError(f"no sprints found for repo_id {store.repo_id!r} at the source")
    _check_references(records)
    for record in records:  # so that a dry run also finds a row that cannot be stored
        old_id = record["data"].get("id")
        try:
            pg._prepare_import_row(record["table"], store.repo_id, record["data"], source_event_id=old_id)
        except ValueError as exc:
            raise HistoryAppendError(f"{record['table']} {old_id} cannot be stored: {exc}") from exc
    return records, _digest(records)


def plan(store: Any, records: list[dict]) -> dict:
    """What ``append`` would do. Reads only."""
    records, source_digest = _source(store, records)
    with store.conn.cursor() as cur:
        receipt = _presence(cur, store.repo_id, records, source_digest)
        if receipt is None:
            _check_sequences(cur)
    store.conn.rollback()
    held = sorted({r["table"] for r in records} & set(_APPEND_ONLY))
    return {
        "state": "ready" if receipt is None else "already-appended",
        "import_id": None if receipt is None else receipt["payload"]["import_id"],
        "source_digest": source_digest,
        "can_be_undone": not held,
        "open_items": {} if receipt is None else _open_items(records, _maps(receipt)),
    }


def _remapped(record: dict, id_maps: dict[str, dict[int, int]]) -> dict:
    data = dict(record["data"])
    for column, parent in pg._IMPORT_FK_COLUMNS.get(record["table"], []):
        if data.get(column) is not None:
            data[column] = id_maps[parent][int(data[column])]
    if record["table"] == "work_item" and "legacy" not in data:
        # As in import_ndjson: a source without decisions holds legacy rows only.
        data["legacy"] = not ("terminal_decision_id" in data or "resolution" in data)
    return data


def append(store: Any, records: list[dict]) -> dict:
    """Append ``records`` in one transaction, or report that they are already there."""
    records, source_digest = _source(store, records)
    conn, repo_id = store.conn, store.repo_id
    try:
        with conn.cursor() as cur:
            cur.execute(f"SET LOCAL {pg.LEGACY_IMPORT_SETTING} = 'on'")
            # Two appends or backfills run one after the other, so the second sees the first.
            cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", pg.IDENTITY_SEQUENCE_LOCK_KEYS)
            receipt = _presence(cur, repo_id, records, source_digest)
            if receipt is not None:
                conn.rollback()
                return {"state": "already-appended", "import_id": receipt["payload"]["import_id"],
                        "receipt_event_id": receipt["id"], "appended": {},
                        "open_items": _open_items(records, _maps(receipt))}
            _check_sequences(cur)

            id_maps: dict[str, dict[int, int]] = {table: {} for table in pg._EXPORT_TABLES}
            for record in records:
                if record["table"] == "work_decision":  # items name them before they are inserted
                    cur.execute("SELECT nextval(pg_get_serial_sequence('work_decision', 'id')) AS id")
                    id_maps["work_decision"][int(record["data"]["id"])] = int(cur.fetchone()["id"])
            counts = {table: 0 for table in pg._EXPORT_TABLES}
            for record in records:
                table, data = record["table"], _remapped(record, id_maps)
                old_id = data.pop("id", None)
                if table == "work_decision":
                    data["id"] = id_maps[table][int(old_id)]
                new_id = pg._import_row(
                    cur, table, repo_id, data, returning_id=table in pg._IDENTITY_TABLES,
                    source_event_id=old_id if table == "event" else None,
                )
                if old_id is not None:
                    id_maps[table][int(old_id)] = int(new_id)
                counts[table] += 1

            differences = _compare(cur, repo_id, records, id_maps)
            if differences:
                raise HistoryAppendError(f"the stored rows differ from the source: {_first(differences)}")

            import_id = str(uuid4())
            origin_events = _record_origins(cur, repo_id, records, id_maps, import_id)
            receipt_sprint = id_maps["sprint"][min(id_maps["sprint"])]
            columns, footprint = _footprint(cur, repo_id, id_maps)
            payload = {
                "summary": f"Older history appended: {counts['work_item']} items in {counts['sprint']} sprints",
                "import_id": import_id,
                "source_digest": source_digest,
                "id_maps": {t: {str(old): new for old, new in ids.items()} for t, ids in id_maps.items() if ids},
                "columns": columns,
                "footprint_digest": footprint,
            }
            receipt_id = _add_event(cur, repo_id, receipt_sprint, None,
                                    contracts.HISTORY_APPENDED_EVENT_TYPE, payload)
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"state": "appended", "import_id": import_id, "receipt_event_id": receipt_id,
            "appended": counts, "origin_events": origin_events, "open_items": _open_items(records, id_maps)}


def _open_items(records: list[dict], id_maps: dict[str, dict[int, int]]) -> dict[str, int]:
    """Old and new id of every item that comes back as open work."""
    return {
        str(record["data"]["id"]): id_maps["work_item"][int(record["data"]["id"])]
        for record in records if record["table"] == "work_item" and record["data"]["status"] != "done"
    }


def _add_event(cur: Any, repo_id: str, sprint_id: int, item_id: int | None, kind: str, payload: dict) -> int:
    cur.execute(
        "INSERT INTO event (repo_id, sprint_id, work_item_id, source_type, actor, event_type, payload) "
        "VALUES (%s, %s, %s, 'system', %s, %s, %s) RETURNING id",
        (repo_id, sprint_id, item_id, ACTOR, kind, json.dumps(payload)),
    )
    return int(cur.fetchone()["id"])


def _record_origins(cur: Any, repo_id: str, records: list[dict], id_maps: dict, import_id: str) -> int:
    items = [record["data"] for record in records if record["table"] == "work_item"]
    for item in items:
        _add_event(
            cur, repo_id, id_maps["sprint"][int(item["sprint_id"])], id_maps["work_item"][int(item["id"])],
            contracts.ITEM_APPENDED_EVENT_TYPE,
            {
                "summary": f"Appended from an earlier database, where this was #{item['id']}",
                "import_id": import_id,
                "source_item_id": int(item["id"]),
                "source_sprint_id": int(item["sprint_id"]),
            },
        )
    return len(items)


def _same(expected: Any, actual: Any) -> bool:
    # JSON columns are written as text and read back as values.
    if isinstance(expected, str) and isinstance(actual, (dict, list)):
        expected = json.loads(expected)
    return _digest(expected) == _digest(actual)


def _compare(cur: Any, repo_id: str, records: list[dict], id_maps: dict) -> list[dict]:
    """Rows whose stored content is not what the source row should have become."""
    differences = []
    for table in pg._EXPORT_TABLES:
        rows = [record for record in records if record["table"] == table]
        if not rows:
            continue
        key = "event_id" if table == "work_legacy_evidence" else "id"
        ids = id_maps["event" if key == "event_id" else table]
        cur.execute(
            f"SELECT * FROM {table} WHERE repo_id = %s AND {key} = ANY(%s)",  # noqa: S608
            (repo_id, list(ids.values())),
        )
        stored = {row[key]: row for row in cur.fetchall()}
        for record in rows:
            old_id = int(record["data"][key])
            new_id = ids.get(old_id)
            data = _remapped(record, id_maps)
            data[key] = new_id
            expected = pg._prepare_import_row(
                table, repo_id, data, source_event_id=old_id if table == "event" else None)
            actual = stored.get(new_id)
            if actual is None:
                differences.append({"table": table, "source_id": old_id, "id": new_id, "problem": "missing"})
                continue
            fields = sorted(
                column for column, value in expected.items()
                if not _same(value, actual[column])
            )
            if fields:
                differences.append({"table": table, "source_id": old_id, "id": new_id,
                                    "problem": "different", "columns": fields})
    return differences


def _first(differences: list[dict]) -> str:
    first = differences[0]
    columns = f" ({', '.join(first['columns'])})" if first.get("columns") else ""
    return f"{first['table']} {first['source_id']} is {first['problem']}{columns}; {len(differences)} in total"


def _maps(receipt: dict) -> dict[str, dict[int, int]]:
    maps: dict[str, dict[int, int]] = {table: {} for table in pg._EXPORT_TABLES}
    for table, ids in receipt["payload"]["id_maps"].items():
        maps[table] = {int(old): int(new) for old, new in ids.items()}
    return maps


def verify(store: Any, records: list[dict], import_id: str) -> dict:
    """Compare every source row with its appended row, by UUID and by content. Reads only."""
    records, source_digest = _source(store, records)
    with store.conn.cursor() as cur:
        receipt = _receipt(cur, store.repo_id, import_id)
        id_maps = _maps(receipt)
        if receipt["payload"]["source_digest"] != source_digest:
            raise HistoryAppendError("the source is not the one that was appended: its content digest differs")
        differences = _compare(cur, store.repo_id, records, id_maps)
    store.conn.rollback()
    checked: dict[str, int] = {}
    for record in records:
        checked[record["table"]] = checked.get(record["table"], 0) + 1
    return {"import_id": import_id, "source_digest": source_digest, "checked": checked,
            "matched": sum(checked.values()) - len(differences), "differences": differences}


# Every row that belongs to the appended sprints and items, also rows added later.
_FOOTPRINT = {
    "sprint": "id = ANY(%(sprint)s)",
    "track": "sprint_id = ANY(%(sprint)s) OR id = ANY(%(track)s)",
    "work_item": "sprint_id = ANY(%(sprint)s) OR id = ANY(%(work_item)s)",
    "work_release": "work_item_id = ANY(%(work_item)s)",
    "work_decision": "sprint_id = ANY(%(sprint)s) OR work_item_id = ANY(%(work_item)s) "
                     "OR superseded_by_item_id = ANY(%(work_item)s)",
    "event": "sprint_id = ANY(%(sprint)s) OR work_item_id = ANY(%(work_item)s)",
    "work_legacy_evidence": "sprint_id = ANY(%(sprint)s)",
    "reservation": "work_item_id = ANY(%(work_item)s)",
    "claim_history": "work_item_id = ANY(%(work_item)s)",
    "ref": "work_item_id = ANY(%(work_item)s)",
    "dep": "item_id = ANY(%(work_item)s) OR blocked_item_id = ANY(%(work_item)s)",
}


def _footprint(cur: Any, repo_id: str, id_maps: dict, *, receipt: dict | None = None) -> tuple[dict, str]:
    """Digest of the appended rows and of whatever has been attached to them.

    The receipt remembers the columns, so that a later migration that adds one
    does not make every appended row look changed.
    """
    params = {"repo": repo_id, "sprint": list(id_maps["sprint"].values()),
              "track": list(id_maps["track"].values()), "work_item": list(id_maps["work_item"].values())}
    columns = dict(receipt["payload"]["columns"]) if receipt else {}
    rows = {}
    for table, condition in _FOOTPRINT.items():
        order = pg._ORDER_COLUMN.get(table, "id")
        # A row lock on a parent also holds back every insert that names it.
        lock = " FOR UPDATE" if receipt and table in ("sprint", "track", "work_item", "event") else ""
        cur.execute(
            f"SELECT * FROM {table} WHERE repo_id = %(repo)s AND ({condition}) ORDER BY {order}{lock}",  # noqa: S608
            params,
        )
        if table not in columns:
            columns[table] = [column.name for column in cur.description]
        found = [row for row in cur.fetchall()
                 if not (receipt and table == "event" and row["id"] == receipt["id"])]
        rows[table] = [{name: row.get(name) for name in columns[table]} for row in found]
    return columns, _digest(rows)


def _outside_references(cur: Any, repo_id: str, id_maps: dict) -> dict[str, int]:
    """Rows of other tables that name an appended row; a delete would take them along."""
    cur.execute(
        f"SELECT id FROM event WHERE repo_id = %(repo)s AND ({_FOOTPRINT['event']})",  # noqa: S608
        {"repo": repo_id, "sprint": list(id_maps["sprint"].values()),
         "work_item": list(id_maps["work_item"].values())},
    )
    events = [row["id"] for row in cur.fetchall()]
    cur.execute(
        "SELECT c.conrelid::regclass::text AS child, p.relname AS parent, "
        " (SELECT array_agg(a.attname::text ORDER BY k.n) FROM unnest(c.conkey) WITH ORDINALITY k(num, n) "
        "  JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num) AS child_columns, "
        " (SELECT array_agg(a.attname::text ORDER BY k.n) FROM unnest(c.confkey) WITH ORDINALITY k(num, n) "
        "  JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.num) AS parent_columns "
        "FROM pg_constraint c JOIN pg_class p ON p.oid = c.confrelid "
        "JOIN pg_class ch ON ch.oid = c.conrelid "
        "WHERE c.contype = 'f' AND c.confrelid = ANY(ARRAY(SELECT to_regclass(t)::oid FROM unnest(%s::text[]) t)) "
        "AND ch.relname <> ALL(%s)",
        # An undo has already been refused if the append wrote to an append-only table.
        ([table for table in pg._EXPORT_TABLES if table not in _APPEND_ONLY], list(pg._EXPORT_TABLES)),
    )
    found: dict[str, int] = {}
    for link in cur.fetchall():
        ids = events if link["parent"] == "event" else list(id_maps[link["parent"]].values())
        pairs = dict(zip(link["parent_columns"], link["child_columns"]))
        if "id" not in pairs:
            raise HistoryAppendError(f"cannot tell whether {link['child']} uses an appended {link['parent']}")
        where, params = f'"{pairs["id"]}" = ANY(%s)', [ids]
        if "repo_id" in pairs:
            where, params = where + f' AND "{pairs["repo_id"]}" = %s', [ids, repo_id]
        cur.execute(f"SELECT count(*) AS n FROM {link['child']} WHERE {where}", params)  # noqa: S608
        count = int(cur.fetchone()["n"])
        if count:
            found[link["child"]] = found.get(link["child"], 0) + count
    return found


def undo(store: Any, import_id: str, *, dry_run: bool = False) -> dict:
    """Delete exactly what one append added, if nothing has touched it since."""
    conn, repo_id = store.conn, store.repo_id
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", pg.IDENTITY_SEQUENCE_LOCK_KEYS)
            receipt = _receipt(cur, repo_id, import_id)
            id_maps = _maps(receipt)
            held = [table for table in _APPEND_ONLY if id_maps[table]]
            if held:
                raise HistoryAppendError(f"the append wrote {', '.join(held)}, which are append-only; it cannot be undone")
            _columns, now = _footprint(cur, repo_id, id_maps, receipt=receipt)
            if now != receipt["payload"]["footprint_digest"]:
                raise HistoryAppendError(
                    "the appended sprints or items have changed since the append, or something was added to "
                    "them; nothing was deleted. Close items that are not wanted instead"
                )
            outside = _outside_references(cur, repo_id, id_maps)
            if outside:
                raise HistoryAppendError(
                    "other records name the appended rows: "
                    + ", ".join(f"{table} ({count})" for table, count in sorted(outside.items()))
                    + "; nothing was deleted"
                )
            removed: dict[str, int] = {}
            for table in reversed(pg._IDENTITY_TABLES):
                condition = _FOOTPRINT.get(table)
                if condition is None:
                    continue
                cur.execute(
                    f"DELETE FROM {table} WHERE repo_id = %(repo)s AND ({condition})",  # noqa: S608
                    {"repo": repo_id, "sprint": list(id_maps["sprint"].values()),
                     "track": list(id_maps["track"].values()), "work_item": list(id_maps["work_item"].values())},
                )
                if cur.rowcount:
                    removed[table] = cur.rowcount
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"import_id": import_id, "state": "would-undo" if dry_run else "undone", "removed": removed}
