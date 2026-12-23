"""When a dependency edge still holds its dependent work.

One rule for every reader and writer in both backends: readiness reports,
activation, claims, outcome reports and completion assessment. Rows are those
of ``depcore.list_deps_blocking``. This module reads nothing and decides no
item's status.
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


def is_abandoned(blocker: Mapping) -> bool:
    """True when the blocker is closed without having been delivered."""
    return (
        blocker["blocker_status"] == "done"
        and blocker.get("blocker_resolution") in ABANDONED_RESOLUTIONS
    )


def is_unresolved(blocker: Mapping) -> bool:
    """True while a :func:`list_deps_blocking` row still holds its dependent."""
    return blocker["blocker_status"] != "done" or is_abandoned(blocker)


def abandoned_note(blockers: Iterable[Mapping]) -> str:
    """Suffix for a refusal, naming blockers that can no longer complete."""
    abandoned = [
        f"#{b['item_id']} was {b['blocker_resolution']}" for b in blockers if is_abandoned(b)
    ]
    if not abandoned:
        return ""
    return (
        f" ({', '.join(abandoned)}; withdraw this item, or remove the dependency to continue)"
    )
