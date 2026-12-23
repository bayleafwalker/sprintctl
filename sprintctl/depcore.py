"""Shared dep-table storage logic for both sprintctl backends.

Each backend (``db.py`` for SQLite, ``pg.py`` for PostgreSQL) supplies a tiny
connection adapter implementing :class:`DepConn`. The query shapes and
tenant handling live here once so the two backends cannot drift apart in
dep-table behaviour. Mirrors the pattern established in ``sprintcore.py``.

Private admission policy uses a backend-supplied work-item lookup. Each
backend retains lookup binding, connection adaptation and transaction behavior.
This module also owns the raw storage shape and the private read-only graph
projection over backend-selected eligible rows.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from typing import Protocol

from .blockers import abandoned_reason, is_abandoned, is_unresolved, reports_resolution
from .workitemcore import effective_priority


class DepConn(Protocol):
    """Minimal storage handle a backend provides for dep-table operations."""

    ph: str
    """Parameter placeholder for the backend's DB-API driver (``?``/``%s``)."""

    def tenant_params(self) -> tuple:
        """Tenant discriminator params (``(repo_id,)`` on pg, ``()`` on SQLite)."""
        ...

    def query_one(self, sql: str, params: tuple) -> dict | None: ...

    def query_all(self, sql: str, params: tuple) -> list[dict]: ...

    lock_removal_sql: str
    """Row locks for the edge ``d`` and its ``blocker``; empty on SQLite."""

    def atomic(self) -> AbstractContextManager:
        """Commit the block's writes together, or undo only them on error."""
        ...

    def execute(self, sql: str, params: tuple) -> None: ...

    def insert_event(self, sprint_id: int, actor: str, event_type: str, **fields) -> int: ...

    def insert_ignore(
        self, columns: tuple[str, ...], values: tuple, conflict_cols: tuple[str, ...]
    ) -> None:
        """Insert a dep row, doing nothing on a conflicting unique key."""
        ...

    def join_tenant_clause(self, left_alias: str, right_alias: str) -> str:
        """Extra join condition scoping both sides to the same tenant.

        Empty on SQLite (no repo_id column); ``AND a.repo_id = b.repo_id`` on
        PostgreSQL, where rows from different repos could otherwise join.
        """
        ...


def _where(conn: DepConn, *conditions: str, alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    parts: list[str] = []
    if conn.tenant_params():
        parts.append(f"{prefix}repo_id = {conn.ph}")
    parts.extend(conditions)
    return " WHERE " + " AND ".join(parts) if parts else ""


def _validate_add_dep(
    item_id: int,
    blocked_item_id: int,
    *,
    get_item: Callable[[int], object | None],
) -> None:
    """Preserve admission order using the caller's current backend lookup."""
    if item_id == blocked_item_id:
        raise ValueError("An item cannot depend on itself")
    if get_item(item_id) is None:
        raise ValueError(f"Work item #{item_id} not found")
    if get_item(blocked_item_id) is None:
        raise ValueError(f"Work item #{blocked_item_id} not found")


def add_dep(conn: DepConn, item_id: int, blocked_item_id: int) -> int:
    """Record that item_id must be done before blocked_item_id can start.

    Callers must already have validated both items exist and are distinct.
    Duplicate deps are ignored (returns existing dep id).
    """
    columns = ("item_id", "blocked_item_id")
    values = (item_id, blocked_item_id)
    conflict_cols = ("item_id", "blocked_item_id")
    if conn.tenant_params():
        columns = ("repo_id",) + columns
        values = conn.tenant_params() + values
        conflict_cols = ("repo_id",) + conflict_cols
    conn.insert_ignore(columns, values, conflict_cols)

    sql = (
        "SELECT id FROM dep"
        f"{_where(conn, f'item_id = {conn.ph}', f'blocked_item_id = {conn.ph}')}"
    )
    row = conn.query_one(sql, conn.tenant_params() + (item_id, blocked_item_id))
    return row["id"]


def list_deps_blocking(conn: DepConn, item_id: int) -> list[dict]:
    """Return deps where item_id is blocked — i.e. items that must complete first."""
    join_extra = conn.join_tenant_clause("d", "wi")
    sql = (
        "SELECT d.id, d.item_id, d.blocked_item_id, d.created_at,"
        " wi.title AS blocker_title, wi.status AS blocker_status,"
        " wi.resolution AS blocker_resolution"
        " FROM dep d"
        f" JOIN work_item wi ON d.item_id = wi.id{join_extra}"
        f"{_where(conn, f'd.blocked_item_id = {conn.ph}', alias='d')}"
        " ORDER BY d.created_at ASC"
    )
    return conn.query_all(sql, conn.tenant_params() + (item_id,))


def list_deps_blocked_by(conn: DepConn, item_id: int) -> list[dict]:
    """Return deps where item_id is the blocker — i.e. items waiting on it."""
    join_extra = conn.join_tenant_clause("d", "wi")
    sql = (
        "SELECT d.id, d.item_id, d.blocked_item_id, d.created_at,"
        " wi.title AS waiting_title, wi.status AS waiting_status"
        " FROM dep d"
        f" JOIN work_item wi ON d.blocked_item_id = wi.id{join_extra}"
        f"{_where(conn, f'd.item_id = {conn.ph}', alias='d')}"
        " ORDER BY d.created_at ASC"
    )
    return conn.query_all(sql, conn.tenant_params() + (item_id,))


DEP_REMOVED_EVENT_TYPE = "dep-removed"


def remove_dep(conn: DepConn, dep_id: int, item_id: int, *, actor: str = "actor") -> None:
    """Remove a dep and record who removed it, in one transaction.

    ``item_id`` must match either side. Removing an edge can release a stopped
    item, so the event is written on the item that was waiting and keeps the
    blocker's state at the time.
    """
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("actor must be a non-empty string")
    ph = conn.ph
    select = (
        "SELECT d.item_id, d.blocked_item_id, blocker.status AS blocker_status,"
        " blocker.resolution AS blocker_resolution, waiting.sprint_id AS sprint_id"
        " FROM dep d"
        f" JOIN work_item blocker ON d.item_id = blocker.id{conn.join_tenant_clause('d', 'blocker')}"
        f" JOIN work_item waiting ON d.blocked_item_id = waiting.id{conn.join_tenant_clause('d', 'waiting')}"
        f"{_where(conn, f'd.id = {ph}', f'(d.item_id = {ph} OR d.blocked_item_id = {ph})', alias='d')}"
        f"{conn.lock_removal_sql}"
    )
    with conn.atomic():
        row = conn.query_one(select, conn.tenant_params() + (dep_id, item_id, item_id))
        if row is None:
            raise ValueError(f"Dep #{dep_id} not found for item #{item_id}")
        conn.execute(
            f"DELETE FROM dep{_where(conn, f'id = {ph}')}", conn.tenant_params() + (dep_id,)
        )
        conn.insert_event(
            row["sprint_id"],
            actor.strip(),
            DEP_REMOVED_EVENT_TYPE,
            source_type="actor",
            work_item_id=row["blocked_item_id"],
            payload={
                "summary": (
                    f"Dependency #{dep_id} removed: item #{row['blocked_item_id']} "
                    f"no longer waits on #{row['item_id']}"
                ),
                "dep_id": dep_id,
                "item_id": row["item_id"],
                "blocked_item_id": row["blocked_item_id"],
                "blocker_status": row["blocker_status"],
                "blocker_resolution": row["blocker_resolution"],
            },
        )


def _ready_items(items: list[dict], blockers_for: Callable[[int], list[dict]]) -> list[dict]:
    """Project graph readiness from backend-selected eligible pending items.

    Selection, hosted parking, SQL normalization and read transactions remain
    backend-owned. This graph report does not authorize dispatch or effects.
    A done blocker resolves its edge unless it was abandoned (:func:`is_unresolved`).
    """
    ready = []
    for item in items:
        blockers = blockers_for(item["id"])
        unresolved = [b for b in blockers if is_unresolved(b)]
        if not unresolved:
            ready.append({
                **item,
                "blockers_resolved": len(blockers),
                "unresolved_blockers": 0,
                "effective_priority": effective_priority(item),
            })
    ready.sort(key=lambda item: (
        item["effective_priority"] is None,
        item["effective_priority"] or 0,
        item["created_at"],
        item["id"],
    ))
    return ready


def stop_states(
    item_ids: Iterable[int], blockers_for: Callable[[int], list[dict] | None]
) -> dict[int, list[int] | None]:
    """For each item, the blockers that keep it from ever starting.

    A blocker counts when it was abandoned, or has not started and is itself
    stopped. An active one can still finish, so it does not. ``blockers_for``
    returns None for an item it did not read; an item whose answer depends on
    that, or on an owner that reports no resolutions, gets None: unknown.
    """
    rows: dict[int, list[dict] | None] = {}
    todo = list(item_ids)
    while todo:
        ident = todo.pop()
        if ident not in rows:
            rows[ident] = blockers_for(ident)
            todo.extend(b["item_id"] for b in rows[ident] or () if is_unstarted(b))

    def reach(direct: Callable[[dict], bool], start: set[int]) -> set[int]:
        found = set(start)
        while True:
            more = {
                ident for ident, blockers in rows.items()
                if ident not in found and any(
                    direct(b) or (is_unstarted(b) and b["item_id"] in found) for b in blockers or ()
                )
            }
            if not more:
                return found
            found |= more

    stopped = reach(is_abandoned, set())
    unknown = reach(
        lambda b: not reports_resolution(b),
        {ident for ident, blockers in rows.items() if blockers is None},
    )
    return {
        ident: None if ident in unknown and ident not in stopped else [
            b["item_id"] for b in blockers or ()
            if is_abandoned(b) or (is_unstarted(b) and b["item_id"] in stopped)
        ]
        for ident, blockers in rows.items()
    }


def is_unstarted(blocker: dict) -> bool:
    return blocker["blocker_status"] in ("pending", "blocked")


def waiting_items(
    items: list[dict], blockers_for: Callable[[int], list[dict]]
) -> list[dict]:
    """Report the pending items held by an unresolved blocker, in input order.

    ``stopped_by`` names the blockers that cannot complete (:func:`stop_states`)
    and ``stop_reason`` says what to do. They are empty and None while
    completing the open blockers would release the item.
    """
    blockers = {item["id"]: blockers_for(item["id"]) for item in items}
    stops = stop_states(
        blockers, lambda ident: blockers[ident] if ident in blockers else blockers_for(ident)
    )
    waiting = []
    for item in items:
        unresolved = [b for b in blockers[item["id"]] if is_unresolved(b)]
        if unresolved:
            stopped_by = stops[item["id"]]
            waiting.append({
                "id": item["id"],
                "title": item["title"],
                "track": item["track_name"],
                "assignee": item.get("assignee"),
                "unresolved_blockers": len(unresolved),
                "unresolved_blocker_ids": [b["item_id"] for b in unresolved],
                "unresolved_blocker_titles": [b["blocker_title"] for b in unresolved],
                "stopped_by": stopped_by,
                "stop_reason": _stop_reason(unresolved, stopped_by),
            })
    return waiting


def _stop_reason(unresolved: list[dict], stopped_by: list[int]) -> str | None:
    if not stopped_by:
        return None
    return abandoned_reason(unresolved) or (
        f"#{stopped_by[0]} is itself stopped: sprintctl item impact --id {stopped_by[0]}"
    )


def resumable(waiting: list[dict]) -> list[dict]:
    """The waiting items that completing open work would release."""
    return [row for row in waiting if not row["stopped_by"]]


def resolve_blocker_action(waiting: list[dict]) -> dict:
    """The next action when every pending item waits; prefers resumable work."""
    item = (resumable(waiting) or waiting)[0]
    if item["stopped_by"]:
        blocker = item["stopped_by"][0]
        summary = f"Item #{item['id']} is stopped and cannot start. {item['stop_reason']}"
    else:
        blocker = item["unresolved_blocker_ids"][0]
        summary = f"Resolve blocker #{blocker} to unblock item #{item['id']}."
    return {
        "kind": "resolve-blocker",
        "summary": summary,
        "item_id": item["id"],
        "blocker_item_id": blocker,
        "reason": "All pending work is currently waiting on dependencies.",
    }
