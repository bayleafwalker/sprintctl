# Independent checks

By default a worker settles its own work: the lease holder reports its checks
as passed and the authority accepts the item. The authority stores the report's
`payload` but does not interpret it, so a payload that mentions a failure does
not stop this.

A Release can ask for more. Its work is then accepted only after a principal
other than the worker has checked the exact report.

## Require them

```bash
sprintctl reservation reserve --item-id 7 --expected-revision "$REVISION" \
  --independent-check tests --independent-check workers
```

This freezes a contract that native clients can also send themselves:

```json
{"review_required": true, "verification_profile": "identity-separated", "evidence_obligations": ["tests", "workers"]}
```

Do this before the work starts. If it is added while someone holds a lease,
that lease can no longer settle the work and must be taken again.

The requirement stays for the life of the item. A later contract, a `revise`
decision, a carryover to another sprint or an archive restore on the PostgreSQL
authority does not remove it. `revise` can change which checks are needed. A
contract takes at most 64 checks with names of at most 128 characters.

The default is unchanged (`checked`). Turn this on per item: where every session
signs in as the same principal, nobody could verify, and all work would wait.

## Give a verdict

The worker reports as usual and gets `awaiting-verification`. The verifier then:

1. reads the report, its `payload_digest` and the lease's
   `basis_release_digest` with `work.lease.read-v1`;
2. registers its own run and runs the checks;
3. records evidence for each check with `work.evidence.append-v1`, holding a claim
   `{"claim_type": "observation", "subject": "<check name>", "confirms": true, "detail": {"report_id": "<report id>"}, "grant_id": null, "freshness": null}`;
4. calls `work.outcome.verify-v1` with the report id, both digests, its run, a
   rationale and the checks, each naming its `evidence_item_id`.

If every check is `passed`, the item is accepted. The decision is recorded by
`sprintctl:lease-settlement` and names both principals. If any check is `failed`,
the report becomes `rejected` (`verification-failed`), the lease ends and the
work can be claimed again. Both are recorded as `lease.outcome-verified`.

A refusal changes nothing, and the report keeps waiting:

| Code | HTTP | Meaning |
|---|---|---|
| `authority-required` | 403 | the caller lacks `work.outcome.verify` |
| `independent-verifier-required` | 403 | the caller held a lease on this work |
| `report-not-found`, `run-not-found` | 404 | not in this workspace, or not the caller's run |
| `verification-unsatisfied` | 422 | a required check, or one the worker reported, is not covered |
| `evidence-missing` | 422 | a check cites no valid evidence, recorded after the report in the verifier's run, that confirms it for this report |
| `evidence-contradicts-report` | 409 | recorded evidence says a check failed, see below |
| `verification-basis-stale` | 409 | the report, Release or lease changed, or the report has its verdict |
| `independent-checks-not-required` | 409 | the work is verified another way |
| `work-blocked` | 409 | the item has open blockers |

Lease basis codes (`lease-basis-stale`, `lease-basis-unavailable`) apply as for a
report.

A recorded failure is a claim about the check with `confirms: false`, or one of
type `effect_failed`. Two kinds refuse a passing verdict:

- **From the work:** the latest result of the check in all runs that ever held a
  lease on the item, or on an item carried over into it. A new lease, run or
  carryover does not hide it; a later claim with
  `confirms: true` from any of those runs clears it. The worker's own report is
  refused for this reason too.
- **About this report:** a claim naming the report in `detail.report_id`, from any
  run in the workspace. Only a later claim in the same run clears it. If that run
  cannot or will not clear it, record a `failed` verdict: it needs no evidence, ends
  the lease and frees the work for a new report, which the old claim does not name.

If one run works on several items, name the item in `detail.item_id` (an
integer). Without it, a claim counts for every item the run held a lease on. If
`item_id` is not an integer, a failure still counts and a pass does not.

A plain `accept`, `done` or the matching outbox command is refused for such an
item. `reject`, `withdraw`, `supersede` and `revise` still work and do not accept
the work. `supersede` by hand does free the items that wait for it, and its
successor needs its own requirement; only a carryover copies it. An item that also needs a human browser review cannot be leased,
because no operation satisfies both.

## Effects

Do not combine this with effect proposals yet. The published results of
`work.effect.export-proposal-v2` to `-v4` and `work.effect.basis-v1` and `-v2`
cannot carry this profile, so they refuse such a Release
(`proposal-export-unsupported-contract`, `effect-basis-invalid`), as 0.36.0 did.

## What this proves

The authority takes identities from the authenticated principal, never from an
argument. It compares issuer and subject, so a second session, another client or
a new sign-in of the worker is still the worker. Everyone who ever held a lease on
the item, or on an item carried over into it, counts as a worker. Handing the
lease over or renewing it does not change that. An archive restore does not bring
leases back, so a restored item no longer knows its earlier workers.

It does not prove:

- that two principals belong to different people or are run independently;
- that someone who helped without ever holding a lease is not the verifier;
- that the evidence is true: the authority reads its claims, not what they refer to;
- anything about a failure that nobody recorded. Without a verdict the work is
  simply not accepted.

**Local SQLite** authenticates nobody: an actor name is whatever the caller
typed. It therefore refuses to write this contract, and refuses to accept an
imported item that has it. A local carryover does not copy the requirement, and
anyone who can write the file can change it.

**Older versions.** No migration is needed. Do not run a 0.36.0 or older server on
a database with such items, because it does not enforce the requirement: a plain
`accept` closes them, and after a `revise` a worker can lease and settle them
alone. Settle, withdraw or reject them before you roll back. Older clients refuse the
contract when they read or write it.

Items that still have an `identity-separated` contract from 0.9.0 can be leased
again and need a verdict. In 0.36.0 they could not be leased until a `revise`
dropped the requirement, and a plain `accept` closed them.
