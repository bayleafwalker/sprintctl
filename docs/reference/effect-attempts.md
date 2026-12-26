# Authenticated cooperative attempt facts

sprintctl 0.17.0 / remote schema22 adds five owner operations under the existing
`work.effect.mark-applied` authority. Ordinary work scopes cannot call them.
Calls use a native `idempotency_key` inside their arguments; an outer envelope
key is prohibited, because a transport cache must never replay fresh dispatch
permission. The owner does not invoke, queue, schedule or retry provider work.

| Operation | Required arguments | Meaning |
| --- | --- | --- |
| `work.effect.attempt-open-v1` | `intent_id`, `revision`, `canonical_intent_digest`, `expected_revision`, `release_digest`, `target`, `idempotency_key` | Authorize one declared operation against the exact accepted intent/current full Release. |
| `work.effect.attempt-redeem-v1` | `attempt_id`, `authorization_digest`, `idempotency_key` | Consume the authorization before a cooperative provider invocation. |
| `work.effect.attempt-seal-unused-v1` | Same as redeem | Close an authorization that was never redeemed. |
| `work.effect.attempt-report-applied-v1` | Same as redeem, plus `commit_sha`, `pr_url` | Attribute the applier's report to an already redeemed PR authorization. |
| `work.effect.attempt-get-v1` | `attempt_id` | Read its current state and verified complete event chain in one read-only snapshot. |
| `work.effect.state-v1` | `intent_id` | Read the derived state of each authorization; see [Derived effect state](#derived-effect-state). |

All operations except `state-v1` bind repository, workspace, principal, client and grant from
the authenticated context. An applier does not need a proposer run. The intent
must belong to its workspace. Another identity cannot adopt an authorization,
including through a previously committed idempotency key.

`expected_revision` is the full owner revision, including `@revise:<count>`;
plain description revisions are refused. Open and fresh redemption recompute
the stored intent digest and require the exact current Release and existing
protected verification guard. Sealing and reporting may record an old attempt
after its work basis changed, because they grant no new invocation permission.

An authorization expires. `attempt-open-v1` takes an optional `ttl_seconds`
from 1 to 86400 (24 hours); without it the owner applies the maximum, and a
longer one is `invalid-arguments` (422). The result carries the applied
`authorization.expires_at`, which `authorization_digest` covers, and a replay
returns the original one. From that instant on the owner's clock, a redemption
that has not happened yet is refused with `effect-attempt-expired` (409), also
if it waited for a lock past it. The refusal is kept as an item event
`effect-attempt-redeem-expired`, which no other served operation or event command can write, once per
idempotency key, and the same key
gets the same refusal again. The authorization stays `accepted`, readable and
sealable. Replays and reports of an earlier redemption are not affected.

Authorizations opened before 0.36.0 have no `expires_at` and stay redeemable
until they are redeemed or sealed or their basis changes. No schema migration
is involved, so an owner older than 0.36.0 on the same database ignores an
expiry; do not run both versions side by side.

The target is a closed union:

```json
{"operation":"push_branch","branch":"<configured-prefix>/<intent-id>","commit_sha":"<prepared-Git-object-id>"}
```

```json
{"operation":"open_pull_request","branch":"<configured-prefix>/<intent-id>","commit_sha":"<prepared-Git-object-id>","base_branch":"main"}
```

The owner derives repository, base commit and title/body hashes from stored
intent content. The prepared commit is the applier's declaration. The provider
and reconciler still check allowlists, protected refs, signatures and actual
remote heads. Push and PR creation require separate authorizations. Only one
authorization can exist per repository/intent revision/provider operation,
regardless of identity, target or idempotency key. Sealed authorizations cannot
be reopened; a new intent is required for another authorization.

Attempt state is `accepted → redeemed` or `accepted → sealed_unused`. Facts
are appended in the same transaction:

1. `attempt_authorization_accepted` records the immutable authorization.
2. `invocation_authorization_redeemed` or `attempt_closed_without_redemption`
   records its single consumption outcome.
3. A redeemed PR authorization may receive one `application_report_received`.

The native ledger stores historical receipts only. After commit, redemption
returns `delivery: "fresh"` and `dispatch_permitted: true` for the fresh
delivery. A same-key retry returns the identical historical receipt with
`delivery: "replay"` and `dispatch_permitted: false`, even if the original
reply was lost. A different-key retry of a consumed authorization refuses.
The reconciler must retain its own durable dispatch tracking and reconcile an
ambiguous redemption; it must never treat a replay as permission to invoke.

These facts have narrow meanings. Redemption does not prove a provider call,
success or failure. Sealing does not prove subject-wide non-invocation; legacy
or unrelated actors may still act. A report is an authenticated applier claim,
not an independent completion observation, and it does not transition the
legacy intent to `applied`. Independent provider evidence and a separately
qualified evaluator are still required. `work.evidence.evaluate-v1` retains
its existing unsupported execution-fact result.

## Derived effect state

Two reads derive, for each authorization of an effect, its `provider_operation`,
`effect_state` and `reason_code`. Nothing is stored.

| Operation | Who may ask | Names the effect by |
|---|---|---|
| `work.effect.state-v1` | holders of `work.effect.mark-applied` in the intent's workspace; no run needed | `intent_id` |
| `work.evidence.evaluate-v2` | the run that proposed the effect, for its own work item, with `work:read` and `work:evidence` | `intent_id` or `attempt_id`, plus the arguments of `evaluate-v1` |

If the proposing run is gone, `state-v1` still answers. It returns no evidence and
no run or applier identity.

| Owner records | `effect_state` | `reason_code` |
|---|---|---|
| authorization not used, or sealed | `unknown` | `authorization-use-not-established` |
| authorization used | `effect_uncertain` | `authorization-used-outcome-unproven` |
| application recorded independently | `effect_recorded_applied` | `unchecked-independent-statement` |

- **Time decides nothing.** An expired authorization, a lapsed reservation or a
  silent harness does not change the state. The state does not say whether the
  harness is alive.
- **What settles it.** Only `work.effect.mark-applied-v1`, called by a principal
  that neither proposed the effect nor held the authorization, for exactly the
  prepared commit. That is a statement; nobody here checks the target. The
  applier's own report is kept, but settles nothing and never replaces a
  recorded application.
- **`evaluate-v2` overall.** `effects` lists every authorization asked about.
  `effect_state` and `effect_reason_code` are those of the least settled one, and
  `unknown` if there is none. `recommendation` is `reconcile`, except for
  `effect_recorded_applied` with a current Release and valid evidence, where it
  is `none`. `reason_codes` always starts with the reason, so `none` still shows
  that it rests on an unchecked statement. `authorizes_execution` is always false.
- **Refusals.** An effect of another workspace, run or work item is refused
  exactly like an unknown one: `effect-not-found` or `effect-attempt-not-found`,
  404. Neither read says that an authorization was sealed or that a report
  arrived; that stays with `work.effect.attempt-get-v1`.
- PostgreSQL only; the local SQLite backend answers `unsupported-backend` (501).

The deployment-owned migrator installs schema22 atomically under its existing
global migration lock. It refuses foreign names. Immutable guards prevent
changing/removing authorizations or events; deferred consistency guards reject
commits with a state transition and missing fact. Runtime startup remains
read-only and admits exactly schema22. Publishing this source release does
not itself migrate any shared or Cloud deployment.
