"""Bounded read of what depends on one work item (``sprintctl item impact``).

An objective is an ordinary work item; its dependents are the items its
dependency edges reach. The read answers two questions about them:

- which are stopped because a blocker was withdrawn or rejected, the item
  itself included;
- for a named assumption, which recorded decisions declared it, and which items
  in the same scope leave the link unknown.

An item declares an assumption with a ref labelled ``assumption:<name>`` or
``assumption:<name>@<revision>``. An item that does not is reported as unknown,
never as unaffected; so is a stop that depends on a blocker the read did not
reach. The read changes nothing: it reopens, schedules and
decides no item. It makes several owner reads and is not one snapshot.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from .blockers import ABANDONED_RESOLUTIONS, is_remote, is_unresolved, reports_resolution
from .depcore import is_unstarted, stop_states

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_NAME_RE = re.compile(_NAME)
#: Labels meant as declarations, including the ones _LABEL_RE does not accept.
_INTENT_RE = re.compile(r"assumption\s*:", re.IGNORECASE)
_LABEL_RE = re.compile(rf"assumption:({_NAME})(?:@(\S+))?")


def validate_assumption(name: str) -> str:
    if not _NAME_RE.fullmatch(name):
        raise ValueError(
            "assumption name must use letters, digits, '.', '_' or '-' and start "
            "with a letter or digit; leave out the 'assumption:' prefix and any revision"
        )
    return name


def declared_assumptions(refs: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The assumptions an item declares through its ref labels."""
    declared = []
    for ref in refs:
        match = _LABEL_RE.fullmatch((ref.get("label") or "").strip())
        if match:
            declared.append(
                {"name": match.group(1), "revision": match.group(2), "url": ref["url"]}
            )
    return declared


def malformed_declarations(refs: list[Mapping[str, Any]]) -> list[str]:
    """Labels that start like an assumption declaration but do not parse."""
    labels = [(ref.get("label") or "").strip() for ref in refs]
    return [
        label for label in labels if _INTENT_RE.match(label) and not _LABEL_RE.fullmatch(label)
    ]


def build_impact(
    read_item: Callable[[int], Mapping[str, Any]],
    read_decisions: Callable[[int], list[Mapping[str, Any]]],
    item_id: int,
    *,
    assumption: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Read at most ``limit`` items besides ``item_id``.

    Dependents come first, nearest first. What is left of the limit goes to
    unstarted blockers outside that scope, to learn whether they are stopped.
    ``read_item`` returns the ``item``, ``refs`` and ``deps`` of an item, as
    ``work.read.item`` does.
    """
    def blocked_by(entry: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        return [*entry["deps"]["blocked_by"], *map(_remote_edge, entry["deps"].get("remote_blocked_by", ()))]

    root = read_item(item_id)
    scope = [(root, 0)]
    seen = {item_id}
    unread: list[int] = []
    for current, depth in scope:  # grows while it is walked: breadth first
        for edge in sorted(current["deps"]["blocks"], key=lambda row: row["blocked_item_id"]):
            dependent = edge["blocked_item_id"]
            if dependent in seen:
                continue
            seen.add(dependent)
            if len(scope) > limit:
                unread.append(dependent)
            else:
                scope.append((read_item(dependent), depth + 1))

    entries = {entry["item"]["id"]: entry for entry, _ in scope}
    outside: dict[int, list[Mapping[str, Any]] | None] = {}

    def blockers_for(ident: int) -> list[Mapping[str, Any]] | None:
        if ident in entries:
            entry = entries[ident]
            return [] if entry["item"]["status"] == "done" else blocked_by(entry)
        if ident not in outside:
            within = len(scope) - 1 + len(outside) < limit
            outside[ident] = blocked_by(read_item(ident)) if within else None
        return outside[ident]

    stops = stop_states(entries, blockers_for)

    def row(entry: Mapping[str, Any], depth: int) -> dict[str, Any]:
        blockers = [b for b in blockers_for(entry["item"]["id"]) if not is_remote(b)]
        remote = [
            view for view in entry["deps"].get("remote_blocked_by", ()) if not view["resolved"]
        ] if entry["item"]["status"] != "done" else []
        beyond = entry["deps"].get("remote_blocks")
        return {
            **_summary(entry["item"]),
            "depth": depth,
            "unresolved_blocker_ids": [b["item_id"] for b in blockers if is_unresolved(b)],
            "stopped_by": stops[entry["item"]["id"]],
            "unchecked_blocker_ids": [
                b["item_id"] for b in blockers
                if not reports_resolution(b)
                or (is_unstarted(b) and stops[b["item_id"]] is None)
            ],
            # Other repositories are named, not walked: their items are not dependents here.
            **({
                "unresolved_remote_blockers": remote,
                "stopped_by_remote": [view["ref"] for view in remote if view.get("status") == "done"],
            } if remote else {}),
            **({"remote_blocks": beyond} if beyond else {}),
        }

    result: dict[str, Any] = {
        "contract_version": "1",
        "item": row(root, 0),
        "abandoned": root["item"].get("resolution") in ABANDONED_RESOLUTIONS,
        "dependents": [row(entry, depth) for entry, depth in scope[1:]],
        "truncated": bool(unread),
        "unread_item_ids": unread,
        "assumption": None,
    }
    if assumption is not None:
        result["assumption"] = _assumption_impact(
            validate_assumption(assumption), [entry for entry, _ in scope], unread, read_decisions
        )
    return result


def _remote_edge(view: Mapping[str, Any]) -> dict[str, Any]:
    """A ``remote_blocked_by`` view in the row shape of the stop rule."""
    return {
        "blocker_repo_id": view["ref"], "item_id": None, "id": view["project_dep_id"],
        "blocker_status": view.get("status") or ("done" if view["resolved"] else "unknown"),
        "blocker_resolution": view.get("resolution"),
    }


def _summary(item: Mapping[str, Any]) -> dict[str, Any]:
    return {key: item.get(key) for key in ("id", "title", "status", "resolution")}


def _assumption_impact(
    name: str,
    scope: list[Mapping[str, Any]],
    unread: list[int],
    read_decisions: Callable[[int], list[Mapping[str, Any]]],
) -> dict[str, Any]:
    decisions, undecided, unknown = [], [], []
    for entry in scope:
        item_id = entry["item"]["id"]
        declared = declared_assumptions(entry["refs"])
        links = [
            {"revision": row["revision"], "url": row["url"]}
            for row in declared if row["name"] == name
        ]
        if not links:
            malformed = malformed_declarations(entry["refs"])
            if malformed:
                unknown.append({
                    "item_id": item_id, "reason": "malformed-declaration", "labels": malformed,
                })
                continue
            reason = "declares-only-other-assumptions" if declared else "declares-no-assumptions"
            unknown.append({"item_id": item_id, "reason": reason})
            continue
        recorded = read_decisions(item_id)
        if not recorded:
            undecided.append({"item_id": item_id, "status": entry["item"]["status"], "links": links})
        for row in recorded:
            decisions.append({
                "item_id": item_id,
                "decision_id": row["id"],
                "kind": row["kind"],
                "actor": row["actor"],
                "created_at": row["created_at"],
                "links": links,
            })
    unknown.extend({"item_id": item_id, "reason": "not-read"} for item_id in unread)
    return {
        "name": name,
        "affected_decisions": decisions,
        "affected_undecided_items": undecided,
        "unknown_links": unknown,
    }
