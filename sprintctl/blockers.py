"""When a dependency edge still holds its dependent work.

One rule for every reader and writer in both backends: readiness reports,
activation, claims, outcome reports and completion assessment. Rows are those
of ``depcore.list_deps_blocking``; on PostgreSQL ``project_deps.list_blockers``
adds the edges from other repositories. This module reads nothing and decides
no item's status.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

#: Terminal resolutions that abandon the work instead of delivering it. A
#: blocker closed this way never satisfied its edge, so its dependents stay
#: stopped until someone withdraws them or removes the edge. ``superseded``
#: and legacy ``done`` items (no resolution) keep resolving their edges.
ABANDONED_RESOLUTIONS = ("rejected", "withdrawn")

#: The same rule as :func:`is_unresolved`, for SQL joining ``work_item blocker``.
UNRESOLVED_BLOCKER_SQL = (
    "(blocker.status <> 'done' OR blocker.resolution IN ('rejected', 'withdrawn'))"
)

#: How many blockers one message names before it only counts the rest.
NAMED_BLOCKERS = 5


def is_abandoned(blocker: Mapping) -> bool:
    """True when the blocker is closed without having been delivered."""
    return (
        blocker["blocker_status"] == "done"
        and blocker.get("blocker_resolution") in ABANDONED_RESOLUTIONS
    )


def is_unresolved(blocker: Mapping) -> bool:
    """True while a :func:`list_deps_blocking` row still holds its dependent."""
    return blocker["blocker_status"] != "done" or is_abandoned(blocker)


def is_remote(blocker: Mapping) -> bool:
    """True for a blocker in another repository; its ``item_id`` is not local."""
    return "blocker_repo_id" in blocker


def reports_resolution(blocker: Mapping) -> bool:
    """False for a done blocker read from an owner older than the stop rule."""
    return blocker["blocker_status"] != "done" or "blocker_resolution" in blocker


def blocker_state(blocker: Mapping) -> str:
    """The blocker's status, with how it was closed when that is known."""
    resolution = blocker.get("blocker_resolution")
    return f"{blocker['blocker_status']}: {resolution}" if resolution else blocker["blocker_status"]


def _and_more(total: int) -> str:
    return f" and {total - NAMED_BLOCKERS} more" if total > NAMED_BLOCKERS else ""


def blocker_ids(blockers: Iterable[Mapping], *, name_visible: bool = False) -> str:
    """The blockers' item ids for a message, naming a few and counting the rest.

    A refusal can be stored and read by others, so blockers in other
    repositories are only counted. ``name_visible`` also names those the caller
    may read, for a refusal that is given once and not kept.
    """
    blockers = list(blockers)
    ids = [int(b["item_id"]) for b in blockers if not is_remote(b)]
    remote = [b for b in blockers if is_remote(b)]
    named = [b for b in remote if name_visible and b["blocker_repo_id"] is not None][:NAMED_BLOCKERS]
    parts = [f"{ids[:NAMED_BLOCKERS]}{_and_more(len(ids))}"] if ids or not remote else []
    if named:
        parts.append(", ".join(f"{b['blocker_repo_id']}#{b['item_id']}" for b in named))
    if len(remote) > len(named):
        parts.append(
            f"{len(remote) - len(named)}{' more' if named else ''} in other repositories "
            f"(sprintctl item dep list --id {remote[0]['blocked_item_id']})"
        )
    return " and ".join(parts)


def abandoned_reason(blockers: Iterable[Mapping]) -> str:
    """Name the first abandoned blockers and how to continue, or return ``""``."""
    abandoned = [b for b in blockers if is_abandoned(b) and not is_remote(b)]
    if not abandoned:
        return ""
    named = abandoned[:NAMED_BLOCKERS]
    closed = ", ".join(
        f"#{b['item_id']} was {b['blocker_resolution']} (dep #{b['id']})" for b in named
    ) + _and_more(len(abandoned))
    commands = "; ".join(
        f"sprintctl item dep remove --id {b['blocked_item_id']} --dep-id {b['id']}"
        for b in named
    )
    if len(abandoned) > len(named):
        commands += f"; list the rest with sprintctl item dep list --id {named[0]['blocked_item_id']}"
    return f"{closed}. Withdraw this item, or continue without the blocker: {commands}"


def abandoned_note(blockers: Iterable[Mapping]) -> str:
    """:func:`abandoned_reason` as a suffix for a refusal message."""
    reason = abandoned_reason(blockers)
    return f". {reason}" if reason else ""
