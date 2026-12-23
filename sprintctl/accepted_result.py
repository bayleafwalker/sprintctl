"""One work item's result as a portable packet of owner records and their joins.

The packet is built from existing owner reads, a customer work archive, or both
plus supplied effect reads. It carries the records, every join the records
themselves declare, and what is absent. A join is never inferred: a record that
names nothing stays unjoined, and a join whose target is not held is reported
as ``missing`` (the source was read and does not have it) or ``unknown`` (the
source does not carry that class). Nothing here grants authority.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Callable, Iterable, Mapping

from . import effect_attempt_pg, effect_intent, effect_verification, releases
from .contracts import ACCEPTED_RESULT_IMPORTED_EVENT_TYPE
from .result_packet import PacketError, _digest, _fields, _sha, _timestamp, canonical, decode

SCHEMA = "sprintctl-accepted-result-packet/v1"
IMPORTED_EVENT_TYPE = ACCEPTED_RESULT_IMPORTED_EVENT_TYPE
LIMITATIONS = [
    "Source authenticity is unverified; no authority, acceptance or permission is conferred.",
    "Dropping a record that no other record names is visible only against an independently held packet digest.",
    "Evidence digests on a Decision identify bytes; the bytes are not held here.",
    "Application by a target is only what an attempt or intent record reports; it is not observed here.",
]

# type -> (role, evidence class, projected fields). Session handles, replay keys
# and activity clocks are deliberately not projected.
_TYPES: dict[str, tuple[str, str, str]] = {
    "item": ("request", "owner-record",
             "id title description status resolution priority terminal_decision_id aggregate_uuid created_at updated_at"),
    "release": ("request", "owner-record",
                "id work_item_id item_revision revise_count release_digest acceptance_contract context_refs created_at actor"),
    "reservation": ("attempt", "advisory-reservation",
                    "id work_item_id actor role state release_digest interruption_reason created_at released_at"),
    "effect_attempt": ("attempt", "owner-authorization", "authorization authorization_digest state"),
    "release_commit": ("artifact", "observed-commit", "id release_digest commit_sha observed_at"),
    "report": ("artifact", "worker-report",
               "report_id work_item_id principal_id outcome summary payload checks payload_digest disposition "
               "reason_code verification_profile decision_id created_at"),
    "effect_intent": ("artifact", "proposed-effect", " ".join((
        "intent_id revision canonical_intent_digest state release_digest item_id run_id proposer_principal repository",
        "base_commit title rationale unified_diff created_at acceptance rejection application"))),
    "review_receipt": ("receipt", "human-review-receipt",
                       "item_id report_id payload_digest release_digest decision_id reviewer_principal_id"),
    "protected_receipt": ("receipt", "protected-verification",
                          "intent_id run_id item_id evidence_digest entry_digest verifier_principal receipt"),
    "event": ("observation", "recorded-event", "id work_item_id source_type actor event_type payload created_at"),
    "evidence": ("observation", "run-evidence",
                 "run_id item_id kind ref digest collector validity claims provenance chain_seq chain_prev_digest"),
    "attempt_event": ("observation", "attempt-event", " ".join((
        "repo_id attempt_id event_seq event_kind authorization_digest previous_event_digest event_digest payload",
        "created_at"))),
    "decision": ("decision", "owner-decision",
                 "id kind work_item_id release_digest evidence_digests rationale actor superseded_by_item_id "
                 "legacy_source created_at"),
    # The blocker's state is what the owner read said; the blocker itself is another packet.
    "dependency": ("request", "declared-dependency",
                   "id item_id blocked_item_id blocker_title blocker_status blocker_resolution created_at"),
    "reference": ("reference", "declared-reference", "id work_item_id ref_type url label created_at"),
}
_KEYS = {"release": "release_digest", "report": "report_id", "effect_intent": "intent_id",
         "review_receipt": "decision_id"}
ROLES = ("request", "attempt", "artifact", "receipt", "observation", "decision", "reference")
_CARRIED = ("complete", "referenced-only", "supplied-only", "not-carried")
_STORE_CARRIED = {
    **{kind: "complete" for kind in ("item", "release", "reservation", "release_commit", "event", "decision", "dependency",
                                      "reference")},
    **{kind: "not-carried" for kind in ("effect_attempt", "report", "effect_intent", "review_receipt",
                                        "protected_receipt", "evidence", "attempt_event")},
}
_ARCHIVE = {"items": "item", "releases": "release", "release_commits": "release_commit", "decisions": "decision",
            "reports": "report", "acceptance_receipts": "review_receipt", "references": "reference", "dependencies": "dependency"}


def _key(kind: str, content: Mapping[str, Any]) -> str:
    if kind in ("protected_receipt", "evidence"):
        return f"{kind}:{content['run_id']}/{content['item_id']}"
    if kind == "effect_attempt":
        return f"{kind}:{content['authorization']['attempt_id']}"
    if kind == "attempt_event":
        return f"{kind}:{content['attempt_id']}/{content['event_seq']}"
    return f"{kind}:{content[_KEYS.get(kind, 'id')]}"


def _instant(value: Any) -> Any:
    """One spelling per instant, so a backend move keeps the record digests."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return value


def _record(kind: str, row: Mapping[str, Any]) -> dict:
    role, evidence_class, fields = _TYPES[kind]
    # An attempt event's own digest covers its exact timestamp spelling.
    content = {
        name: _instant(row[name]) if name.endswith("_at") and kind != "attempt_event" else row[name]
        for name in fields.split() if name in row
    }
    if kind == "event":
        payload = content.get("payload")
        payload = json.loads(payload) if isinstance(payload, str) else dict(payload or {})
        for private in ("idempotency_key", "session_id"):
            payload.pop(private, None)
        content["payload"] = payload
    content = decode(canonical(content))
    return {"key": _key(kind, content), "type": kind, "role": role, "evidence_class": evidence_class,
            "content": content, "content_sha256": _digest(content)}


# -- sources ------------------------------------------------------------------

def read_store(backend: Any, store: Any, item_id: int) -> tuple[list[tuple[str, dict]], dict, dict]:
    """Read one item through the backend functions SQLite and PostgreSQL share."""
    current = backend.get_work_item_with_edit_revision(store, item_id)
    if current is None:
        raise PacketError(f"item #{item_id} was not found")
    item, edit_revision = current
    rows = [("item", item)]
    for release in backend.list_releases(store, item_id):
        rows.append(("release", release))
        rows += [("release_commit", row) for row in backend.list_release_commits(store, release["release_digest"])]
    rows += [("decision", row) for row in backend.list_decisions(store, item_id)]
    rows += [("reservation", row) for row in backend.list_reservations(store, item_id, active_only=False)]
    rows += [("event", row) for row in backend.list_events(store, item["sprint_id"]) if row["work_item_id"] == item_id]
    rows += [("reference", row) for row in backend.list_refs(store, item_id)]
    rows += [("dependency", row) for row in backend.list_deps_blocking(store, item_id)]
    return rows, dict(_STORE_CARRIED), {
        "kind": "store", "reads": "one-snapshot", "observed_at": None,
        "item_revision": edit_revision, "status_revision": backend.item_status_revision(item)}


def read_served(read_item: Callable[[], dict], read_decisions: Callable[[], dict], read_reservations: Callable[[], dict],
                read_release: Callable[[str], dict | None]) -> tuple[list[tuple[str, dict]], dict, dict]:
    """Compose existing owner reads; they are separate calls, not one snapshot."""
    shown = read_item()
    item = shown["item"]
    decisions = read_decisions()["decisions"]
    reservations = read_reservations()["reservations"]
    rows = [("item", item)]
    named = sorted({row["release_digest"] for row in (*decisions, *reservations) if row.get("release_digest")})
    for digest in named:
        found = read_release(digest)
        if found is not None:
            rows.append(("release", found["release"]))
            rows += [("release_commit", row) for row in found["commits"]]
    rows += [("decision", row) for row in decisions]
    rows += [("reservation", row) for row in reservations]
    rows += [("event", row) for row in shown["events"]]
    rows += [("reference", row) for row in shown["refs"]]
    rows += [("dependency", row) for row in shown["deps"]["blocked_by"]]
    # The owner has no per-item release listing: only releases another record names are read.
    carried = {**_STORE_CARRIED, "release": "referenced-only", "release_commit": "referenced-only"}
    return rows, carried, {
        "kind": "served-reads", "reads": "separate-calls", "observed_at": None,
        "item_revision": item.get("edit_revision"), "status_revision": item.get("status_revision")}


def read_archive(value: dict, item_id: int) -> tuple[str, list[tuple[str, dict]], dict, dict]:
    """Select one item from a customer work archive or a restored source read."""
    from .work_archive_validation import validate_archive

    if set(value) == {"history"}:
        value = (value["history"] or {}).get("source_archive")
    if not isinstance(value, dict) or not isinstance(value.get("repo_id"), str):
        raise PacketError("a work archive or a restored-source response is required")
    try:
        validate_archive(value, expected_repo_id=value["repo_id"])
    except ValueError as exc:
        raise PacketError(str(exc)) from exc
    digests = {row["release_digest"] for row in value["releases"] if row["work_item_id"] == item_id}
    rows = []
    for section, kind in _ARCHIVE.items():
        for row in value[section]:
            owner = {"item": "id", "review_receipt": "item_id", "dependency": "blocked_item_id"}.get(kind, "work_item_id")
            if row["release_digest"] in digests if kind == "release_commit" else row[owner] == item_id:
                if kind == "dependency":
                    blocker = next(entry for entry in value["items"] if entry["id"] == row["item_id"])
                    row = {**row, "blocker_title": blocker["title"], "blocker_status": blocker["status"],
                           "blocker_resolution": blocker["resolution"]}
                rows.append((kind, row))
    if not any(kind == "item" for kind, _ in rows):
        raise PacketError(f"item #{item_id} is not in the archive")
    carried = {kind: "complete" if kind in _ARCHIVE.values() else "not-carried" for kind in _TYPES}
    return value["repo_id"], rows, carried, {
        "kind": "work-archive", "reads": "one-snapshot", "observed_at": _instant(value["observed_at"]),
        "item_revision": None, "status_revision": None}


def read_effect(value: dict, repo_id: str) -> list[tuple[str, dict]]:
    """Rows of one work.effect.get, attempt-get or evidence.entry owner response."""
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import ValidationError
    from .vuoro_adapter import WORK_OPERATION_CONTRACTS

    shapes = {"intent": "work.effect.get-v1", "authorization": "work.effect.attempt-get-v1", "item": "work.evidence.entry-v1"}
    operation = next((name for field, name in shapes.items() if isinstance(value, dict) and field in value), None)
    if operation is None:
        raise PacketError("supported owner reads are " + ", ".join(shapes.values()))
    contract = next(entry for entry in WORK_OPERATION_CONTRACTS if entry.name == operation)
    try:
        Draft202012Validator(contract.result_schema).validate(value)
    except ValidationError as exc:
        raise PacketError(f"owner read does not match the {operation} schema") from exc
    if value.get("repo_id") != repo_id:
        raise PacketError("owner read is for a different repository")
    if "intent" in value:
        intent = value["intent"]
        rows = [("effect_intent", intent)]
        binding = (intent.get("acceptance") or {}).get("verification")
        if binding:
            rows.append(("protected_receipt", {**binding, "intent_id": intent["intent_id"]}))
        return rows
    if "authorization" in value:
        return [("effect_attempt", value)] + [("attempt_event", row) for row in value["events"]]
    return [("evidence", {**value["item"], "run_id": value["run_id"]})] if value["item"] else []


# -- derivation ----------------------------------------------------------------

def _derive(records: list[dict], carried: Mapping[str, str]) -> dict:
    """Recompute joins, coverage and closure from the records alone."""
    held = {record["key"]: record for record in records}
    by_type: dict[str, list[dict]] = {kind: [] for kind in _TYPES}
    for record in records:
        by_type[record["type"]].append(record)
    links: list[dict] = []

    def link(name, source, target, *, kind=None, absent=None, together=False):
        """``target`` is the declared key, or None when the record declares none.

        ``together``: one owner response carries both ends, so an absent target was lost.
        """
        if target is not None and target in held:
            state, reason = "present", None
        elif target is None:
            state, reason = absent or ("missing", "not-declared")
        elif together or kind is not None and carried[kind] in ("complete", "referenced-only"):
            state, reason = "missing", "named-record-absent"
        else:
            state, reason = "unknown", "class-not-carried"
        links.append({"type": name, "from": source["key"], "to": target, "state": state, "reason": reason})

    def named(kind, value):
        return None if value is None else f"{kind}:{value}"

    item = by_type["item"][0]
    subject = item["content"]
    if subject["status"] == "done":
        link("item-terminal-decision", item, named("decision", subject.get("terminal_decision_id")), kind="decision",
             absent=("missing", "closed-without-a-decision"))
    contracts = {}
    for release in by_type["release"]:
        contracts[release["content"]["release_digest"]] = release["content"]["acceptance_contract"]
        link("release-item", release, named("item", release["content"]["work_item_id"]), kind="item")
    for kind in ("reservation", "report", "event", "reference", "decision"):
        for record in by_type[kind]:
            link(f"{kind}-item", record, named("item", record["content"]["work_item_id"]), kind="item")
    for record in by_type["dependency"]:
        link("dependency-item", record, named("item", record["content"]["blocked_item_id"]), kind="item")
    for record in by_type["reservation"]:
        if record["content"]["role"] == "execution":
            link("attempt-release", record, named("release", record["content"].get("release_digest")), kind="release")
    for record in by_type["release_commit"]:
        link("commit-release", record, named("release", record["content"]["release_digest"]), kind="release")
    for record in by_type["event"]:
        body = record["content"]["payload"]
        if record["content"]["event_type"] == "item-decided" and body.get("decision_id") is not None:
            link("event-decision", record, named("decision", body["decision_id"]), kind="decision")
        if record["content"]["event_type"].startswith("reservation.") and body.get("reservation_id") is not None:
            link("event-attempt", record, named("reservation", body["reservation_id"]), kind="reservation")

    digests: dict[str, str] = {}
    for record in by_type["report"]:
        digests[record["content"]["payload_digest"]] = record["key"]
        if record["content"]["disposition"] == "settled":
            link("report-decision", record, named("decision", record["content"].get("decision_id")), kind="decision")
    for record in by_type["evidence"]:
        digests.setdefault(record["content"]["digest"].removeprefix("sha256:"), record["key"])
    for record in by_type["protected_receipt"]:
        digests[record["content"]["evidence_digest"].removeprefix("sha256:")] = record["key"]

    for record in by_type["decision"]:
        body = record["content"]
        if body["kind"] == "supersede":
            link("decision-superseding-item", record, named("item", body["superseded_by_item_id"]))
        if body["kind"] != "accept":
            continue
        link("decision-release", record, named("release", body.get("release_digest")), kind="release",
             absent=("missing", "decision-binds-no-release"))
        contract = contracts.get(body.get("release_digest"), {})
        reviewed = contract.get("review_protocol") == releases.BROWSER_REVIEW_PROTOCOL
        if not body["evidence_digests"]:
            link("decision-evidence", record, None, absent=("missing", "decision-names-no-evidence"))
        for digest in body["evidence_digests"]:
            if digest in digests:
                link("decision-evidence", record, digests[digest])
            elif reviewed:
                # A browser review accepts exactly one report, so its digest must be one.
                link("decision-evidence", record, f"sha256:{digest}", kind="report")
            else:
                links.append({"type": "decision-evidence", "from": record["key"], "to": f"sha256:{digest}",
                              "state": "unknown", "reason": "no-held-record-has-this-digest"})
        if reviewed:
            link("decision-review-receipt", record, f"review_receipt:{body['id']}", kind="review_receipt")
        if _requires_effect(contract) and not any(
                intent["content"].get("release_digest") == body["release_digest"] for intent in by_type["effect_intent"]):
            link("release-effect-intent", record, None, absent=("unknown", "required-effect-record-not-supplied"))

    for record in by_type["review_receipt"]:
        body = record["content"]
        link("receipt-decision", record, named("decision", body["decision_id"]), kind="decision")
        link("receipt-report", record, named("report", body["report_id"]), kind="report")
        link("receipt-release", record, named("release", body["release_digest"]), kind="release")
    for record in by_type["effect_intent"]:
        body = record["content"]
        link("intent-item", record, named("item", body["item_id"]), kind="item")
        link("intent-release", record, named("release", body.get("release_digest")), kind="release")
        link("intent-run", record, named("run", body["run_id"]))
        if body["state"] in ("accepted", "applied"):
            binding = (body.get("acceptance") or {}).get("verification")
            if binding:
                link("intent-receipt", record, f"protected_receipt:{binding['run_id']}/{binding['item_id']}",
                     together=True)
            elif _requires_effect(contracts.get(body.get("release_digest"), {})):
                link("intent-receipt", record, None, absent=("missing", "required-receipt-not-bound"))
    for record in by_type["protected_receipt"]:
        body = record["content"]
        link("receipt-intent", record, named("effect_intent", body["intent_id"]), together=True)
        link("receipt-evidence", record, f"evidence:{body['run_id']}/{body['item_id']}", kind="evidence")
    chain = {(row["content"]["run_id"], row["content"]["chain_seq"]): row["key"] for row in by_type["evidence"]}
    for record in by_type["evidence"]:
        body = record["content"]
        link("evidence-run", record, named("run", body["run_id"]))
        if body["chain_seq"]:
            before = chain.get((body["run_id"], body["chain_seq"] - 1))
            link("evidence-previous", record, before or f"evidence:{body['run_id']}#{body['chain_seq'] - 1}", kind="evidence")
    for record in by_type["effect_attempt"]:
        body = record["content"]["authorization"]
        link("effect-attempt-item", record, named("item", body["work_item_id"]), kind="item")
        link("effect-attempt-intent", record, named("effect_intent", body["intent_id"]), kind="effect_intent")
        link("effect-attempt-release", record, named("release", body["release_digest"]), kind="release")
        # The state column names how many chain events the owner must hold.
        for sequence in range(1 if record["content"]["state"] == "accepted" else 2):
            link("attempt-history", record, f"attempt_event:{body['attempt_id']}/{sequence}", together=True)
    for record in by_type["attempt_event"]:
        body = record["content"]
        link("effect-event-attempt", record, named("effect_attempt", body["attempt_id"]), together=True)
        if body["event_seq"]:
            link("effect-event-previous", record, f"attempt_event:{body['attempt_id']}/{body['event_seq'] - 1}",
                 together=True)

    links.sort(key=lambda row: (row["type"], row["from"], row["to"] or ""))
    coverage = {}
    for role in ROLES:
        kinds = [kind for kind, (owner, _, _) in _TYPES.items() if owner == role]
        count = sum(len(by_type[kind]) for kind in kinds)
        not_carried = [kind for kind in kinds if carried[kind] == "not-carried"]
        state = "present" if count else "unknown" if not_carried else "missing"
        coverage[role] = {"state": state, "records": count, "classes_not_carried": not_carried}
    states = {row["state"] for row in links}
    closure = {"state": "open" if "missing" in states else "unknown" if "unknown" in states else "closed",
               "present": sum(row["state"] == "present" for row in links),
               "missing": sum(row["state"] == "missing" for row in links),
               "unknown": sum(row["state"] == "unknown" for row in links)}
    return {"links": links, "coverage": coverage, "closure": closure}


def _requires_effect(contract: Mapping[str, Any]) -> bool:
    return bool(contract.get("effect_verification_required") or "effect_check_revisions" in contract)


def _owner_digest_problems(records: list[dict]) -> list[str]:
    """Check each digest an owner computed over content the packet holds."""
    from .pg import evidence_entry_digest, outcome_payload_digest

    problems = []
    by_type: dict[str, list[dict]] = {kind: [] for kind in _TYPES}
    for record in records:
        by_type[record["type"]].append(record["content"])
    evidence = {(row["run_id"], row["item_id"]): row for row in by_type["evidence"]}
    chain = {(row["run_id"], row["chain_seq"]): row for row in by_type["evidence"]}
    intents = {row["intent_id"]: row for row in by_type["effect_intent"]}
    decisions = {row["id"]: row for row in by_type["decision"]}
    reports = {row["report_id"]: row for row in by_type["report"]}
    events = {(row["attempt_id"], row["event_seq"]): row for row in by_type["attempt_event"]}
    attempts = {row["authorization"]["attempt_id"]: row for row in by_type["effect_attempt"]}

    def check(kind, content, agrees, message):
        if not agrees:
            problems.append(f"{_key(kind, content)}: {message}")

    item = by_type["item"][0]
    terminal = decisions.get(item.get("terminal_decision_id"))
    if terminal is not None:
        resolution = {"accept": "accepted", "reject": "rejected", "withdraw": "withdrawn", "supersede": "superseded"}
        check("item", item, resolution.get(terminal["kind"]) == item["resolution"],
              "resolution differs from its terminal Decision")
    for row in by_type["release"]:
        check("release", row, releases.release_digest(
            item["aggregate_uuid"], row["item_revision"], row["acceptance_contract"], row["context_refs"],
        ) == row["release_digest"], "content does not have the recorded Release digest")
    for row in by_type["report"]:
        check("report", row, outcome_payload_digest(
            row["outcome"], row["summary"], row["payload"], row["checks"]
        ) == row["payload_digest"], "content does not have the recorded payload digest")
        decision = decisions.get(row.get("decision_id"))
        if decision is not None:
            check("report", row, row["payload_digest"] in decision["evidence_digests"],
                  "its Decision does not name the payload digest")
    for row in by_type["event"]:
        body, decision = row["payload"], decisions.get(row["payload"].get("decision_id"))
        if row["event_type"] == "item-decided" and decision is not None:
            check("event", row, body.get("kind") == decision["kind"]
                  and body.get("release_digest") == decision.get("release_digest"),
                  "differs from the Decision it records")
    for row in by_type["review_receipt"]:
        report, decision = reports.get(row["report_id"]), decisions.get(row["decision_id"])
        check("review_receipt", row, (report is None or report["payload_digest"] == row["payload_digest"])
              and (decision is None or decision.get("release_digest") == row["release_digest"]),
              "differs from the report or Decision it binds")
    for row in by_type["effect_intent"]:
        check("effect_intent", row, effect_intent.canonical_intent_digest(row) == row["canonical_intent_digest"],
              "content does not have the recorded intent digest")
    for row in by_type["protected_receipt"]:
        intent, entry = intents.get(row["intent_id"]), evidence.get((row["run_id"], row["item_id"]))
        artifact = row["receipt"].get("artifact") or {}
        check("protected_receipt", row, effect_verification.receipt_digest(row["receipt"]) == row["evidence_digest"],
              "content does not have the recorded receipt digest")
        if intent is not None:
            bound = (intent.get("acceptance") or {}).get("verification") or {}
            check("protected_receipt", row,
                  artifact.get("digest") == effect_verification.artifact_digest(intent["unified_diff"])
                  and row["receipt"].get("canonical_intent_digest") == intent["canonical_intent_digest"]
                  and row["receipt"].get("release_digest") == intent.get("release_digest")
                  and all(bound.get(name) == row[name] for name in ("evidence_digest", "entry_digest", "receipt")),
                  "does not verify the artifact, intent and Release it is bound to")
        if entry is not None:
            check("protected_receipt", row, entry["digest"] == row["evidence_digest"]
                  and evidence_entry_digest(entry) == row["entry_digest"], "differs from its run evidence")
    for row in by_type["evidence"]:
        before = chain.get((row["run_id"], row["chain_seq"] - 1))
        if before is not None:
            check("evidence", row, evidence_entry_digest(before) == row["chain_prev_digest"],
                  "does not follow the previous evidence entry")
    for row in by_type["effect_attempt"]:
        check("effect_attempt", row, effect_attempt_pg.digest(
            effect_attempt_pg.AUTHORIZATION_SCHEMA, row["authorization"]
        ) == row["authorization_digest"], "content does not have the recorded authorization digest")
        intent = intents.get(row["authorization"]["intent_id"])
        if intent is not None:
            check("effect_attempt", row, intent["canonical_intent_digest"] == row["authorization"]["canonical_intent_digest"]
                  and intent.get("release_digest") == row["authorization"]["release_digest"],
                  "authorizes a different intent content or Release")
    for row in by_type["attempt_event"]:
        body = {name: value for name, value in row.items() if name != "event_digest"}
        before = events.get((row["attempt_id"], row["event_seq"] - 1))
        attempt = attempts.get(row["attempt_id"])
        check("attempt_event", row,
              effect_attempt_pg.digest(effect_attempt_pg.EVENT_SCHEMA, body) == row["event_digest"]
              and (before is None or before["event_digest"] == row["previous_event_digest"])
              and (attempt is None or attempt["authorization_digest"] == row["authorization_digest"]),
              "does not verify in the attempt event chain")
    return problems


# -- packet ----------------------------------------------------------------------

def create(repo_id: str, rows: Iterable[tuple[str, Mapping[str, Any]]], carried: Mapping[str, str],
           source: Mapping[str, Any], *, effects: Iterable[dict] = (), packaged_at: str | None = None) -> dict:
    """Assemble one packet; refuse credential-shaped content rather than redact it."""
    rows, carried = list(rows), dict(carried)
    for value in effects:
        supplied = read_effect(value, repo_id)
        rows += supplied
        for kind, _ in supplied:
            if carried[kind] == "not-carried":
                carried[kind] = "supplied-only"
    records: dict[str, dict] = {}
    for kind, row in rows:
        if kind == "event" and row["event_type"] == IMPORTED_EVENT_TYPE:
            continue  # history of another store; read it with ``--imported``
        record = _record(kind, row)
        if records.setdefault(record["key"], record) != record:
            raise PacketError(f"{record['key']} was supplied twice with different content")
    ordered = sorted(records.values(), key=lambda record: record["key"])
    item = next(record["content"] for record in ordered if record["type"] == "item")
    body = {
        "schema": SCHEMA, "serializer_version": 1,
        "packaged_at": packaged_at or datetime.now(timezone.utc).isoformat(),
        "subject": {"repo_id": repo_id, "item_id": item["id"], "aggregate_uuid": item["aggregate_uuid"]},
        "source": {**source, "carried": carried, "records_sha256": _digest([row["content_sha256"] for row in ordered])},
        "records": ordered, **_derive(ordered, carried), "limitations": list(LIMITATIONS),
    }
    packet = {**body, "packet_sha256": _digest(body)}
    validate(packet)
    return decode(canonical(packet))


def validate(packet: Any) -> None:
    """Refuse a value that is not a well-formed packet; content is judged by inspect."""
    from .contracts import reject_credential_shaped_values

    _fields(packet, {"schema", "serializer_version", "packaged_at", "subject", "source", "records", "links",
                     "coverage", "closure", "limitations", "packet_sha256"})
    if packet["schema"] != SCHEMA or type(packet["serializer_version"]) is not int or packet["serializer_version"] != 1:
        raise PacketError("unsupported packet version")
    if packet["limitations"] != LIMITATIONS:
        raise PacketError("unsupported packet limitations")
    _timestamp(packet["packaged_at"])
    _sha(packet["packet_sha256"])
    _fields(packet["subject"], {"repo_id", "item_id", "aggregate_uuid"})
    _fields(packet["source"], {"kind", "reads", "observed_at", "item_revision", "status_revision", "carried",
                               "records_sha256"})
    _fields(packet["source"]["carried"], set(_TYPES))
    if any(value not in _CARRIED for value in packet["source"]["carried"].values()):
        raise PacketError("unsupported source coverage")
    if not isinstance(packet["records"], list):
        raise PacketError("packet records must be an array")
    keys = set()
    for record in packet["records"]:
        _fields(record, {"key", "type", "role", "evidence_class", "content", "content_sha256"})
        if not isinstance(record["type"], str) or record["type"] not in _TYPES or not isinstance(record["content"], dict):
            raise PacketError("unsupported packet record")
        role, evidence_class, fields = _TYPES[record["type"]]
        try:
            key = _key(record["type"], record["content"])
        except (KeyError, TypeError) as exc:
            raise PacketError("packet record has no identity") from exc
        if (record["role"], record["evidence_class"], record["key"]) != (role, evidence_class, key) or key in keys:
            raise PacketError(f"packet record {key} has a wrong or duplicate identity, role or evidence class")
        if not set(record["content"]) <= set(fields.split()):
            raise PacketError(f"packet record {key} has unsupported fields")
        keys.add(key)
    if sum(record["type"] == "item" for record in packet["records"]) != 1:
        raise PacketError("a packet describes exactly one work item")
    try:
        reject_credential_shaped_values({r["key"]: r["content"] for r in packet["records"]}, "result packet")
    except ValueError as exc:
        raise PacketError(str(exc)) from exc


def inspect(packet: dict, *, expected_sha256: str | None = None, artifact_sha256: str | None = None) -> dict:
    """Report integrity, joins and coverage; every conclusion is recomputed."""
    packet = decode(canonical(packet))
    validate(packet)
    if expected_sha256 is not None:
        _sha(expected_sha256)
    computed = _digest({key: value for key, value in packet.items() if key != "packet_sha256"})
    records = packet["records"]
    problems = [f"{row['key']}: content does not have the recorded digest"
                for row in records if _digest(row["content"]) != row["content_sha256"]]
    item = next(row["content"] for row in records if row["type"] == "item")
    try:
        if packet["source"]["records_sha256"] != _digest([row["content_sha256"] for row in records]):
            problems.append("the record set does not have the recorded digest")
        if (packet["subject"]["item_id"], packet["subject"]["aggregate_uuid"]) != (item["id"], item["aggregate_uuid"]):
            problems.append("the packet subject is not its work item")
        derived = _derive(records, packet["source"]["carried"])
        problems += [f"recorded {name} differ from the records" for name in derived if packet[name] != derived[name]]
        problems += _owner_digest_problems(records)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise PacketError("a packet record is incomplete or malformed") from exc
    accepts = [row for row in records if row["type"] == "decision" and row["content"]["kind"] == "accept"]
    release = next((row["content"] for row in reversed(records) if accepts and row["type"] == "release"
                    and row["content"]["release_digest"] == accepts[-1]["content"].get("release_digest")), None)
    described = hashlib.sha256((item.get("description") or "").encode()).hexdigest()
    report = {
        "schema": "sprintctl-accepted-result-inspection/v1", "subject": packet["subject"],
        "integrity": {"self_consistent": computed == packet["packet_sha256"] and not problems,
                      "computed_sha256": computed, "recorded_sha256": packet["packet_sha256"],
                      "expected_sha256": expected_sha256,
                      "external_expectation": "unavailable" if expected_sha256 is None
                      else "matches" if computed == expected_sha256 else "mismatch",
                      "problems": problems},
        "source_authenticity": "unverified", "authorizes_action": False,
        "accepted_request": "unknown" if release is None else
        "unchanged" if f"@sha256:{described}@" in release["item_revision"] else "changed-since-acceptance",
        **derived, "packet": packet,
    }
    if artifact_sha256 is not None:
        named_by = [row["key"] for row in accepts
                    if artifact_sha256.removeprefix("sha256:") in row["content"]["evidence_digests"]]
        report["artifact"] = {"sha256": artifact_sha256, "named_by_accept_decisions": named_by}
    return report


def failed(report: Mapping[str, Any]) -> bool:
    return (not report["integrity"]["self_consistent"] or report["integrity"]["external_expectation"] == "mismatch"
            or not report.get("artifact", {}).get("named_by_accept_decisions", True))


def render(report: dict) -> str:
    """Text for one reader: integrity first, then what is absent, then the records."""
    def quoted(value, limit=200):
        text = json.dumps(value, ensure_ascii=True)
        return text if len(text) <= limit else text[:limit] + "... [excerpt; complete value in JSON]"

    integrity, packet = report["integrity"], report["packet"]
    source = packet["source"]
    lines = [f"RESULT PACKET: {report['subject']['repo_id']}#{report['subject']['item_id']}",
             f"Self-consistent: {integrity['self_consistent']}",
             f"Expected digest (caller-supplied): {integrity['external_expectation']}",
             f"Computed packet digest: {integrity['computed_sha256']}"]
    lines += [f"  PROBLEM {quoted(problem, 400)}" for problem in integrity["problems"]]
    lines += [f"Source: {source['kind']}, {source['reads']}; authenticity unverified",
              f"Record set: {source['records_sha256']}",
              f"Accepted request text: {report['accepted_request']}"]
    if "artifact" in report:
        named_by = report["artifact"]["named_by_accept_decisions"]
        lines.append(f"Supplied artifact {report['artifact']['sha256']}: "
                     + (f"named by {', '.join(named_by)}" if named_by
                        else "NOT named by any accept Decision here; it inherits no acceptance"))
    closure = report["closure"]
    lines.append(f"Joins: {closure['state']} ({closure['present']} present, {closure['missing']} missing, "
                 f"{closure['unknown']} unknown)")
    lines += [f"  {row['state'].upper()} {row['type']}: {row['from']} -> {row['to'] or 'nothing declared'} ({row['reason']})"
              for row in report["links"] if row["state"] != "present"]
    waiting = [row["content"] for row in packet["records"] if row["type"] == "dependency"]
    lines.append("Declared blockers: " + (", ".join(
        f"#{row['item_id']} {row['blocker_status']}" + (f"/{row['blocker_resolution']}" if row.get("blocker_resolution") else "")
        for row in waiting) or ("none recorded" if source["carried"]["dependency"] == "complete" else "not carried by this source")))
    lines.append("Coverage:")
    for role, row in report["coverage"].items():
        absent = f"; not carried by this source: {', '.join(row['classes_not_carried'])}" if row["classes_not_carried"] else ""
        lines.append(f"  {role}: {row['state']}, {row['records']} record(s){absent}")
    lines.append("Records:")
    for row in packet["records"]:
        lines.append(f"  {row['key']} [{row['evidence_class']}] {quoted(row['content'], 600)}")
    return "\n".join([*lines, *packet["limitations"], "authorizes_action: false"])
