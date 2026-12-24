"""The review handoff: completed work as recorded, for a reviewer.

``sprintctl handoff --mode review`` builds this bundle from existing reads and
records nothing. It lists completed items only and says what the records do not
show. A canonical terminal decision, the notes people wrote, and results they
reported about their own work are three separate things here: only the first
settles acceptance.

The bundle is assembled from allow-listed fields, so reservations, open work
and resume guidance in the source reads never reach it.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .decisions import RESOLUTIONS, is_terminal, resolution_for

BUNDLE_VERSION = "1"
UNKNOWN = "unknown"

#: Notes that report a result, a commit or a check the author ran.
_REPORT_TYPES = frozenset({
    "commit", "commit.created", "git.commit", "test-result",
    "validation", "verification", "work.completed",
})
_REPORT_FIELDS = ("git_sha", "evidence_item_id", "evidence_event_id", "evidence_refs")
#: Position records for whoever continues the work, never review evidence.
_RESUME_PREFIXES = ("claim", "handoff", "lane.", "reservation", "session")

_ITEM_FIELDS = ("id", "title", "description", "aggregate_uuid", "status", "legacy", "created_at")
_SPRINT_FIELDS = ("id", "name", "goal", "status", "kind", "start_date", "end_date")
_DECISION_FIELDS = (
    "id", "kind", "rationale", "evidence_digests", "release_digest",
    "superseded_by_item_id", "actor", "legacy_source", "created_at",
)
_RELEASE_FIELDS = (
    "release_digest", "work_item_id", "item_revision", "revise_count",
    "acceptance_contract", "context_refs", "actor", "created_at",
)
_COMMIT_FIELDS = ("commit_sha", "remote_hint", "ref", "observed_at")
_REF_FIELDS = ("id", "ref_type", "url", "label")
_NOTE_FIELDS = (
    "summary", "detail", "tags", "git_sha", "git_branch",
    "evidence_item_id", "evidence_event_id", "evidence_refs",
)

#: Gaps that mean a read failed, not that the record is silent.
_UNREAD_GAPS = frozenset({
    "item-unavailable", "decisions-unavailable",
    "terminal-decision-unavailable", "release-unavailable",
})
_GAP_TEXT = {
    "no-terminal-decision": "no terminal decision is recorded; acceptance is unknown",
    "item-unavailable": "refs and notes could not be read",
    "decisions-unavailable": "decisions could not be read; acceptance is unknown",
    "terminal-decision-unavailable": "the item names a terminal decision that could not be read; acceptance is unknown",
    "resolution-mismatch": "the item and its decision disagree; acceptance is unknown",
    "no-rationale": "the decision gives no rationale",
    "no-evidence-digests": "the decision names no evidence",
    "no-release": "the decision names no release",
    "release-unavailable": "the named release could not be read",
    "release-other-item": "the named release belongs to another item",
}


def _pick(row: Mapping[str, Any], fields: Sequence[str]) -> dict[str, Any]:
    return {name: row.get(name) for name in fields}


def _payload(event: Mapping[str, Any]) -> Mapping[str, Any]:
    payload = event.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    return payload if isinstance(payload, Mapping) else {}


def _notes(events: Sequence[Mapping[str, Any]]) -> tuple[list[dict], list[dict], int]:
    """Split an item's events into decision notes, reported results and the rest."""
    decisions, reports, omitted = [], [], 0
    for event in events:
        kind = event["event_type"]
        payload = _payload(event)
        note = {
            "event_id": event["id"], "type": kind, "actor": event.get("actor"),
            "created_at": event.get("created_at"),
            **{name: payload[name] for name in _NOTE_FIELDS if payload.get(name)},
        }
        if kind == "decision":
            decisions.append(note)
        elif kind in _REPORT_TYPES or (
            not kind.startswith(_RESUME_PREFIXES)
            and any(payload.get(name) for name in _REPORT_FIELDS)
        ):
            reports.append(note)
        else:
            omitted += 1
    return decisions, reports, omitted


def _review_item(
    item: Mapping[str, Any],
    entry: Mapping[str, Any] | None,
    decisions: Sequence[Mapping[str, Any]] | None,
    read_release: Callable[[str], Mapping[str, Any] | None],
) -> dict[str, Any]:
    gaps: list[str] = []
    row: dict[str, Any] = {**_pick(item, _ITEM_FIELDS), "track": item.get("track_name")}

    terminal_id = item.get("terminal_decision_id")
    terminal = next((d for d in decisions or () if d["id"] == terminal_id), None)
    acceptance = UNKNOWN
    if terminal_id is None:
        gaps.append("no-terminal-decision")
    elif decisions is None:
        gaps.append("decisions-unavailable")
    elif terminal is None or not is_terminal(terminal["kind"]):
        terminal = None
        gaps.append("terminal-decision-unavailable")
    elif item.get("resolution") != resolution_for(terminal["kind"]):
        gaps.append("resolution-mismatch")
    else:
        acceptance = resolution_for(terminal["kind"])
    row["acceptance"] = acceptance
    row["decision"] = _pick(terminal, _DECISION_FIELDS) if terminal else None
    row["earlier_decisions"] = None if decisions is None else [
        _pick(d, _DECISION_FIELDS) for d in decisions if d is not terminal
    ]

    row["release"] = None
    if terminal is not None:
        if not terminal["rationale"]:
            gaps.append("no-rationale")
        if not terminal["evidence_digests"]:
            gaps.append("no-evidence-digests")
        digest = terminal["release_digest"]
        found = read_release(digest) if digest else None
        if not digest:
            gaps.append("no-release")
        elif found is None:
            gaps.append("release-unavailable")
        elif found["release"].get("work_item_id") != item["id"]:
            gaps.append("release-other-item")
        else:
            row["release"] = {
                **_pick(found["release"], _RELEASE_FIELDS),
                "commits": [_pick(commit, _COMMIT_FIELDS) for commit in found["commits"]],
            }

    if entry is None:
        gaps.append("item-unavailable")
        row.update(refs=None, decision_notes=None, reported_results=None, other_events=None)
    else:
        notes, reports, omitted = _notes(entry["events"])
        row.update(
            refs=[_pick(ref, _REF_FIELDS) for ref in entry["refs"]],
            decision_notes=notes, reported_results=reports, other_events=omitted,
        )
    row["gaps"] = gaps
    return row


def build_review_bundle(
    *,
    repo_id: str | None,
    sprint: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    entries: Mapping[int, Mapping[str, Any]],
    decisions: Mapping[int, Sequence[Mapping[str, Any]]],
    read_release: Callable[[str], Mapping[str, Any] | None],
    backend: str,
    atomic: bool,
    version: str,
    generated_at: str,
) -> dict[str, Any]:
    """Assemble the bundle; an id missing from ``entries`` or ``decisions`` was not readable.

    ``entries`` holds the ``refs`` and ``events`` of an item, as
    ``work.read.item`` returns them. ``read_release`` returns what
    ``work.read.release`` does, or None.
    """
    rows = [
        _review_item(item, entries.get(item["id"]), decisions.get(item["id"]), read_release)
        for item in items if item["status"] == "done"
    ]
    acceptance = Counter(row["acceptance"] for row in rows)
    unread = any(_UNREAD_GAPS.intersection(row["gaps"]) for row in rows)
    return {
        "bundle_type": "review-handoff",
        "bundle_version": BUNDLE_VERSION,
        "sprintctl_version": version,
        "generated_at": generated_at,
        "generated_from": {"command": "sprintctl handoff --mode review", "backend": backend},
        "repo_id": repo_id,
        "sprint": _pick(sprint, _SPRINT_FIELDS),
        "scope": "completed-items",
        "read_consistency": "single-snapshot" if atomic else "non-atomic",
        "completeness": "partial" if unread else "complete",
        "summary": {
            "completed_items": len(rows),
            "items_with_gaps": sum(1 for row in rows if row["gaps"]),
            "acceptance": {name: acceptance[name] for name in (*RESOLUTIONS, UNKNOWN)},
        },
        "items": rows,
    }


def terminal_text(value: Any) -> str:
    """One line of untrusted text with nothing a terminal would act on."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape", "backslashreplace").decode("ascii")
        for char in str(value)
    )


def _block(label: str, value: Any, indent: str = "  ") -> list[str]:
    """Untrusted text; continuation lines keep a bar so they cannot pose as output."""
    first, *rest = str(value).replace("\r\n", "\n").split("\n")
    return [f"{indent}{label}: {terminal_text(first)}",
            *(f"{indent}  | {terminal_text(line)}" for line in rest)]


def _decision_lines(label: str, decision: Mapping[str, Any]) -> list[str]:
    heading = f"{decision['kind']} #{decision['id']} by {decision['actor']} at {decision['created_at']}"
    if decision["superseded_by_item_id"] is not None:
        heading += f", superseded by item #{decision['superseded_by_item_id']}"
    lines = _block(label, heading)
    if decision["rationale"]:
        lines += _block("rationale", decision["rationale"], "    ")
    lines += [f"    evidence: {terminal_text(digest)}" for digest in decision["evidence_digests"]]
    return lines


def _note_lines(label: str, notes: Sequence[Mapping[str, Any]] | None) -> list[str]:
    if notes is None:
        return [f"  {label}: unknown"]
    lines = [] if notes else [f"  {label}: none"]
    for note in notes:
        lines += _block(label, f"{note['type']} #{note['event_id']} by {note['actor']} at {note['created_at']}")
        for name in _NOTE_FIELDS:
            if name in note:
                value = note[name]
                lines += _block(name, value if isinstance(value, (str, int)) else json.dumps(value), "    ")
    return lines


def render_review_text(bundle: Mapping[str, Any]) -> str:
    sprint, summary = bundle["sprint"], bundle["summary"]
    lines = [
        "REVIEW HANDOFF: completed items only, nothing recorded",
        *_block("repository", bundle["repo_id"] or "unknown", ""),
        *_block("sprint", f"#{sprint['id']} {sprint['name']} [{sprint['status']}]", ""),
        *_block("goal", sprint["goal"] or "-", ""),
        f"generated: {bundle['generated_at']} by sprintctl {bundle['sprintctl_version']}",
        f"reads: {bundle['read_consistency']}, {bundle['completeness']}",
        f"completed items: {summary['completed_items']} ("
        + ", ".join(f"{count} {name}" for name, count in summary["acceptance"].items()) + ")",
        "Notes and reported results are what their authors wrote. They are not acceptance.",
    ]
    for item in bundle["items"]:
        lines += ["", *_block(f"#{item['id']} [{item['acceptance']}]", item["title"], "")]
        lines += _block("track", item["track"])
        if item["description"]:
            lines += _block("description", item["description"])
        if item["decision"]:
            lines += _decision_lines("decision", item["decision"])
        for decision in item["earlier_decisions"] or ():
            lines += _decision_lines("earlier decision", decision)
        release = item["release"]
        if release:
            lines += _block("release", release["release_digest"])
            lines += _block("item revision", release["item_revision"], "    ")
            for commit in release["commits"]:
                lines += _block("commit", commit["commit_sha"], "    ")
        for ref in item["refs"] or ():
            label = f" ({ref['label']})" if ref["label"] else ""
            lines += _block("ref", f"{ref['ref_type']} {ref['url']}{label}")
        lines += _note_lines("decision note", item["decision_notes"])
        lines += _note_lines("reported result", item["reported_results"])
        if item["other_events"]:
            lines.append(f"  other events, not shown: {item['other_events']}")
        lines += [f"  gap: {_GAP_TEXT[gap]}" for gap in item["gaps"]]
    return "\n".join(lines)
