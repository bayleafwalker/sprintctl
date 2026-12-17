# Operator request lifecycle candidate

This document describes a schema 30 source candidate. It is not a deployed
service or a qualified human workflow.

## Records and scope

`operator_request` stores the stable request ID, requester, current revision,
material packet revision, lifecycle state, complete packet and digests.
`operator_request_dependant` links one work item and source session to the
request, retaining the status revision observed when it was attached.
`operator_request_event` records revisioned progress and lifecycle history.
Every read and write binds the repository to the service scope and workspace to
the authenticated identity; neither is accepted as a caller argument.

Request text is untrusted instruction content. The packet validator refuses
credential and transcript fields by name, requires a complete versioned
procedure, and rejects duplicate dependencies and unsafe integer values.
Mutations use the owner idempotency ledger and expected revisions. An exact
retry returns the stored result; a stale revision returns a conflict.

Each served get, list or event-page response uses one read-only PostgreSQL
repeatable-read snapshot. Request headers, dependant rows and current work
revisions therefore describe the same database snapshot, including when a
writer commits between constituent reads. The short-lived sibling connection
closes on success or rejection without ending a caller-owned transaction.
Separate responses and pagination requests can observe different snapshots;
the read does not lock out later work changes or authorize an effect.

`work.request.continuation-v1` projects a supported human-attested resolution
and each active dependant's work coordinates in one such snapshot. It is
advertised only by a schema29-capable owner implementing the operation. Expired
freshness or changed work yields `needs-refresh`; unresolved reports and
unsupported resolution evidence are refused. The packet omits attestation
text and actor identity. Reading does not record delivery acknowledgement,
wake a runtime, change work status or grant protected-effect authority.

`work.request.continuation-receipt-v1` lets the authenticated requesting
principal with `work:write` record receipt for one affected work item. The
owner binds the immutable receipt to its current human-attested resolution,
material revision and packet digest, current work status revision, and its
own active session routing metadata. Callers cannot supply a session.
Authenticated service identity and workspace authorization remain required.
The owner scopes the request and principal to that workspace and re-reads the
work item in the repository through an owner-stored dependant link; it has no
independent work-to-workspace provenance or authenticated session identity.
The status check is not material source verification. The owner serializes
with request changes and locks work against concurrent status
changes; expired freshness or a different current status token is refused.
The status token encodes item identity and current status, not a monotonic
work revision: an intervening status change and return, or a description edit,
is not detected. This receipt does not prove that all work material remained
unchanged. Session strings are
not authenticated identities: this is a principal's receipt, not proof that
a runtime received, consumed, woke or resumed anything. It does not mutate
work or grant effect authority.

The receipt has a logical uniqueness key for request, resolution, work and
work status revision, so concurrent different-key calls commit at most one
record. The owner idempotency ledger returns an exact historical receipt after
a lost response; that replay is not a renewed freshness or work-currentness
check. Reconcile with a new continuation read and independently verify any
work material needed before acting. The immutable
receipt table is independent of request events, preserving the existing v1
continuation revision and response. A schema 30 migration and exact catalog
startup gate are required; this source candidate does not deploy either.

## State changes

- Publish creates an `open` request and its initial active dependants.
- Procedure progress appends a step event for one active work/session link.
- A performed report moves the request to `reported-performed`; partial or
  uncertain reports move it to `verifying`. None of those reports resolve the
  request.
- The requesting principal can revise a live request after a report. Changing
  the packet increments its material revision and returns it to `open` in the
  same transaction as its revision event. The previous report remains in
  history; attestation requires a new report about the current packet. A
  stale concurrent attestation conflicts, and terminal requests stay terminal.
- `work.request.attest-v1` requires `work:approve`, a current revision and a
  prior performed or uncertain report. It records a labeled
  `human-attestation` event and resolves the request. It does not grant
  protected effect authority or replay an operation.
- Decline requires `work:approve` and remains distinct from completion.
- Withdrawing one dependant keeps the others active; withdrawing the last one
  moves the request to `withdrawn`.
- Supersession creates a replacement request with the active dependants and
  marks the old request superseded. Its old dependant rows remain as withdrawn
  history.

The event table rejects update, delete and truncate in PostgreSQL. Startup
checks the exact catalog including the event guard function and triggers.

## Known limits

Freshness currently compares the packet's `fresh_until` value with the owner
clock. There is no live session-liveness observation or source-owner
revalidation, so this does not prove a blocker is still current. The `unknown`
freshness value is reserved for that future evidence path.

This candidate does not yet provide source-observation verification, per-
runtime-session continuation acknowledgements, native wake/resume, local offline
outbox reconciliation or assignment. Event reads let
clients reconcile durable owner history; they do not prove that an event was
delivered to a native runtime.

## Deferring a request

Discover all three optional operations in the current repository catalog.
The implementation uses the existing schema 28 request event history and
owner idempotency ledger. No migration or change to the v1 request snapshot
is needed. An older client can still show the request without a deferral
indicator. A missing operation means attention status is unavailable.

- Read `work.request.attention-v1` with `work:read` and `request_id`. Join the
  response to a request only at the same repository, workspace, ID and
  revision. Refresh on mismatch. The response includes `request_revision`,
  `review`, and the last uncleared `deferral` with `set_revision` and
  `recorded_at`, or null. Use `review` to decide what to surface.
- With `work:evidence`, send `work.request.defer-v1` with the request ID,
  expected revision, idempotency key and a trigger. Use a future UTC
  deadline such as `{"kind":"until","until":"2090-01-01T00:00:00Z"}`, or
  `{"kind":"change","source":"release","observed_revision":"sha256:abc"}`
  matching a source in the current packet. This checks the recorded blocker.
  An external source change must be reconciled into the owner packet.
- Clear with `work.request.defer-clear-v1`, the same scope and a fresh key
  at the current revision, omitting the trigger. Both writes lock the
  request and commit a new revision and event together. Retry lost replies
  with identical inputs and key, then reread. A replay is historical.

A live current request stays `deferred` only until the deadline or later
activity. It returns for `review` when due, cleared, or updated. Stale
work, changed material or expired instructions take precedence and show
`needs-refresh`. Terminal requests show `closed`. Deferral is shared within
the request scope, grants no authority, and never completes work or schedules
a wake. Clients must refresh to notice time passing.

## Coordinating a procedure step

Discover `work.request.steps-v1` and `work.request.progress-v2` before
relying on exclusive starts. Use v2 for all new progress submissions. Never
fall back to v1 on rollback. This owner enforces the same checks and shares
the idempotency ledger across both versions, but older owners accept
unrestricted v1 progress. The schema 28 read takes `request_id` and
`work:read`. It returns `request_id`, `request_revision`, `material_revision`,
`readiness` and a list of steps in procedure order. Match the current
repository, workspace, authenticated principal, request and revision before
displaying progress. Do not share an actor-relative projection between users.

- Each step has `step_id`, `status`, `ownership` and `event_revision`. An
  unstarted step has status `unstarted`, ownership `none` and null revision.
  Otherwise the latest step event supplies the revision. Ownership is
  `self` or `other` relative to the authenticated principal. Conflicting
  legacy actors or a restart after an unresolved outcome yield `conflict`
  and `uncertain`. No client may claim such a step.
- Only `open` readiness permits a start. `reported` means verification is
  pending, `closed` means terminal, and `needs-refresh` means expired or
  changed dependant work on a live request. Recheck the real target and
  preconditions independently. The stored work status token cannot detect
  changes that leave the same status.
- Before acting, submit `work.request.progress-v2` with `work:evidence`,
  status `in-progress`, current expected revision, an active work/session
  link, step ID, note and a fresh idempotency key. A request row lock
  serializes claim admission with request edits. The owner locks active
  work against status changes, checks freshness, and commits the event
  and revision together. One claim covers all dependants. Withdrawing
  a link does not release it. Session strings do not identify operators.
- On response loss retry with exactly the same arguments and key. That
  result describes history. Read current progress and reconcile the
  target before proceeding. A new key cannot repeat a start, even for
  the same principal. An owner can mark a step `blocked` when it knows
  no effect occurred, then restart after revalidation. Use `uncertain`
  for a possible effect. Only the same principal can reconcile that step
  as `completed` with a note recording the verified result. Completion
  cannot be reopened. There is no expiry, takeover or automatic retry.
- Direct observations (`completed`, `blocked`, `uncertain`) remain supported
  for previously unrecorded steps. Stale instructions do not prevent
  recording observations. A performed report remains an independent,
  unverified assertion. It neither completes steps nor permits new starts.
  Unfinished or conflicting progress prevents supersession and changes
  to execution, step IDs or instructions. If ownership cannot be reconciled,
  existing withdrawal, decline and human-attestation rules still apply.
  Terminal decisions preserve step history and close all starts. Never
  report success to clear a block.
- A refresh of the blocker, reason or procedure metadata retains progress.
  A revision records the IDs of steps whose instructions or execution
  context changed. Those steps start afresh. Legacy revisions lacking
  this record retain progress conservatively. Check the actual target
  when changing instructions, step IDs or requests. Text comparison cannot
  prove two instructions have different effects.

This coordinates progress only. It grants no protected-effect authority,
does not fence an external system, and cannot distinguish operators who
share a principal. Independent PostgreSQL connections concurrency-test
the single-winner application invariant. SQLite has no request owner.
