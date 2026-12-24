"""Dependency edges between items of different repositories (PostgreSQL only).

Every repository of a deployment lives in one database, so an edge can be
checked against both items. ``pg.list_blockers`` gives readiness and the write
gates these edges beside the repository's own ``dep`` rows; ``blockers`` holds
the one rule for when an edge still stops its dependent.

What a caller may see is separate from what stops the work. ``PgStore.reads_repo``
says which repositories the caller may read. For any other repository a row keeps
only whether the edge still holds: no repository, item, title or status.
"""
from __future__ import annotations

from typing import Any

from .blockers import UNRESOLVED_BLOCKER_SQL, is_unresolved
from .depcore import remote_blocker_view
from .project_dep_schema import SCHEMA_VERSION
from .rows import normalize_row

REMOVED_EVENT_TYPE = "project-dep-removed"
LIST_LIMIT = 500

_VIEW_SQL = (
    "SELECT p.id, p.project_id, p.repo_id, p.blocked_item_id, p.blocker_repo_id, p.blocker_item_id,"
    " p.created_by, p.created_at, blocker.title AS blocker_title, blocker.status AS blocker_status,"
    " blocker.resolution AS blocker_resolution, waiting.title AS waiting_title,"
    " waiting.status AS waiting_status, waiting.resolution AS waiting_resolution"
    " FROM project_dep p"
    " JOIN work_item blocker ON blocker.repo_id = p.blocker_repo_id AND blocker.id = p.blocker_item_id"
    " JOIN work_item waiting ON waiting.repo_id = p.repo_id AND waiting.id = p.blocked_item_id"
    " WHERE p.removed_at IS NULL"
)


class ProjectDependencyError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def available(store: Any) -> bool:
    """Whether the database has the table.

    An older version read at startup is checked again: a migration may have run
    since, and ignoring edges another process created would release stopped work.
    """
    if (store.remote_schema_version or 0) >= SCHEMA_VERSION:
        return True
    with store.conn.cursor() as cur:
        cur.execute("SELECT to_regclass('project_dep') IS NOT NULL AS available")
        return bool(cur.fetchone()["available"])


def lock_graph(cur: Any) -> None:
    """Serialize every writer that can close a cycle through two repositories."""
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended('sprintctl:project-dep-graph', 0))")


def _rows(store: Any, condition: str, params: tuple) -> list[dict]:
    with store.conn.cursor() as cur:
        cur.execute(f"{_VIEW_SQL} AND {condition}", params)
        return [normalize_row(row) for row in cur.fetchall()]


def _reads(store: Any, repo_id: str) -> bool:
    return repo_id == store.repo_id or (store.reads_repo is not None and bool(store.reads_repo(repo_id)))


def list_blockers(store: Any, item_id: int) -> list[dict]:
    """What blocks an item from other repositories, shaped for ``blockers``."""
    if not available(store):
        return []
    result = []
    for row in _rows(store, "p.repo_id = %s AND p.blocked_item_id = %s ORDER BY p.id", (store.repo_id, item_id)):
        edge = {
            "id": row["id"],
            "blocked_item_id": row["blocked_item_id"],
            "created_at": row["created_at"],
            "blocker_repo_id": row["blocker_repo_id"],
            "item_id": row["blocker_item_id"],
            "blocker_title": row["blocker_title"],
            "blocker_status": row["blocker_status"],
            "blocker_resolution": row["blocker_resolution"],
        }
        if not _reads(store, row["blocker_repo_id"]):
            edge.update(
                blocker_repo_id=None, item_id=None, blocker_title=None, blocker_resolution=None,
                blocker_status="unknown" if is_unresolved(edge) else "done",
            )
        result.append(edge)
    return result


def item_view(store: Any, item_id: int) -> dict[str, list[dict]]:
    """Both directions for ``work.read.item``; empty on an older schema."""
    if not available(store):
        return {}
    waiting = _rows(
        store, "p.blocker_repo_id = %s AND p.blocker_item_id = %s ORDER BY p.id", (store.repo_id, item_id)
    )
    return {
        "remote_blocked_by": [remote_blocker_view(edge) for edge in list_blockers(store, item_id)],
        "remote_blocks": [
            {"project_dep_id": row["id"], **_endpoint(store, row["repo_id"], row["blocked_item_id"], row, "waiting")}
            for row in waiting
        ],
    }


def item_id_of(store: Any, item_uuid: str) -> int | None:
    with store.conn.cursor() as cur:
        cur.execute(
            "SELECT id FROM work_item WHERE repo_id = %s AND aggregate_uuid = %s", (store.repo_id, item_uuid)
        )
        row = cur.fetchone()
    return None if row is None else int(row["id"])


def visible_blocker_refs(store: Any, item_id: int) -> list[str]:
    """The unresolved blockers in other repositories the caller may be told of."""
    views = [remote_blocker_view(edge) for edge in list_blockers(store, item_id)]
    return [view["ref"] for view in views if view["visible"] and not view["resolved"]]


def _endpoint(store: Any, repo_id: str, item_id: int, row: dict, side: str) -> dict[str, Any]:
    if not _reads(store, repo_id):
        return {"visible": False, "ref": None}
    return {
        "visible": True, "ref": f"{repo_id}#{item_id}", "title": row[f"{side}_title"],
        "status": row[f"{side}_status"], "resolution": row[f"{side}_resolution"],
    }


def list_edges(
    store: Any, project_id: str, item: tuple[str, int] | None = None, *, limit: int = LIST_LIMIT
) -> tuple[list[dict], bool]:
    """A project's edges, or one item's in both directions; and whether more exist."""
    condition, params = "p.project_id = %s", (project_id,)
    if item is not None:
        condition += (
            " AND ((p.repo_id, p.blocked_item_id) = (%s, %s)"
            " OR (p.blocker_repo_id, p.blocker_item_id) = (%s, %s))"
        )
        params += (*item, *item)
    rows = _rows(store, f"{condition} ORDER BY p.id LIMIT %s", (*params, limit + 1))
    return [
        {
            "project_dep_id": row["id"],
            "blocker": _endpoint(store, row["blocker_repo_id"], row["blocker_item_id"], row, "blocker"),
            "blocked": _endpoint(store, row["repo_id"], row["blocked_item_id"], row, "waiting"),
            "resolved": not is_unresolved(row),
            "created_by": row["created_by"],
            "created_at": row["created_at"],
        }
        for row in rows[:limit]
    ], len(rows) > limit


def item_exists(cur: Any, repo_id: str, item_id: int) -> bool:
    cur.execute("SELECT 1 FROM work_item WHERE repo_id = %s AND id = %s", (repo_id, item_id))
    return cur.fetchone() is not None


def add_edge(
    cur: Any, project_id: str, blocker: tuple[str, int], blocked: tuple[str, int], *, actor: str
) -> dict[str, Any]:
    """Add one edge under :func:`lock_graph`, or return the active one."""
    cur.execute(
        "SELECT id FROM project_dep WHERE removed_at IS NULL AND project_id = %s"
        " AND (blocker_repo_id, blocker_item_id) = (%s, %s) AND (repo_id, blocked_item_id) = (%s, %s)",
        (project_id, *blocker, *blocked),
    )
    row = cur.fetchone()
    if row is not None:
        return {"project_dep_id": int(row["id"]), "created": False}
    if _path_exists(cur, blocked, blocker):
        raise ProjectDependencyError(
            "dependency-cycle", "this dependency would close a cycle: the blocker already waits on the blocked item"
        )
    cur.execute(
        "INSERT INTO project_dep(project_id, blocker_repo_id, blocker_item_id, repo_id, blocked_item_id, created_by)"
        " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (project_id, *blocker, *blocked, actor),
    )
    return {"project_dep_id": int(cur.fetchone()["id"]), "created": True}


def find_edge(cur: Any, dep_id: int) -> dict[str, Any] | None:
    """One edge of any project, removed or not."""
    cur.execute("SELECT * FROM project_dep WHERE id = %s", (dep_id,))
    row = cur.fetchone()
    return None if row is None else dict(row)


def remove_edge(cur: Any, store: Any, dep_id: int, *, actor: str) -> bool:
    """Remove one active edge and record it on the item that was waiting.

    ``store`` is the waiting item's repository. Its readers may not be allowed
    to read the blocker's, so the event does not name the blocker.
    """
    from . import pg  # it imports this module

    cur.execute(
        "UPDATE project_dep p SET removed_at = now(), removed_by = %s"
        " FROM work_item waiting, work_item blocker"
        " WHERE p.id = %s AND p.repo_id = %s AND p.removed_at IS NULL"
        " AND waiting.repo_id = p.repo_id AND waiting.id = p.blocked_item_id"
        " AND blocker.repo_id = p.blocker_repo_id AND blocker.id = p.blocker_item_id"
        " RETURNING p.blocked_item_id, waiting.sprint_id, blocker.status AS blocker_status,"
        " blocker.resolution AS blocker_resolution",
        (actor, dep_id, store.repo_id),
    )
    row = cur.fetchone()
    if row is None:
        return False
    pg._insert_event(
        store, int(row["sprint_id"]), actor, REMOVED_EVENT_TYPE, source_type="actor",
        work_item_id=int(row["blocked_item_id"]),
        payload={
            "summary": (
                f"Project dependency #{dep_id} removed: item #{row['blocked_item_id']} "
                "no longer waits on an item of another repository"
            ),
            "project_dep_id": dep_id,
            "blocker_resolved": not is_unresolved(row),
        },
    )
    return True


def count_active(conn: Any, repo_id: str) -> int:
    """Active edges at either end of a repository. Copies of its rows leave them out."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('project_dep') IS NOT NULL AS available")
        if not cur.fetchone()["available"]:
            return 0
        cur.execute(
            "SELECT count(*) AS n FROM project_dep WHERE removed_at IS NULL AND %s IN (repo_id, blocker_repo_id)",
            (repo_id,),
        )
        return int(cur.fetchone()["n"])


def omission_note(count: int) -> str:
    return f"project_dep: {_active(count)} with other repositories not copied"


def _active(count: int) -> str:
    return f"{count} active {'dependency' if count == 1 else 'dependencies'}"


def prepare_replace(cur: Any, repo_id: str) -> None:
    """Refuse to delete a repository's items while an active edge names one.

    Deleting a waiting item would drop its edge and with it the hold. The graph
    lock keeps an edge from being added until the caller commits. Removed edges
    go, since the foreign key of the blocker would stop the delete.
    """
    cur.execute("SELECT to_regclass('project_dep') IS NOT NULL AS available")
    if not cur.fetchone()["available"]:
        return
    lock_graph(cur)
    count = count_active(cur.connection, repo_id)
    if count:
        raise ProjectDependencyError(
            "project-dependencies-active",
            f"cannot replace repository {repo_id!r}: {_active(count)} with other repositories would be lost; "
            "list them with 'sprintctl item dep list --project' and remove them first",
        )
    cur.execute(
        "DELETE FROM project_dep WHERE %s IN (repo_id, blocker_repo_id)", (repo_id,)
    )


def copy_edges(cur: Any, repo_id: str, source_id: int, copy_id: int, *, actor: str) -> int:
    """Give a carried copy the edges that still hold it and those it holds."""
    cur.execute(
        "INSERT INTO project_dep(project_id, blocker_repo_id, blocker_item_id, repo_id, blocked_item_id, created_by)"
        " SELECT p.project_id, p.blocker_repo_id, p.blocker_item_id, p.repo_id, %(copy)s, %(actor)s"
        "   FROM project_dep p JOIN work_item blocker"
        "     ON blocker.repo_id = p.blocker_repo_id AND blocker.id = p.blocker_item_id"
        "  WHERE p.removed_at IS NULL AND p.repo_id = %(repo)s AND p.blocked_item_id = %(source)s"
        f"    AND {UNRESOLVED_BLOCKER_SQL}"
        " UNION ALL"
        " SELECT p.project_id, p.blocker_repo_id, %(copy)s, p.repo_id, p.blocked_item_id, %(actor)s"
        "   FROM project_dep p JOIN work_item waiting"
        "     ON waiting.repo_id = p.repo_id AND waiting.id = p.blocked_item_id"
        "  WHERE p.removed_at IS NULL AND p.blocker_repo_id = %(repo)s AND p.blocker_item_id = %(source)s"
        "    AND waiting.status <> 'done'",
        {"repo": repo_id, "source": source_id, "copy": copy_id, "actor": actor},
    )
    return cur.rowcount


def closes_cross_repository_cycle(cur: Any, repo_id: str, blocker_id: int, blocked_id: int) -> bool:
    """Whether a local edge would close a cycle that leaves the repository."""
    return _path_exists(cur, (repo_id, blocked_id), (repo_id, blocker_id), crossing=True)


def _path_exists(
    cur: Any, start: tuple[str, int], end: tuple[str, int], *, crossing: bool = False
) -> bool:
    """Whether ``end`` waits on ``start``, directly or through other items."""
    cur.execute(
        "WITH RECURSIVE reach(repo_id, item_id, crossed) AS ("
        " SELECT %s::text, %s::bigint, false"
        " UNION"
        " SELECT step.repo_id, step.item_id, reach.crossed OR step.crossed FROM reach"
        " CROSS JOIN LATERAL ("
        "  SELECT d.repo_id, d.blocked_item_id AS item_id, false AS crossed FROM dep d"
        "   WHERE d.repo_id = reach.repo_id AND d.item_id = reach.item_id"
        "  UNION ALL"
        "  SELECT p.repo_id, p.blocked_item_id, true FROM project_dep p"
        "   WHERE p.removed_at IS NULL AND p.blocker_repo_id = reach.repo_id"
        "     AND p.blocker_item_id = reach.item_id"
        " ) step"
        ") SELECT EXISTS (SELECT 1 FROM reach WHERE repo_id = %s AND item_id = %s"
        " AND (crossed OR NOT %s)) AS found",
        (*start, *end, crossing),
    )
    return bool(cur.fetchone()["found"])
