"""One work item's result as a portable packet of owner records and their joins.

The packet is built from existing owner reads, a customer work archive, or both
plus supplied effect reads. It carries the records, every join the records
themselves declare, and what is absent. A join is never inferred: a record that
names nothing stays unjoined, and a join whose target is not held is reported
as ``missing`` (the source was read and does not have it) or ``unknown`` (the
source does not carry that class). Nothing here grants authority.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import re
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
    "Session, replay key, correlation, claim token, host name, worktree, instance and process id fields are not held; "
    "a record lists the ones taken out under `removed`. Fields are known by name: a foreign field under another name, "
    "or free text, can still hold such a value.",
    "Application by a target is only what an attempt or intent record reports; it is not observed here.",
]

# type -> (role, evidence class, projected fields).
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
_EFFECT_TYPES = ("effect_attempt", "effect_intent", "protected_receipt", "evidence", "attempt_event")
# Records whose bytes an owner digest or a Release covers: private content there
# cannot be removed without breaking that digest, so it refuses the packet.
_DIGESTED = ("item", "release", "report", "review_receipt", *_EFFECT_TYPES)
_PRIVATE = {"idempotency_key", "correlation_ref", "correlation_id", "instance_id", "hostname", "worktree",
            "worktree_host", "git_worktree", "pid", "claim_token"}
REMOVED = "[session handle removed]"
ROLES = ("request", "attempt", "artifact", "receipt", "observation", "decision", "reference")
_STORE_CARRIED = {
    **{kind: "complete" for kind in ("item", "release", "reservation", "release_commit", "event", "decision", "dependency",
                                      "reference")},
    **{kind: "not-carried" for kind in ("effect_attempt", "report", "effect_intent", "review_receipt",
                                        "protected_receipt", "evidence", "attempt_event")},
}
_ARCHIVE = {"items": "item", "releases": "release", "release_commits": "release_commit", "decisions": "decision",
            "reports": "report", "acceptance_receipts": "review_receipt", "references": "reference", "dependencies": "dependency"}


# What each kind of source holds. A packet cannot claim less, so a lost class
# never reads as one the source does not carry.
SOURCES = {
    "store": _STORE_CARRIED,
    # The owner has no per-item release listing: only releases another record names are read.
    "served-reads": {**_STORE_CARRIED, "release": "referenced-only", "release_commit": "referenced-only"},
    "work-archive": {kind: "complete" if kind in _ARCHIVE.values() else "not-carried" for kind in _TYPES},
}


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


def _plain(name: str) -> str:
    """One spelling per field name: ``hostName``, ``HOST-NAME`` and ``host_name`` are ``hostname``."""
    return re.sub(r"[\W_]", "", name).lower()


_KNOWN = {_plain(name): name for name in _PRIVATE}


def _session_field(name: str) -> bool:
    # "session" is a whole word where the name has words: a possession or supersession is not one.
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()
    if re.search(r"(^|[\W_])session([\W_]*ids?)?[\W_]*$", words):
        return True
    return re.search(r"(?<!pos)(?<!super)(?<!ob)sessionids?$", _plain(name)) is not None


def _private_field(name: str) -> bool:
    return _session_field(name) or _plain(name) in _KNOWN


def _session_values(value: Any) -> Iterable[Any]:
    """Every value held by a session field, at any depth."""
    if isinstance(value, dict):
        for name, child in value.items():
            if _session_field(name):
                yield child
            else:
                yield from _session_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from _session_values(child)


def _handles(values: Iterable[Any]) -> list[str]:
    """The values specific enough to look for in free text; ``main`` or ``agent-1`` is not."""
    found = {value for value in values
             if isinstance(value, str) and len(value) >= 16 and any(letter.isdigit() for letter in value)}
    return sorted(found, key=len, reverse=True)


def _scrub(value: Any, handles: list[str], path: str, removed: set[str], *, fields: bool) -> Any:
    """Copy ``value`` without private fields or known handles, naming each place in ``removed``.

    ``fields`` also drops the private fields that hold null.
    """
    if isinstance(value, str):
        for handle in handles:
            if handle in value:
                value = value.replace(handle, REMOVED)
                removed.add(path)
        return value
    if isinstance(value, list):
        return [_scrub(child, handles, f"{path}[{index}]", removed, fields=fields) for index, child in enumerate(value)]
    if not isinstance(value, dict):
        return value
    kept = {}
    for name, child in value.items():
        name = _scrub(name, handles, path, removed, fields=fields)
        here = f"{path}.{name}" if path else name
        if _private_field(name) and (fields or child is not None):
            removed.add(here)
        else:
            kept[name] = _scrub(child, handles, here, removed, fields=fields)
    return kept


def _places(paths: Iterable[str]) -> str:
    """Known field names only: the names between them come from the content."""
    places = set()
    for path in paths:
        field, name = re.split(r"[.\[]", path)[0], path.rpartition(".")[2]
        places.add(f"{field} ({_KNOWN.get(_plain(name), 'session_id')})" if _private_field(name) else field)
    return ", ".join(sorted(places))


def _record(kind: str, row: Mapping[str, Any], handles: list[str], position: int) -> dict:
    role, evidence_class, fields = _TYPES[kind]
    # An attempt event's own digest covers its exact timestamp spelling.
    content = {
        name: _instant(row[name]) if name.endswith("_at") and kind != "attempt_event" else row[name]
        for name in fields.split() if name in row
    }
    if kind == "event":
        payload = content.get("payload")
        content["payload"] = json.loads(payload) if isinstance(payload, str) else dict(payload or {})
    removed: set[str] = set()
    if kind == "event" and content["event_type"] == IMPORTED_EVENT_TYPE and "packet" in content["payload"]:
        del content["payload"]["packet"]  # the packet of another store is read with ``--imported``, not nested here
        removed.add("payload.packet")
    content = decode(canonical(content))
    scrubbed = _scrub(content, handles, "", removed, fields=kind == "event")
    if kind in _DIGESTED:
        if removed:
            raise PacketError(f"{kind} record {position} holds a session handle or another private field that cannot be "
                              f"removed, because a digest covers it: {_places(removed)}")
    else:
        content = scrubbed
    taken_over = re.fullmatch(r"(interrupted by .*?) \(.*\)", content.get("interruption_reason") or "", re.DOTALL)
    if taken_over:  # the takeover writes "interrupted by ACTOR (SESSION)", however short the session name
        content["interruption_reason"] = f"{taken_over[1]} {REMOVED}"
        removed.add("interruption_reason")
    removed |= {name for name, value in row.items()
                if value is not None and _private_field(name)}
    return {"key": _key(kind, content), "type": kind, "role": role, "evidence_class": evidence_class,
            "removed": sorted(removed), "content": content, "content_sha256": _digest(content)}


def record_set_digest(records: Iterable[Mapping[str, Any]]) -> str:
    return _digest([[row["content_sha256"], row["removed"]] for row in records])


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
        "blockers_elsewhere": len(getattr(backend, "remote_deps", lambda *_: {})(store, item_id).get("remote_blocked_by", [])),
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
    return rows, dict(SOURCES["served-reads"]), {
        "kind": "served-reads", "reads": "separate-calls", "observed_at": None,
        # A server from before cross-repository dependencies does not say.
        "blockers_elsewhere": len(shown["deps"]["remote_blocked_by"]) if "remote_blocked_by" in shown["deps"] else None,
        "item_revision": item.get("edit_revision"), "status_revision": item.get("status_revision")}


def read_archive(value: dict, item_id: int) -> tuple[str, list[tuple[str, dict]], dict, dict]:
    """Select one item from a customer work archive or a restored source read."""
    from .work_archive import OMITTED
    from .work_archive_validation import validate_archive

    if isinstance(value, dict) and set(value) == {"history"}:
        value = value["history"].get("source_archive") if isinstance(value["history"], dict) else None
    if not isinstance(value, dict) or not isinstance(value.get("repo_id"), str):
        raise PacketError("a work archive or a restored-source response is required")
    try:
        validate_archive(value, expected_repo_id=value["repo_id"])
        digests = {row["release_digest"] for row in value["releases"] if row["work_item_id"] == item_id}
        items = {row["id"]: row for row in value["items"]}
        rows = []
        for section, kind in _ARCHIVE.items():
            for row in value[section]:
                owner = {"item": "id", "review_receipt": "item_id", "dependency": "blocked_item_id"}.get(kind, "work_item_id")
                if row["release_digest"] in digests if kind == "release_commit" else row[owner] == item_id:
                    if kind == "dependency":
                        blocker = items[row["item_id"]]
                        row = {**row, "blocker_title": blocker["title"], "blocker_status": blocker["status"],
                               "blocker_resolution": blocker["resolution"]}
                    rows.append((kind, row))
    except ValueError as exc:
        raise PacketError(str(exc)) from exc
    except (AttributeError, KeyError, TypeError) as exc:
        raise PacketError("the work archive is incomplete or malformed") from exc
    if not any(kind == "item" for kind, _ in rows):
        raise PacketError(f"item #{item_id} is not in the archive")
    return value["repo_id"], rows, dict(SOURCES["work-archive"]), {
        "kind": "work-archive", "reads": "one-snapshot", "observed_at": _instant(value["observed_at"]),
        # The archive only counts these for the whole repository.
        "blockers_elsewhere": None if OMITTED in value else 0,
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
        if target in held:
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

    links.sort(key=lambda row: (row["type"], row["from"], str(row["to"])))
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


def _owner_digest_problems(records: list[dict]) -> list[tuple[str, str]]:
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
            problems.append((_key(kind, content), message))

    item = by_type["item"][0]
    terminal = decisions.get(item.get("terminal_decision_id"))
    check("item", item, item.get("terminal_decision_id") is None or item["status"] == "done",
          "names a terminal Decision but is not done")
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
        carried.update((kind, "supplied-only") for kind, _ in supplied)
    sessions = []
    for kind, row in rows:
        payload = row.get("payload")
        sessions += _session_values({**row, "payload": json.loads(payload) if isinstance(payload, str) else payload})
    handles = _handles(sessions)
    records: dict[str, dict] = {}
    seen: Counter[str] = Counter()
    for kind, row in rows:
        seen[kind] += 1
        record = _record(kind, row, handles, seen[kind])
        if records.setdefault(record["key"], record) != record:
            raise PacketError(f"{kind} record {seen[kind]} was supplied before with different content")
    ordered = sorted(records.values(), key=lambda record: record["key"])
    item = next(record["content"] for record in ordered if record["type"] == "item")
    body = {
        "schema": SCHEMA, "serializer_version": 1,
        "packaged_at": packaged_at or datetime.now(timezone.utc).isoformat(),
        "subject": {"repo_id": repo_id, "item_id": item["id"], "aggregate_uuid": item["aggregate_uuid"]},
        "source": {**source, "carried": carried, "records_sha256": record_set_digest(ordered)},
        "records": ordered, **_derive(ordered, carried), "limitations": list(LIMITATIONS),
    }
    packet = {**body, "packet_sha256": _digest(body)}
    validate(packet)
    return decode(canonical(packet))


def validate(packet: Any) -> None:
    """Refuse a value that is not a well-formed packet; content is judged by inspect."""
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
                               "blockers_elsewhere", "records_sha256"})
    _fields(packet["source"]["carried"], set(_TYPES))
    source, carried = packet["source"], packet["source"]["carried"]
    if not isinstance(source["kind"], str) or source["kind"] not in SOURCES or source["reads"] != (
            "separate-calls" if source["kind"] == "served-reads" else "one-snapshot"):
        raise PacketError("unsupported packet source")
    if source["blockers_elsewhere"] is not None and (
            type(source["blockers_elsewhere"]) is not int or source["blockers_elsewhere"] < 0):
        raise PacketError("unsupported count of blockers in other repositories")
    for kind, usual in SOURCES[source["kind"]].items():
        if carried[kind] != usual and not (kind in _EFFECT_TYPES and carried[kind] == "supplied-only"):
            raise PacketError(f"{kind} records are {usual} in a {source['kind']} source, and the packet says otherwise")
    if not isinstance(packet["records"], list):
        raise PacketError("packet records must be an array")
    keys = []
    for position, record in enumerate(packet["records"], 1):
        _fields(record, {"key", "type", "role", "evidence_class", "removed", "content", "content_sha256"})
        if not isinstance(record["type"], str) or record["type"] not in _TYPES or not isinstance(record["content"], dict):
            raise PacketError("unsupported packet record")
        role, evidence_class, fields = _TYPES[record["type"]]
        try:
            key = _key(record["type"], record["content"])
        except (KeyError, TypeError) as exc:
            raise PacketError("packet record has no identity") from exc
        # A refusal names the record by position: its key and field names come from the packet.
        named = f"packet record {position} ({record['type']})"
        if (record["role"], record["evidence_class"], record["key"]) != (role, evidence_class, key) or key in keys:
            raise PacketError(f"{named} has a wrong or duplicate identity, role or evidence class")
        if not set(record["content"]) <= set(fields.split()):
            raise PacketError(f"{named} has unsupported fields")
        if record["type"] == "dependency" and set(record["content"]) != set(fields.split()):
            raise PacketError(f"{named} is incomplete")
        removed = record["removed"]
        if not isinstance(removed, list) or any(not isinstance(name, str) for name in removed) \
                or removed != sorted(set(removed)):
            raise PacketError(f"{named} has a malformed list of removed content")
        held: set[str] = set()
        _scrub(record["content"], [], "", held, fields=record["type"] == "event")
        if held:
            raise PacketError(f"{named} holds a session handle or another private field: {_places(held)}")
        _no_credentials(record, named)
        keys.append(key)
    if keys != sorted(keys):
        raise PacketError("packet records are not in canonical order")
    for kind, claim in carried.items():
        if any(record["type"] == kind for record in packet["records"]) == (claim == "not-carried") and claim in (
                "not-carried", "supplied-only"):
            raise PacketError(f"the packet's {kind} records do not match its claim that they are {claim}")
    if sum(record["type"] == "item" for record in packet["records"]) != 1:
        raise PacketError("a packet describes exactly one work item")
    for name in ("subject", "source", "links", "coverage", "closure"):
        _no_credentials(packet[name], f"packet {name}")


def _no_credentials(value: Any, named: str) -> None:
    from .contracts import reject_credential_shaped_values

    try:
        reject_credential_shaped_values(value, named)
    except ValueError as exc:
        raise PacketError(f"{named} contains a credential-shaped value") from exc


def inspect(packet: dict, *, expected_sha256: str | None = None, artifact_sha256: str | None = None,
            by_position: bool = False) -> dict:
    """Report integrity, joins and coverage; every conclusion is recomputed.

    ``by_position`` names a record in a problem by its place, for a refusal that may not repeat its key.
    """
    packet = decode(canonical(packet))
    validate(packet)
    if expected_sha256 is not None:
        _sha(expected_sha256)
    computed = _digest({key: value for key, value in packet.items() if key != "packet_sha256"})
    records = packet["records"]
    names = {row["key"]: f"record {position} ({row['type']})" if by_position else row["key"]
             for position, row in enumerate(records, 1)}
    problems = [f"{names[row['key']]}: content does not have the recorded digest"
                for row in records if _digest(row["content"]) != row["content_sha256"]]
    item = next(row["content"] for row in records if row["type"] == "item")
    try:
        if packet["source"]["records_sha256"] != record_set_digest(records):
            problems.append("the record set does not have the recorded digest")
        if (packet["subject"]["item_id"], packet["subject"]["aggregate_uuid"]) != (item["id"], item["aggregate_uuid"]):
            problems.append("the packet subject is not its work item")
        derived = _derive(records, packet["source"]["carried"])
        problems += [f"recorded {name} differ from the records" for name in derived if packet[name] != derived[name]]
        problems += [f"{names[key]}: {message}" for key, message in _owner_digest_problems(records)]
        # Only the Decision that closed the item accepts anything; an accept beside it does not.
        accept = next((row for row in records if row["type"] == "decision" and row["content"]["kind"] == "accept"
                       and row["content"]["id"] == item["terminal_decision_id"]), None)
        release = next((row["content"] for row in records if accept and row["type"] == "release"
                        and row["content"]["release_digest"] == accept["content"].get("release_digest")), None)
        described = hashlib.sha256((item.get("description") or "").encode()).hexdigest()
        unchanged = release is not None and f"@sha256:{described}@" in release["item_revision"]
        named_by = [accept["key"]] if accept and artifact_sha256 is not None and artifact_sha256.removeprefix(
            "sha256:") in accept["content"]["evidence_digests"] else []
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise PacketError("a packet record is incomplete or malformed") from exc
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
        "unchanged" if unchanged else "changed-since-acceptance",
        **derived, "packet": packet,
    }
    if artifact_sha256 is not None:
        report["artifact"] = {"sha256": artifact_sha256, "named_by_accept_decisions": named_by}
    return report


def retained(payload: Any) -> dict:
    """The packet an import kept in an event payload, or PacketError when it does not verify."""
    if isinstance(payload, str):
        payload = decode(payload.encode())
    if not isinstance(payload, dict) or set(payload) != {"packet_sha256", "packet"}:
        raise PacketError("a retained result packet needs exactly packet_sha256 and packet")
    report = inspect(payload["packet"], by_position=True)
    problems = report["integrity"]["problems"]
    if payload["packet_sha256"] != report["integrity"]["computed_sha256"]:
        problems = [*problems, "the recorded packet digest does not match"]
    if problems or not report["integrity"]["self_consistent"]:
        raise PacketError("the result packet does not verify: "
                          + "; ".join(problems or ["the packet digest does not match"]))
    return report["packet"]


def failed(report: Mapping[str, Any]) -> bool:
    return (not report["integrity"]["self_consistent"] or report["integrity"]["external_expectation"] == "mismatch"
            or not report.get("artifact", {}).get("named_by_accept_decisions", True))


def render(report: dict) -> str:
    """Text for one reader: integrity first, then what is absent, then the records."""
    def quoted(value, limit=200):
        text = json.dumps(value)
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
                        else "NOT named by the accept Decision that closed this item, if any; it inherits no acceptance"))
    closure = report["closure"]
    lines.append(f"Joins: {closure['state']} ({closure['present']} present, {closure['missing']} missing, "
                 f"{closure['unknown']} unknown)")
    lines += [f"  {row['state'].upper()} {row['type']}: {row['from']} -> {row['to'] or 'nothing declared'} ({row['reason']})"
              for row in report["links"] if row["state"] != "present"]
    waiting = [row["content"] for row in packet["records"] if row["type"] == "dependency"]
    lines.append("Declared blockers: " + (", ".join(
        f"#{row['item_id']} {row['blocker_status']}" + (f"/{row['blocker_resolution']}" if row.get("blocker_resolution") else "")
        for row in waiting) or "none recorded"))
    elsewhere = source["blockers_elsewhere"]
    if elsewhere != 0:
        lines.append(f"Blockers in other repositories: {'unknown' if elsewhere is None else elsewhere}, not listed here")
    lines.append("Coverage:")
    for role, row in report["coverage"].items():
        absent = f"; not carried by this source: {', '.join(row['classes_not_carried'])}" if row["classes_not_carried"] else ""
        lines.append(f"  {role}: {row['state']}, {row['records']} record(s){absent}")
    lost = [f"  {row['key']}: {quoted(', '.join(row['removed']), 400)[1:-1]}" for row in packet["records"] if row["removed"]]
    lines += ["Removed from the source records:", *lost] if lost else []
    lines.append("Records:")
    for row in packet["records"]:
        lines.append(f"  {row['key']} [{row['evidence_class']}] {quoted(row['content'], 600)}")
    lines += [*packet["limitations"], "authorizes_action: false"]
    # A foreign packet chooses its own names, so no line may carry a control character.
    return "\n".join(re.sub(r"[^ -~]", lambda match: json.dumps(match[0])[1:-1], line) for line in lines)
