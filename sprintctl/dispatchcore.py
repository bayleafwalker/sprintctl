"""What the store can prove against starting an item.

``ready`` means that no recorded dependency holds the item. That is not
permission to start it, so an assessment is ``False`` with reasons, or
``"unknown"``; it is never ``True``.

A dispatch hold is a ``dispatch-hold`` event. A clear names the hold it ends
by ``hold_id``, so a hold set while another one is being cleared stays.
"""
from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Mapping
from typing import Any
from uuid import uuid4

HOLD_EVENT_TYPE = "dispatch-hold"
HOLD_KINDS = ("do-not-dispatch", "external-dependency")
ASSESSMENT_FIELDS = ("graph_ready", "dispatch_admissible", "reasons")
#: The operations that start an item, and the authority each needs. Either is enough.
START_AUTHORITIES = {
    "work.lifecycle.arbitrate": "work:lifecycle",
    "work.lease.acquire-v1": "work:claim",
}

#: ``event:<id>`` names a hold written by a runtime that did not issue ids.
_HOLD_ID = re.compile(r"[0-9a-f]{32}|event:[1-9][0-9]*")
_NO_DOC = re.compile(r"\s*no[ -]doc:", re.IGNORECASE)
_FIELDS = {
    "set": ({"action", "kind", "summary"}, {"detail"}),
    "clear": ({"action", "hold_id", "summary"}, {"detail"}),
}


def prepare_hold(
    payload: Any, sprint_id: int, item: Mapping[str, Any] | None, events: Iterable[Mapping[str, Any]]
) -> dict:
    """Validate a hold written by a caller and give a new hold its id.

    ``item`` is locked and ``events`` are its hold events read after that. A
    carryover locks the same item, so it copies the hold or this is refused.
    """
    data = dict(payload) if isinstance(payload, Mapping) else {}
    action = data.get("action")
    if not isinstance(action, str) or action not in _FIELDS:
        raise ValueError("dispatch-hold payload needs action 'set' or 'clear'")
    required, optional = _FIELDS[action]
    if not required <= set(data) <= required | optional:
        raise ValueError(
            f"dispatch-hold {action} takes {', '.join(sorted(required))}"
            f" and optionally {', '.join(sorted(optional))}"
        )
    if any(not isinstance(value, str) or not value.strip() for value in data.values()):
        raise ValueError("dispatch-hold fields must be non-empty strings")
    if item is None or item["sprint_id"] != sprint_id:
        raise ValueError("a dispatch hold needs a work item and that item's own sprint")
    if item["status"] == "done":
        raise ValueError(f"item #{item['id']} is done; a dispatch hold there has no effect")
    if action == "set":
        if data["kind"] not in HOLD_KINDS:
            raise ValueError(f"dispatch-hold kind must be one of: {', '.join(HOLD_KINDS)}")
        return {**data, "hold_id": uuid4().hex}
    if data["hold_id"] not in _holds(events):
        raise ValueError(f"item #{item['id']} has no dispatch hold {data['hold_id']}")
    return data


def _payload(event: Mapping[str, Any]) -> dict:
    payload = event["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload or "{}")
    return payload if isinstance(payload, dict) else {}


def _text(value: Any, default: str) -> str:
    return value if isinstance(value, str) and value.strip() else default


def _holds(events: Iterable[Mapping[str, Any]]) -> dict[str, dict]:
    """Every hold set on one item, by id, whether or not it was cleared.

    An older runtime stores this event type without checking it. Anything that
    is not a clear counts as a hold there, so a hold is never lost silently.
    """
    holds = {}
    for event in events:
        payload = _payload(event)
        if payload.get("action") != "clear":
            hold_id = payload.get("hold_id")
            if not isinstance(hold_id, str) or not _HOLD_ID.fullmatch(hold_id):
                hold_id = f"event:{event['id']}"
            holds[hold_id] = {
                "hold_id": hold_id,
                "event_id": event["id"],
                "kind": payload.get("kind") if payload.get("kind") in HOLD_KINDS else HOLD_KINDS[0],
                "summary": _text(payload.get("summary"), "Dispatch hold without a summary."),
                "set_by": _text(payload.get("set_by"), event["actor"]),
            }
    return holds


def active_holds(events: Iterable[Mapping[str, Any]]) -> list[dict]:
    """The holds of one item that no clear names, whatever order they committed in."""
    events = list(events)
    cleared = {
        str(payload.get("hold_id")) for payload in map(_payload, events)
        if payload.get("action") == "clear"
    }
    return [hold for hold_id, hold in _holds(events).items() if hold_id not in cleared]


def carried_hold_payload(hold: Mapping[str, Any]) -> dict:
    return {
        "action": "set", "kind": hold["kind"], "summary": hold["summary"], "hold_id": hold["hold_id"],
        "set_by": hold["set_by"], "copied_from_event_id": hold["event_id"],
    }


def _reason(kind: str, source: str, summary: str, **extra: Any) -> dict:
    return {"kind": kind, "source": source, "summary": summary, **extra}


def _dependency_reasons(row: Mapping[str, Any]) -> list[dict]:
    """Reasons from a ``depcore.waiting_items`` row; a ready item has none."""
    local = zip(row.get("unresolved_blocker_ids", ()), row.get("unresolved_blocker_titles", ()))
    return [
        _reason("unresolved-dependency", f"item:{ident}", f"Waits on #{ident} {title}")
        for ident, title in local
    ] + [
        _reason(
            "external-dependency", f"project-dep:{view['project_dep_id']}",
            f"Waits on {view['ref']} {view['title']}" if view["ref"]
            else "Waits on an item in a repository you cannot read",
        )
        for view in row.get("unresolved_remote_blockers", ())
    ]


def _without_governing_artifact(backend: Any, store: Any, item_ids: list[int]) -> set[int]:
    """Items with neither a doc ref nor a ``No doc:`` decision.

    A carried copy has no refs of its own, so its sources are looked up too.
    """
    missing = set()
    origins = {ident: ident for ident in item_ids}
    seen = {ident: {ident} for ident in item_ids}
    while origins:
        current = sorted(set(origins.values()))
        refs = backend.list_refs_for_items(store, current)
        shaped = {ident for ident in current if any(r["ref_type"] == "doc" for r in refs.get(ident, ()))}
        source: dict[int, int] = {}
        for event in backend.list_item_events(store, current, ["decision", "carryover"]):
            payload = _payload(event)
            if event["event_type"] == "carryover":
                if type(payload.get("original_item_id")) is int:
                    source[event["work_item_id"]] = payload["original_item_id"]
            elif _NO_DOC.match(str(payload.get("summary") or "")):
                shaped.add(event["work_item_id"])
        following = {}
        for ident, origin in origins.items():
            if origin in shaped:
                continue
            if origin in source and source[origin] not in seen[ident]:
                following[ident] = source[origin]
                seen[ident].add(source[origin])
            else:
                missing.add(ident)
        origins = following
    return missing


def assess(
    backend: Any, store: Any, rows: list[dict], *, authorities: Collection[str] | None = None
) -> list[dict]:
    """Add ``graph_ready``, ``dispatch_admissible`` and ``reasons`` to pending items.

    ``rows`` are ready items or ``depcore.waiting_items`` rows. ``authorities``
    are the caller's; None means the caller is not known.
    """
    if not rows:
        return []
    item_ids = [row["id"] for row in rows]
    events: dict[int, list[dict]] = {}
    for event in backend.list_item_events(store, item_ids, [HOLD_EVENT_TYPE]):
        events.setdefault(event["work_item_id"], []).append(event)
    unshaped = _without_governing_artifact(backend, store, item_ids)
    caller = []
    needed = START_AUTHORITIES.values()
    if authorities is not None and not set(needed) & set(authorities):
        caller.append(_reason(
            "missing-authority", "caller",
            f"You have none of {', '.join(needed)}; starting work needs one.",
        ))
    assessed = []
    for row in rows:
        dependencies = _dependency_reasons(row)
        reasons = dependencies + [
            _reason(hold["kind"], f"event:{hold['event_id']}", hold["summary"],
                    hold_id=hold["hold_id"], set_by=hold["set_by"])
            for hold in active_holds(events.get(row["id"], ()))
        ]
        if row["id"] in unshaped:
            reasons.append(_reason(
                "missing-governing-artifact", f"item:{row['id']}",
                "No doc ref and no 'No doc:' decision is recorded.",
            ))
        reasons += caller
        assessed.append({
            **row,
            "graph_ready": not dependencies,
            "dispatch_admissible": False if reasons else "unknown",
            "reasons": reasons or [_reason(
                "dispatch-context-required", "store",
                "Nothing recorded forbids starting. Intent, basis and whether named "
                "documents exist are not checked here.",
            )],
        })
    return assessed


def without_holds(rows: list[dict]) -> list[dict]:
    """The assessed items that may be suggested as the next action."""
    return [row for row in rows if not any("hold_id" in reason for reason in row["reasons"])]


def name_holds(action: dict, ready: list[dict]) -> dict:
    """Say so when every ready item is held, instead of reporting no work."""
    if action["kind"] != "no-action" or not ready:
        return action
    held = ", ".join(f"#{row['id']}" for row in ready)
    return {**action, "reason": f"Every ready item has a dispatch hold: {held}."}


def denial_lines(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """One line per item that must not be started; older servers send no assessment."""
    return [
        f"#{row['id']} {row['title']}: " + "; ".join(
            f"{reason['summary']} ({reason['kind']}, {reason['source']})" for reason in row["reasons"]
        )
        for row in rows if row.get("dispatch_admissible") is False
    ]
