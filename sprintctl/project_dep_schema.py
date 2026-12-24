"""Deployment-only schema for dependency edges between repositories of a project.

``repo_id``/``blocked_item_id`` is the item that waits, and its repository owns
the edge. A removed edge keeps its row; adding the pair again makes a new one.
"""
from __future__ import annotations

from typing import Any

SCHEMA_VERSION = 37
RELATIONS = ("project_dep", "project_dep_active", "project_dep_blocker")

DDL = """
CREATE TABLE project_dep (
    id              bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id      text        NOT NULL CHECK (btrim(project_id) <> ''),
    repo_id         text        NOT NULL,
    blocked_item_id bigint      NOT NULL,
    blocker_repo_id text        NOT NULL,
    blocker_item_id bigint      NOT NULL,
    created_by      text        NOT NULL CHECK (btrim(created_by) <> ''),
    created_at      timestamptz NOT NULL DEFAULT now(),
    removed_by      text,
    removed_at      timestamptz,
    CHECK (repo_id <> blocker_repo_id),
    CHECK ((removed_at IS NULL) = (removed_by IS NULL)),
    FOREIGN KEY (repo_id, blocked_item_id)
        REFERENCES work_item(repo_id, id) ON DELETE CASCADE,
    -- Deleting a blocker must not release work in another repository.
    FOREIGN KEY (blocker_repo_id, blocker_item_id)
        REFERENCES work_item(repo_id, id) ON DELETE RESTRICT
);
CREATE UNIQUE INDEX project_dep_active
    ON project_dep(repo_id, blocked_item_id, blocker_repo_id, blocker_item_id, project_id)
    WHERE removed_at IS NULL;
CREATE INDEX project_dep_blocker
    ON project_dep(blocker_repo_id, blocker_item_id) WHERE removed_at IS NULL;
"""


def install(cur: Any) -> None:
    from .pg_migrations import RemoteSchemaMigrationError

    if inspect(cur)["relation_count"]:
        raise RemoteSchemaMigrationError(
            f"schema {SCHEMA_VERSION} refuses a pre-existing project dependency relation"
        )
    cur.execute(DDL)


def inspect(cur: Any) -> dict[str, Any]:
    cur.execute(
        "SELECT count(*) AS relation_count FROM unnest(%s::text[]) AS name "
        "WHERE to_regclass(quote_ident(current_schema()) || '.' || name) IS NOT NULL",
        (list(RELATIONS),),
    )
    row = cur.fetchone()
    count = int(row["relation_count"] if isinstance(row, dict) else row[0])
    return {"available": count == len(RELATIONS), "relation_count": count}
