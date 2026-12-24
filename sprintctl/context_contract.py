"""Canonical v1 ``usage --context`` aggregate.

Both the legacy CLI and the served work application call this module.  Keeping
the derivation here prevents a served client from reconstructing a snapshot by
making individually consistent but collectively racy reads.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

from . import contracts, maintain
from . import depcore as _depcore
from . import dispatchcore as _dispatchcore
from . import reservation_policy as _reservation_policy
from .orientation import format_age


def _event_payload(event: dict[str, Any]) -> dict[str, Any]:
    payload = event.get("payload") or {}
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, str):
        try:
            decoded = json.loads(payload)
        except json.JSONDecodeError:
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}


def _summarize_event(event: dict[str, Any]) -> dict[str, Any]:
    payload = _event_payload(event)
    tags = payload.get("tags")
    return {
        "id": event["id"], "event_id": event["id"],
        "event_type": event["event_type"], "created_at": event["created_at"],
        "actor": event["actor"], "work_item_id": event.get("work_item_id"),
        "summary": payload.get("summary") or event["event_type"],
        "detail": payload.get("detail"), "tags": tags if isinstance(tags, list) else [],
    }


def _waiting(store: Any, sprint_id: int, backend: Any) -> list[dict[str, Any]]:
    return _depcore.waiting_items(
        backend.list_work_items(store, sprint_id=sprint_id, status="pending"),
        lambda ident: backend.list_blockers(store, ident),
    )


def _stale_after_hours() -> str:
    """Render the operator-configured staleness horizon for conflict prose."""
    hours = _reservation_policy.stale_after().total_seconds() / 3600
    return f"{hours:g}"


def _stale_summary(stale: list[dict[str, Any]]) -> str:
    ages = [row["activity_age_seconds"] for row in stale if row.get("activity_age_seconds") is not None]
    idle = f"idle up to {format_age(max(ages))}" if ages else "idle"
    return f"{len(stale)} active reservation(s) {idle} (stale after {_stale_after_hours()}h)."


def _conflicts(*, active_reservations, active_unreserved_items, blocked_items, stale_items, waiting, now):
    conflicts = []
    stale = [row for row in active_reservations if row.get("stale")]
    if stale:
        conflicts.append({"kind": "stale-reservation", "severity": "warning", "summary": _stale_summary(stale), "reservation_ids": [row["id"] for row in stale], "item_ids": [row["work_item_id"] for row in stale]})
    if active_unreserved_items:
        conflicts.append({"kind": "unreserved-active-work", "reason_code": "active-item-without-reservation", "severity": "warning", "summary": f"{len(active_unreserved_items)} active item(s) have no reservation and need resume, reassignment, or status triage.", "item_ids": [row["id"] for row in active_unreserved_items]})
    waiting = _depcore.resumable(waiting)
    if waiting:
        conflicts.append({"kind": "dependency-blocked", "severity": "warning", "summary": f"{len(waiting)} pending item(s) are waiting on unresolved blockers.", "item_ids": [row["id"] for row in waiting], **_depcore.blocker_fields(waiting)})
    if blocked_items:
        conflicts.append({"kind": "blocked-work", "severity": "warning", "summary": f"{len(blocked_items)} item(s) are explicitly blocked and need triage.", "item_ids": [row["id"] for row in blocked_items]})
    if stale_items:
        conflicts.append({"kind": "stale-work", "severity": "warning", "summary": f"{len(stale_items)} item(s) are stale and may be drifting out of date.", "item_ids": [row["id"] for row in stale_items]})
    return conflicts


def _next_action(*, active_reservations, active_unreserved_items, conflicts, ready_items, blocked_items, stale_items, waiting, authorities):
    if conflicts:
        first = conflicts[0]
        if first["kind"] == "stale-reservation":
            return {"kind": "review-stale-reservation", "summary": "Review or reassign the stale reservation.", "reservation_id": first["reservation_ids"][0], "item_id": first["item_ids"][0], "reason": first["summary"]}
        if first["kind"] == "unreserved-active-work":
            item = active_unreserved_items[0]
            return {"kind": "resume-unreserved-active-item", "summary": f"Resume or triage active item #{item['id']} because it has no reservation.", "item_id": item["id"], "reason": first["summary"]}
        if first["kind"] == "dependency-blocked":
            return _depcore.unblock_action(waiting, first["summary"])
        if first["kind"] == "blocked-work":
            item = blocked_items[0]
            return {"kind": "triage-blocked-item", "summary": f"Triage blocked item #{item['id']} before pulling new work.", "item_id": item["id"], "reason": first["summary"]}
        if first["kind"] == "stale-work":
            item = stale_items[0]
            return {"kind": "refresh-stale-item", "summary": f"Refresh stale item #{item['id']} before it drifts further.", "item_id": item["id"], "reason": first["summary"]}
    if active_reservations:
        row = active_reservations[0]
        return {"kind": "inspect-active-reservation", "summary": f"Inspect reserved item #{row['work_item_id']} before starting new work.", "reservation_id": row["id"], "item_id": row["work_item_id"], "reason": "Active reserved work already exists in this sprint."}
    suggestion = _dispatchcore.suggest_ready(ready_items, authorities)
    if suggestion is not None:
        return suggestion
    denied = _dispatchcore.denied_reason(ready_items) if ready_items else None
    if waiting:
        action = _depcore.resolve_blocker_action(waiting)
        return {**action, "reason": f"{denied} The other pending work waits on dependencies."} if denied else action
    if denied:
        return {"kind": "no-action", "summary": "No immediate action is suggested from current sprint state.", "reason": denied}
    return {"kind": "no-action", "summary": "No immediate action is suggested from current sprint state.", "reason": "There is no ready, active, blocked, or stale work to prioritize."}


def next_work_conflicts(conflicts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The conflicts ``next-work --explain`` lists; it leaves items outside the pending pool out."""
    return [row for row in conflicts if row["kind"] not in {"blocked-work", "stale-work"}]


def survey(
    store: Any, sprint: dict[str, Any], now: datetime, *, backend: Any,
    authorities: Collection[str] | None = None,
) -> dict[str, Any]:
    """Read a sprint once and derive its conflicts and its one next action.

    ``usage --context``, ``handoff``, ``next-work --explain`` and ``session
    resume`` all take their next action from here, so they cannot disagree.
    ``ready_items`` and ``waiting`` are assessed for a caller with ``authorities``.
    """
    active_reservations = backend.list_reservations_by_sprint(store, sprint["id"], active_only=True)
    report = maintain.check(store, sprint["id"], now, _m=backend)
    stale_items = [{"id": item["id"], "title": item["title"], "status": item["status"], "track": item["track_name"], "idle_seconds": item["idle_seconds"]} for item in report["stale_items"]]
    all_items = backend.list_work_items(store, sprint_id=sprint["id"])
    blocked_items = [{"id": item["id"], "title": item["title"], "track": item["track_name"]} for item in all_items if item["status"] == "blocked"]
    active_items = [{"id": item["id"], "title": item["title"], "track": item["track_name"]} for item in all_items if item["status"] == "active"]
    reserved = {row["work_item_id"] for row in active_reservations}
    active_unreserved = [item for item in active_items if item["id"] not in reserved]
    ready_items = _dispatchcore.assess(backend, store, backend.get_ready_items(store, sprint["id"]), authorities=authorities)
    waiting = _dispatchcore.assess(backend, store, _waiting(store, sprint["id"], backend), authorities=authorities)
    conflicts = _conflicts(active_reservations=active_reservations, active_unreserved_items=active_unreserved, blocked_items=blocked_items, stale_items=stale_items, waiting=waiting, now=now)
    return {
        "all_items": all_items, "active_items": active_items, "active_reservations": active_reservations,
        "active_unreserved_items": active_unreserved, "blocked_items": blocked_items, "stale_items": stale_items,
        "ready_items": ready_items, "waiting": waiting, "conflicts": conflicts, "findings": report["findings"],
        "next_action": _next_action(active_reservations=active_reservations, active_unreserved_items=active_unreserved, conflicts=conflicts, ready_items=ready_items, blocked_items=blocked_items, stale_items=stale_items, waiting=waiting, authorities=authorities),
    }


def build_context_contract(
    store: Any, sprint: dict[str, Any], now: datetime, *, backend: Any,
    authorities: Collection[str] | None = None,
) -> dict[str, Any]:
    """Build the frozen ContextContract v1 from one backend snapshot."""
    found = survey(store, sprint, now, backend=backend, authorities=authorities)
    all_items = found["all_items"]
    ready_items = [{"id": item["id"], "title": item["title"], "track": item["track_name"]} for item in found["ready_items"]]
    recent_decisions = [_summarize_event(event) for event in reversed(backend.list_knowledge_candidates(store, sprint["id"])[-5:])]
    conflicts = found["conflicts"] + [row for row in found["findings"] if row["reason_code"] != "active-item-without-reservation"]
    return contracts.ContextContract(
        sprint={key: sprint.get(key) for key in ("id", "name", "goal", "status", "start_date", "end_date")},
        summary={"total": len(all_items), "done": sum(item["status"] == "done" for item in all_items), "active": len(found["active_items"]), "pending": sum(item["status"] == "pending" for item in all_items), "blocked": len(found["blocked_items"]), "stale": len(found["stale_items"]), "ready": len(ready_items), "waiting_on_dependencies": len(found["waiting"]), "active_reservations": len(found["active_reservations"]), "active_unreserved": len(found["active_unreserved_items"])},
        active_reservations=found["active_reservations"], active_unreserved_items=found["active_unreserved_items"], conflicts=conflicts,
        ready_items=ready_items, blocked_items=found["blocked_items"], stale_items=found["stale_items"],
        recent_decisions=recent_decisions, next_action=found["next_action"],
    ).to_dict()
