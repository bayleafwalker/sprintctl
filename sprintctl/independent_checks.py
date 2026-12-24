"""Settlement by checks that someone other than the worker reported (PostgreSQL).

A contract with ``verification_profile: identity-separated`` is not settled by
its lease holder's report.  That report waits, and another authenticated
principal gives a verdict on exactly that report.  Every function runs in the
caller's transaction and never commits.

This proves that two principals agreed and that the second recorded evidence
for each check.  It cannot tell two principals of one person apart, and it does
not read what the evidence refers to.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping

from . import blockers as _blockers
from . import decisions as _decisions
from . import releases as _releases

OPERATION = "work.outcome.verify-v1"
AUTHORITY = "work.outcome.verify"
EVENT = "lease.outcome-verified"
_REQUIREMENTS = {"checks", "verifier-identity"}


def subject(principal_id: str) -> str:
    """Issuer and subject: a later sign-in of one principal changes only its epoch."""
    return principal_id.rsplit(":", 1)[0]


def required(cur: Any, repo_id: str, item_id: int) -> bool:
    """Whether any release of the item, at any revision, asked for independent checks.

    Unlike the rest of the bar this survives a ``revise`` decision: the worker
    could otherwise record one and freeze an ordinary contract.
    """
    cur.execute(
        "SELECT 1 FROM work_release WHERE repo_id=%s AND work_item_id=%s "
        "AND acceptance_contract->>'verification_profile'=%s LIMIT 1",
        (repo_id, item_id, _releases.INDEPENDENT_PROFILE),
    )
    return cur.fetchone() is not None


def carry(cur: Any, store: Any, source_id: int, copy_id: int, *, actor: str) -> None:
    """Give an item's copy the requirement, with the checks it asks for now."""
    from . import pg

    if not required(cur, store.repo_id, source_id):
        return
    freeze(cur, store.repo_id, copy_id, pg.verification_config(cur, store, source_id)["required_checks"],
           actor=actor)


def freeze(cur: Any, repo_id: str, item_id: int, checks: Iterable[str], *, actor: str) -> None:
    from . import pg

    contract: dict[str, Any] = {"verification_profile": _releases.INDEPENDENT_PROFILE}
    if checks := sorted(checks):
        contract["evidence_obligations"] = checks
    item, revision, revise_count = pg._release_basis_locked(cur, repo_id, item_id)
    pg._freeze_release_locked(
        cur, repo_id, item, revision, revise_count, actor=actor, acceptance_contract=contract,
    )


def _workers(cur: Any, repo_id: str, item_id: int) -> set[str]:
    """Everyone who ever held a lease on the item, or on one carried over into it."""
    cur.execute(
        "WITH RECURSIVE origin(id) AS (SELECT %s::bigint UNION "
        "SELECT d.work_item_id FROM work_decision d JOIN origin o ON d.superseded_by_item_id=o.id "
        "WHERE d.repo_id=%s AND d.kind='supersede') "
        "SELECT DISTINCT l.principal_id FROM work_lease l JOIN origin o ON l.work_item_id=o.id "
        "WHERE l.repo_id=%s",
        (item_id, repo_id, repo_id),
    )
    return {subject(row["principal_id"]) for row in cur.fetchall()}


def _claims(row: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    claims = row["claims"]
    return [claim for claim in claims if isinstance(claim, Mapping)] if isinstance(claims, list) else []


def denied(cur: Any, repo_id: str, run_id: str, since: Any, names: Iterable[str]) -> list[str]:
    """The named checks whose latest recorded result in the run is a failure.

    A claim's ``subject`` names the check.  ``confirms: false`` and an
    ``effect_failed`` claim are failures, ``confirms: true`` clears an earlier
    one, and anything else says nothing about the check.
    """
    names = set(names)
    failing: dict[str, bool] = {}
    cur.execute(
        "SELECT claims FROM evidence_item WHERE repo_id=%s AND run_id=%s AND created_at>=%s "
        "ORDER BY chain_seq",
        (repo_id, run_id, since),
    )
    for row in cur.fetchall():
        for claim in _claims(row):
            name = claim.get("subject")
            if not isinstance(name, str) or name not in names:
                continue
            if claim.get("confirms") is False or claim.get("claim_type") == "effect_failed":
                failing[name] = True
            elif claim.get("confirms") is True:
                failing[name] = False
    return sorted(name for name, failed in failing.items() if failed)


def contradiction(names: list[str]) -> tuple[str, str]:
    return (
        "evidence-contradicts-report",
        f"recorded evidence says these checks failed: {names}; record their new result first",
    )


def _in_force(validity: Any, now: datetime) -> bool:
    if not isinstance(validity, Mapping):
        return False
    try:
        start = datetime.fromisoformat(str(validity["valid_from"]).replace("Z", "+00:00"))
        end = validity.get("valid_until")
        end = None if end is None else datetime.fromisoformat(str(end).replace("Z", "+00:00"))
        return start <= now and (end is None or now < end)
    except (KeyError, TypeError, ValueError):
        return False


def _uncited(cur: Any, repo_id: str, run_id: str, report: Mapping[str, Any], checks: list, now: Any) -> list[str]:
    """Checks whose cited evidence does not confirm them for exactly this report."""
    cur.execute(
        "SELECT item_id,claims,validity FROM evidence_item "
        "WHERE repo_id=%s AND run_id=%s AND created_at>=%s AND item_id=ANY(%s)",
        (repo_id, run_id, report["created_at"], [c["evidence_item_id"] for c in checks if "evidence_item_id" in c]),
    )
    held = {row["item_id"]: row for row in cur.fetchall()}

    def confirmed(check: Mapping[str, Any]) -> bool:
        row = held.get(check.get("evidence_item_id"))
        return row is not None and _in_force(row["validity"], now) and any(
            claim.get("subject") == check["name"] and claim.get("confirms") is True
            and isinstance(claim.get("detail"), Mapping)
            and claim["detail"].get("report_id") == report["report_id"]
            for claim in _claims(row)
        )

    return sorted(check["name"] for check in checks if not confirmed(check))


def verify(
    cur: Any, store: Any, *, item_id: int, report_id: str, payload_digest: str, release_digest: str,
    run_id: str, checks: list, rationale: str, principal_id: str, workspace_id: str, actor: str,
) -> dict[str, Any]:
    """Record one verdict.  The caller has shown that ``run_id`` is the verifier's own.

    A refusal raises :class:`sprintctl.pg.LeaseRefused` and changes nothing, so
    the report keeps waiting.  A verdict with a failed check rejects the report
    and frees the work for the next claim.
    """
    from . import pg

    repo_id = store.repo_id
    cur.execute("SELECT * FROM work_item WHERE repo_id=%s AND id=%s FOR UPDATE", (repo_id, item_id))
    item = cur.fetchone()
    cur.execute(
        "SELECT * FROM work_outcome_report WHERE repo_id=%s AND workspace_id=%s AND work_item_id=%s "
        "AND report_id=%s",
        (repo_id, workspace_id, item_id, report_id),
    )
    report = cur.fetchone()
    if item is None or report is None:
        raise pg.LeaseRefused("report-not-found", "No such outcome report in this workspace")
    if subject(principal_id) in _workers(cur, repo_id, item_id) | {subject(report["principal_id"])}:
        raise pg.LeaseRefused(
            "independent-verifier-required",
            "a principal that held a lease on this work cannot verify it",
        )
    cur.execute(
        "SELECT * FROM work_lease WHERE repo_id=%s AND lease_id=%s FOR UPDATE", (repo_id, report["lease_id"]),
    )
    lease = cur.fetchone()
    passed = all(check["status"] == "passed" for check in checks)
    if (
        report["disposition"] != "awaiting-verification" or report["payload_digest"] != payload_digest
        or lease["basis_release_digest"] != release_digest
        # A report whose lease ended can still be turned down, or it would block the work for good.
        or passed and (item["status"] != "active" or lease["state"] != "active")
    ):
        raise pg.LeaseRefused("verification-basis-stale", "the report, its release or its lease has changed")
    config = pg._combined(
        pg._verification(lease["verification_profile"], lease["required_checks"]),
        pg.verification_config(cur, store, item_id),
    )
    if not {"verifier-identity"} <= set(config["requirements"]) <= _REQUIREMENTS:
        raise pg.LeaseRefused(
            "independent-checks-not-required", f"this work is verified as {config['profile']}, not by this operation",
        )
    decision_id = None
    if passed:
        decision_id = _settle(cur, store, item, report, lease, config, checks, run_id, principal_id)
    else:
        _reject(cur, repo_id, report, lease)
    pg._lease_event(store, item, EVENT, actor, {
        "report_id": report_id, "lease_id": lease["lease_id"], "payload_digest": payload_digest,
        "release_digest": release_digest, "verdict": "passed" if passed else "failed", "checks": checks,
        "rationale": rationale, "verifier_principal_id": principal_id, "verifier_run_id": run_id,
        "decision_id": decision_id,
    })
    cur.execute("SELECT * FROM work_outcome_report WHERE repo_id=%s AND report_id=%s", (repo_id, report_id))
    return {
        "repo_id": repo_id, "report": pg._report_row(cur.fetchone()),
        "verdict": "passed" if passed else "failed", "settled": passed,
        "verifier_principal_id": principal_id,
    }


def _settle(
    cur: Any, store: Any, item: Mapping[str, Any], report: Mapping[str, Any], lease: Mapping[str, Any],
    config: Mapping[str, Any], checks: list, run_id: str, principal_id: str,
) -> int:
    from . import pg

    repo_id, item_id = store.repo_id, int(item["id"])
    basis = pg._lease_basis_reason(cur, store, lease, item)
    if basis is not None:
        raise pg.LeaseRefused(*basis)
    unresolved = [row for row in pg.list_blockers(store, item_id) if _blockers.is_unresolved(row)]
    if unresolved:
        raise pg.LeaseRefused(
            "work-blocked",
            f"the work still has unsettled blockers {_blockers.blocker_ids(unresolved, name_visible=True)}"
            f"{_blockers.abandoned_note(unresolved)}",
        )
    names = {check["name"] for check in checks}
    expected = set(config["required_checks"]) | {check["name"] for check in report["checks"]}
    if missing := sorted(expected - names):
        raise pg.LeaseRefused("verification-unsatisfied", f"the verdict does not cover these checks: {missing}")
    now = pg._lease_now(cur)
    if uncited := _uncited(cur, repo_id, run_id, report, checks, now):
        raise pg.LeaseRefused(
            "evidence-missing",
            f"these checks cite no current evidence, recorded after the report in run {run_id}, "
            f"that confirms them for it: {uncited}",
        )
    failing = set(denied(cur, repo_id, report["run_id"], lease["acquired_at"], names))
    failing |= set(denied(cur, repo_id, run_id, report["created_at"], names))
    if failing:
        raise pg.LeaseRefused(*contradiction(sorted(failing)))
    # The owner settles, as for an ordinary report. This is not a human review.
    normalized = _decisions.normalize_decision(
        "accept", actor=pg.SETTLEMENT_ACTOR, evidence_digests=[report["payload_digest"]],
        release_digest=lease["basis_release_digest"],
        rationale=(
            f"accepted under verification profile {config['profile']}: lease {lease['lease_id']} held by "
            f"{report['principal_id']} reported success, and {principal_id} (run {run_id}) verified it; "
            "checks passed: " + ", ".join(sorted(names))
        )[:4000],
    )
    cur.execute("SELECT set_config('sprintctl.lease_basis_checked', 'on', true)")
    decision = pg._decide_locked(cur, repo_id, item, normalized, reviewed_report_id=report["report_id"])
    pg._insert_event(
        store, int(item["sprint_id"]), pg.SETTLEMENT_ACTOR, _decisions.ITEM_DECIDED_EVENT_TYPE,
        work_item_id=item_id, payload=_decisions.decided_event_payload(decision, None),
    )
    return int(decision["id"])


def _reject(cur: Any, repo_id: str, report: Mapping[str, Any], lease: Mapping[str, Any]) -> None:
    cur.execute(
        "UPDATE work_outcome_report SET disposition='rejected', reason_code='verification-failed' "
        "WHERE repo_id=%s AND report_id=%s",
        (repo_id, report["report_id"]),
    )
    # Another report of the same lease may still wait for its own verdict.
    cur.execute(
        "UPDATE work_lease SET state='released', ended_at=clock_timestamp(), end_reason='verification-failed' "
        "WHERE repo_id=%s AND lease_id=%s AND state='active' AND NOT EXISTS (SELECT 1 FROM work_outcome_report "
        "WHERE repo_id=%s AND lease_id=%s AND disposition='awaiting-verification')",
        (repo_id, lease["lease_id"], repo_id, lease["lease_id"]),
    )
