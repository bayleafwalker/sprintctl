"""Releases: what an execution reservation froze.

S3 PR2.  A Release is an append-only record of the work item an execution
reservation picked up: the item's revision, its acceptance contract and its
context refs, identified by a content digest.  Both backends store it in
``work_release`` (PostgreSQL schema 15, SQLite schema 24) and never change a
row once written.

The item revision frozen by a release is the item's description edit revision
plus the number of ``revise`` decisions recorded on the item::

    item:<aggregate_uuid>@description:v<N>@sha256:<hex>@revise:<count>

so a ``revise`` decision changes the revision even when nothing else did.
"Current release" is derived, never stored: the release frozen most recently
at the item's current revise count.  A ``revise`` decision therefore makes the
item's current release no longer current, and the next execution reservation
freezes a new one.

TS-11: ``review_required`` is the acceptance-contract default.

This module is SQL-free so both backends share one digest and one rule.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable, Mapping

from . import write_scope as _write_scope

DEFAULT_ACCEPTANCE_CONTRACT: dict[str, Any] = {"review_required": True}
#: The verification profiles the owner knows by name (agentops#2520;
#: vuoro-cloud 19-PRODUCT-POSITIONING-AND-PROOF.md).  An acceptance contract
#: may name one as ``verification_profile``; none means ``checked``.
VERIFICATION_PROFILES = (
    "self-reported", "checked", "role-separated", "identity-separated", "human-authorized",
)
#: What each profile requires, as a set of capabilities rather than a rank
#: (agentops#2539; operator decision D2 on agentops#253): profiles combine by
#: the union of their requirements, because a stronger-looking profile need
#: not include a weaker one's (``human-authorized`` says nothing about checks,
#: and ``identity-separated`` nothing about a verifier role).
#:
#: - ``checks``: deterministic checks were reported, all passed;
#: - ``verifier-role``: the checks were evaluated by a principal in a
#:   verifier role;
#: - ``verifier-identity``: the verifier principal is not the worker;
#: - ``human-authorization``: a named human authorized the outcome.
VERIFICATION_REQUIREMENTS: dict[str, frozenset[str]] = {
    "self-reported": frozenset(),
    "checked": frozenset({"checks"}),
    "role-separated": frozenset({"checks", "verifier-role"}),
    "identity-separated": frozenset({"checks", "verifier-identity"}),
    "human-authorized": frozenset({"human-authorization"}),
}
#: What the lease holder's own report can satisfy.
HOLDER_REQUIREMENTS = frozenset({"checks"})
#: The requirements the PostgreSQL owner can evaluate.  A profile needing
#: anything else is refused when a contract is written (agentops#2539):
#: accepting the name would promise a bar nothing enforces.  Verifier identity
#: is evaluated by :mod:`sprintctl.independent_checks`.
ENFORCED_REQUIREMENTS = HOLDER_REQUIREMENTS | {"verifier-identity"}
#: Settled only by a verdict from a principal that never held the lease.
INDEPENDENT_PROFILE = "identity-separated"
BROWSER_REVIEW_PROTOCOL = "browser-outcome-v1"
SUPPORTED_VERIFICATION_PROFILES = tuple(
    profile for profile in VERIFICATION_PROFILES
    if VERIFICATION_REQUIREMENTS[profile] <= ENFORCED_REQUIREMENTS
)

_EDIT_REVISION = r"item:[0-9a-fA-F-]{36}@description:v[0-9]+@sha256:[0-9a-f]{64}"
_EDIT_REVISION_RE = re.compile(rf"^{_EDIT_REVISION}$")
_RELEASE_REVISION_RE = re.compile(rf"^{_EDIT_REVISION}@revise:[0-9]+$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class StaleReleaseBasis(ValueError):
    """A reservation request was made against an item revision that moved on.

    Freezing the current revision instead would release something other than
    what the requester saw, so the request is rejected (``stale-basis``).
    """

    reason_code = "stale-basis"

    def __init__(self, item_id: int, expected: str, current: str) -> None:
        super().__init__(
            f"Item #{item_id} revision changed since the reservation was requested: "
            f"expected {expected}, current {current}"
        )
        self.item_id = item_id
        self.expected = expected
        self.current_revision = current


class ReleaseMismatch(ValueError):
    """A decision named a release digest that is not a release of its item."""


def release_revision(edit_revision: str, revise_count: int) -> str:
    """Return the item revision a release freezes."""
    if not _EDIT_REVISION_RE.fullmatch(edit_revision):
        raise ValueError(f"invalid item edit revision {edit_revision!r}")
    if isinstance(revise_count, bool) or not isinstance(revise_count, int) or revise_count < 0:
        raise ValueError("revise_count must be a non-negative integer")
    return f"{edit_revision}@revise:{revise_count}"


def validate_basis(expected_revision: Any) -> str:
    """Validate a reservation request's item revision basis.

    Either form is accepted: the full release revision, or the plain
    description edit revision that item reads already return.
    """
    if isinstance(expected_revision, str) and (
        _RELEASE_REVISION_RE.fullmatch(expected_revision)
        or _EDIT_REVISION_RE.fullmatch(expected_revision)
    ):
        return expected_revision
    raise ValueError("expected_revision must be a valid item revision")


def basis_matches(expected_revision: str, current_release_revision: str) -> bool:
    """Compare a request basis with the item's current release revision."""
    if _RELEASE_REVISION_RE.fullmatch(expected_revision):
        return expected_revision == current_release_revision
    return expected_revision == current_release_revision.rsplit("@revise:", 1)[0]


def normalize_acceptance_contract(contract: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and canonicalize an acceptance contract.

    ``evidence_obligations`` (TS-12/#2446) is an optional list of non-empty
    strings naming the evidence a Release owes -- free-form labels such as
    ``"test-run"`` or ``"review"``.  Absent or empty means none declared.
    Nothing in the schema requires it; ``unmet_obligations`` below reports
    against it, and no lifecycle transition or validator consults it.

    ``write_scope`` (agentops#2433) is an optional list of path patterns the
    work expects to change, stored in canonical order.  Absent means unknown,
    and nothing enforces it; see :mod:`sprintctl.write_scope`.
    """
    if contract is None:
        return dict(DEFAULT_ACCEPTANCE_CONTRACT)
    if not isinstance(contract, Mapping):
        raise ValueError("acceptance_contract must be an object")
    if "evidence_obligations" in contract:
        obligations = contract["evidence_obligations"]
        if not isinstance(obligations, list) or not all(
            isinstance(label, str) and label.strip() for label in obligations
        ):
            raise ValueError(
                "acceptance_contract.evidence_obligations must be a list of "
                "non-empty strings"
            )
    if "effect_verification_required" in contract and type(contract["effect_verification_required"]) is not bool:
        raise ValueError("acceptance_contract.effect_verification_required must be a boolean")
    if "effect_check_revisions" in contract:
        revisions = contract["effect_check_revisions"]
        if (not isinstance(revisions, Mapping) or not revisions or len(revisions) > 64
                or any(not isinstance(name, str) or not name.strip() or len(name) > 200
                       or not isinstance(revision, str)
                       or re.fullmatch(r"sha256:[0-9a-f]{64}", revision) is None
                       for name, revision in revisions.items())):
            raise ValueError(
                "acceptance_contract.effect_check_revisions must map one to 64 "
                "non-empty check names to exact sha256 revisions"
            )
    browser_review = "review_protocol" in contract
    if browser_review and (
        contract["review_protocol"] != BROWSER_REVIEW_PROTOCOL
        or contract.get("verification_profile") != "human-authorized"
    ):
        raise ValueError("browser review requires the human-authorized verification profile")
    if "verification_profile" in contract:
        profile = contract["verification_profile"]
        if not browser_review and profile not in SUPPORTED_VERIFICATION_PROFILES:
            unenforced = (
                isinstance(profile, str) and profile in VERIFICATION_PROFILES
            )
            raise ValueError(
                "acceptance_contract.verification_profile "
                + (
                    f"{profile!r} is not enforced yet (it needs "
                    + ", ".join(sorted(VERIFICATION_REQUIREMENTS[profile] - ENFORCED_REQUIREMENTS))
                    + "); "
                    if unenforced else ""
                )
                + "must be one of " + ", ".join(SUPPORTED_VERIFICATION_PROFILES)
            )
        if profile == INDEPENDENT_PROFILE:
            # A report and a verdict carry at most 64 checks with names this long.
            names = set(contract.get("evidence_obligations") or [])
            if len(names) > 64 or any(len(name) > 128 for name in names):
                raise ValueError(
                    "independent checks take at most 64 evidence_obligations of at most 128 characters"
                )
        if profile == "self-reported" and contract.get("evidence_obligations"):
            # A holder's word alone cannot discharge an evidence obligation
            # (agentops#2529 n2): name ``checked`` to require the evidence.
            raise ValueError(
                "acceptance_contract.verification_profile 'self-reported' cannot "
                "be combined with evidence_obligations; use 'checked'"
            )
    normalized = json.loads(canonical_json(dict(contract)))
    if not isinstance(normalized, dict):
        raise ValueError("acceptance_contract must be an object")
    if "write_scope" in normalized:
        normalized["write_scope"] = _write_scope.normalize(normalized["write_scope"])
    return normalized


def read_acceptance_contract(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Check a contract that is already stored, returning it as it was stored.

    Like :func:`normalize_acceptance_contract`, but ``write_scope`` passes
    through untouched: older contracts may hold any value there, and a digest
    already covers it.  Read its meaning with ``write_scope.declared``.
    """
    if not isinstance(contract, Mapping) or "write_scope" not in contract:
        return normalize_acceptance_contract(contract)
    rest = {key: value for key, value in contract.items() if key != "write_scope"}
    stored = canonical_json(contract["write_scope"])
    stored.encode("utf-8")
    return {**normalize_acceptance_contract(rest), "write_scope": json.loads(stored)}


def release_warnings(release: Mapping[str, Any]) -> list[str]:
    """What a reader of this stored Release should be told about it."""
    warning = _write_scope.declared(release["acceptance_contract"])[1]
    return [] if warning is None else [warning]


def annotate_reservations(rows: list[dict[str, Any]], get_release: Any) -> list[dict[str, Any]]:
    """Add ``warnings`` to the reservations whose Release has any."""
    found: dict[str, list[str]] = {}
    result = []
    for row in rows:
        digest = row.get("release_digest")
        if digest and digest not in found:
            release = get_release(digest)
            found[digest] = release_warnings(release) if release else []
        result.append({**row, "warnings": found[digest]} if digest and found[digest] else row)
    return result


def canonical_context_refs(refs: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Return an item's refs in the backend-independent form a release stores.

    Local row ids and timestamps differ between backends and across imports,
    so only the ref's content is frozen, in a stable order.
    """
    canonical = [
        {
            "ref_type": str(ref["ref_type"]),
            "url": str(ref["url"]),
            "label": str(ref.get("label") or ""),
        }
        for ref in refs
    ]
    canonical.sort(key=lambda ref: (ref["ref_type"], ref["url"], ref["label"]))
    return canonical


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def release_digest(
    aggregate_uuid: str,
    item_revision: str,
    acceptance_contract: Mapping[str, Any],
    context_refs: list[Mapping[str, Any]],
) -> str:
    """Return the sha256 hex digest of a release's canonical JSON."""
    document = {
        "aggregate_uuid": str(aggregate_uuid).lower(),
        "item_revision": item_revision,
        "acceptance_contract": dict(acceptance_contract),
        "context_refs": [dict(ref) for ref in context_refs],
    }
    return hashlib.sha256(canonical_json(document).encode("utf-8")).hexdigest()


def validate_digest(digest: Any) -> str:
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise ValueError("release_digest must be 64 lowercase hexadecimal characters")
    return digest


def validate_commit_sha(commit_sha: Any) -> str:
    if not isinstance(commit_sha, str) or not _COMMIT_SHA_RE.fullmatch(commit_sha):
        raise ValueError("commit_sha must be 40 lowercase hexadecimal characters")
    return commit_sha


def release_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Decode a stored release's JSON columns into Python values."""
    release = dict(row)
    for column in ("acceptance_contract", "context_refs"):
        value = release.get(column)
        if isinstance(value, str):
            release[column] = json.loads(value)
    return release
