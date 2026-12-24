---
doc_id: sprintctl.reservation-model
status: draft
supersedes: sprintctl.claim-ownership
---

# Reservation model protocol

This document closes the verification boundary around credential-free
reservation creation, activity tracking, reassignment, release, and
SQLite/PostgreSQL parity. It records intended safety separately from what
current evidence establishes.

This protocol supersedes `sprintctl.claim-ownership`.

## Contract

| Field | Contract |
|---|---|
| Subject | One reservation set for one repository-scoped work item |
| State variables | reservation ID, item ID, role, status, actor, session id, instance id, created at, last activity at, released at, interruption reason |
| Conflict report | `reserve` returns `conflict`, `conflicting_reservations`, and `conflict_severity` (`warning` for execution-beside-execution, otherwise `informational`) |
| Operations | reserve, touch, release, reassign, list, show |
| Roles | `execution`, `verification`, `observation` — the relationship to the work, which is what makes an overlap classifiable |
| Reservation precondition | Item exists; no proof is required and no exclusivity is enforced. Overlap is reported, never refused |
| Proof precondition | None. Reservations are advisory coordination signals, not capabilities. |
| Success effect | The backend commit durably creates, updates, reassigns, releases, or removes the reservation |
| Failure effect | Validation failures must not apply the requested reservation mutation; diagnostic events are separate history effects |
| Unknown outcome | A lost response after a commit may leave a created, touched, reassigned, or released reservation even though the caller did not receive success |
| Idempotency | `reservation reserve` is not an idempotent request; retry only after observing current state. `reservation touch` and `reservation release` are idempotent by effect. |
| Recovery | List reservations and reassign or recreate; there is no recoverable credential |
| Projection | Read surfaces derive from backend rows and events and never include secrets |
| Liveness | No automatic progress is promised; activity tracking, operator reassignment, or release enables later progress |

## Where the retired claim guarantees went

A claim used to protect item changes. A reservation protects nothing, so each
guarantee now has another owner:

| Claim-era guarantee | Current owner |
|---|---|
| Only the claim holder may change an item | Compare-and-swap on the item or sprint revision: a write based on an outdated revision is refused, whoever sends it |
| A retried command has one effect | Command identity: the same `event_id` and content returns the first decision; different content under that identity is refused |
| A retried reserve creates one row | Only `work.reservation.reserve-v1` (key required, stored result replayed). `reservation reserve` is one-shot |
| A displaced owner cannot finish the work | Item status and terminal decisions, checked under the item's row lock. Exclusive hosted work uses the separate work lease below |
| A second worker is kept out | Nothing. Overlap is recorded and reported |

## Linearization candidates

- SQLite reservation creation enters `BEGIN IMMEDIATE` and inserts the
  reservation row. The commit is the durable linearization point; the reserved
  write transaction serializes competing local writers.
- SQLite reassignment and release take effect at their update commit.
- PostgreSQL reservation creation takes a repo-scoped
  `pg_advisory_xact_lock`, reads the item's active reservations
  `FOR UPDATE`, and inserts within the same transaction. The transaction
  commit is the durable linearization point. Because reservations are
  advisory, multiple active reservations on the same item are permitted.
- PostgreSQL reassignment and release take effect at their update/delete
  commit.

The intended invariant is visibility: active reservations are surfaced to
operators and read contracts. It is not at-most-one live owner. Independent
connection histories exercise overlapping reservation creation and observe
that both are accepted and then reported as conflicts. This is
`concurrency-tested` visibility evidence, not a fencing-token or distributed
lease claim.

## CLI references and session context

`reservation reserve --item-id` and `reservation list --item-id` accept an
integer or a repository-scoped reference such as `sprintctl#2655`. The prefix
selects the existing repository scope; a conflicting explicit scope or repository
marker is refused before owner calls or local database access. The owner still
receives an integer item ID. A recommendation is not authority to cross scopes.

For `reserve` and `touch`, an explicit `--session-id` takes precedence over
`SPRINTCTL_RUNTIME_SESSION_ID`, then `CODEX_THREAD_ID`. With none of those set,
the interactive fallback is `interactive`. These are advisory session labels,
not credentials or ownership proof. Actor binding remains the authenticated
identity in served mode and an explicit actor in local mode.

## Conflict policy

A reservation is a detector, not a lease. `reserve` therefore always records
the reservation and reports the overlap it found:

```text
reservation reserve
  → succeeds
  → conflict=true / conflicting_reservations=[...]
  → both reservations remain active and visible
```

Refusing the second actor would not stop that actor working. It would only
stop the work being recorded, either turning the ledger into de-facto locking
or pushing the second session into working unobserved — the worst outcome for
a coordination ledger.

Displacing another session is a separate, deliberate act:

```text
reservation reserve --interrupt-existing
  → interrupts the item's active execution reservations
  → records `interrupted by <actor> (<session>)` and a durable audit event
  → creates the new reservation
```

The flag is scoped to `execution` reservations: a takeover replaces the party
claiming to be doing the work, not everybody else's coordination signals. It
is deliberately not named `--override`, which suggests bypassing an
authorization check — precisely the concept v3 deletes.

## Activity

`last_activity_at` is an operational heuristic, not a heartbeat and not proof
of ownership. Nothing lapses, and no reservation ever changes state because
time passed.

- It advances **implicitly** on a successful item-scoped mutation attributed
  to the reservation's *session* — status, edit, note, ref, dep, and
  item-scoped event writes. Attribution is by session id, never by a matching
  actor name, and reads never qualify.
- Direct callers are attributed from the ambient session
  (`SPRINTCTL_RUNTIME_SESSION_ID`, else `CODEX_THREAD_ID`). Served callers
  attach that session to the invocation, because the authority cannot observe
  a remote client's session; the operation set and the argument each one uses
  to name its item live in `sprintctl/reservation.py` so the two paths cannot
  disagree.
- `reservation touch` remains available for work happening outside sprintctl
  (long external or git-only work).

## Releases

An `execution` reservation freezes what it picked up (S3, schema 15 /
SQLite 24). In the reservation's own transaction it creates, idempotently, a
`work_release` row and stores its `release_digest` on the reservation.
`verification` and `observation` reservations freeze nothing.

- A release holds the item revision
  (`item:<uuid>@description:v<N>@sha256:<hex>@revise:<count>`), the
  acceptance contract (default `{"review_required": true}`, TS-11) and the
  item's context refs (type, target, label). `release_digest` is the sha256
  hex of their canonical JSON with the item's aggregate UUID, so the same item
  state always yields the same digest and any edit, ref change or revise
  yields a new one.
- `work_release` and `release_commit` are append-only: UPDATE, DELETE and
  TRUNCATE are refused by trigger.
- The current release is derived, never stored: the release frozen most
  recently at the item's current revise count. A `revise` decision retires it,
  and the next execution reservation freezes a new one.
- A decision without a `release_digest` binds the item's current release, if
  any. A digest that is not a release of that item is refused.
- The schema enforces the same rules against an older runtime during a
  rolling deploy. A new execution reservation without a release is refused. A
  reservation can only name a release of its own item, and its
  `release_digest` never changes once written. A new item decision must name a
  release of its item, and it may omit one only while the item has no current
  release. Existing rows are not re-checked, so legacy execution reservations
  with no digest stay valid, and archive import and recovery carry history
  unchanged.
- A queued reservation request may carry `expected_revision` (the release
  revision, or the item's description `edit_revision`). If the item moved on
  since, the reservation is refused with `stale-basis` instead of freezing a
  revision the requester never saw.

## Staleness is policy, not model

The ledger stores facts; what an age *means* is operator policy in
`sprintctl/reservation_policy.py`:

| Horizon | Default | Effect | Override |
|---|---|---|---|
| `stale_after` | 4 hours | Read surfaces mark an active reservation `stale`. Display only. | `SPRINTCTL_RESERVATION_STALE_AFTER_HOURS` |
| `interrupt_after` | 7 days | An **explicitly invoked** `maintain sweep` may interrupt reservations idle for longer. | `SPRINTCTL_RESERVATION_INTERRUPT_AFTER_DAYS` |

The seven-day horizon means "a sweep an operator runs may interrupt
reservations older than this", not "something expires in the background after
seven days". A sweep touches only reservations of open items: a done item's
history ends with the decision that closed it, so its reservations are never
swept.

## Retired proof concepts

The following concepts from `sprintctl.claim-ownership` are retired:

- `claim_token` as a bearer secret
- `lease_epoch` as a future fencing value
- rotate-mode handoff that invalidates a prior token
- `claim recover`, `claim resume`, and local token sidecars
- TTL-as-security and heartbeat contracts
- coordinator-delegation exclusivity exception

Database recovery (`sprintctl db recover-from-remote`) never restores active
reservations: the recovered SQLite carries reservation rows for audit, but
active reservations are closed as `interrupted`. A recovered database is a new
authority instance — pre-recovery reservations do not continue, and work must
be re-reserved. This keeps recovered files free of usable credentials and
prevents split-brain continuity when the source authority is still reachable.

## The durable work lease is a separate mechanism

Everything above describes advisory reservations, and it is unchanged. Since
0.9.0 (commit `81f3824`, agentops#2520) the served authority also carries an
**exclusive durable work lease**. It is a different mechanism with its own
table and operations; it does not replace, create, or consult reservations.

- **Who uses it.** The hosted claim tools of the Vuoro MCP edge
  (`claim_work`, `heartbeat`, `report_outcome`, behind the `vuoro:work.claim`
  scope) call the catalog operations `work.lease.acquire-v1`,
  `work.lease.heartbeat-v1`, `work.lease.report-outcome-v1` (with the
  deprecated alias `work.lease.complete-v1`) and `work.lease.read-v1`
  (`sprintctl/vuoro_adapter.py`; handlers `WorkApplication._claim_acquire`,
  `_claim_heartbeat`, `_claim_complete`, `_claim_read` in
  `sprintctl/work_application.py`). No `sprintctl` CLI command takes a lease,
  and `reservation reserve` behaves exactly as described above.
- **Storage.** `work_lease` and `work_outcome_report`, installed by PostgreSQL
  schema 18 (`_apply_schema_version_18` in `sprintctl/pg.py`). Schema 29 adds
  `basis_item_revision` and `basis_release_digest` to each newly acquired
  lease. The lease
  functions (`acquire_lease`, `resume_lease`, `heartbeat_lease`,
  `complete_lease`) exist only in `sprintctl/pg.py`; SQLite has no lease.
- **Exclusive.** A partial unique index (`uq_work_lease_active_item`) allows at
  most one `active` lease per item. Claiming an item whose current lease is
  still fresh is refused with `lease-held`.
- **TTL and heartbeat.** The TTL is authority configuration, never a caller
  argument: `SPRINTCTL_LEASE_TTL_SECONDS`, else `DEFAULT_LEASE_TTL_SECONDS` =
  600 s, bounded to 30–3600 s (`_lease_ttl`). Every lease advertises
  `heartbeat_interval_seconds` = TTL / 5 (`HEARTBEAT_INTERVAL_DIVISOR`), so
  120 s at the default. A lease is stale once `heartbeat_at + ttl_seconds`
  has passed (`_lease_is_stale`).
- **No background expiry.** The authority evaluates a lease against its own
  clock only when someone calls it (claim, heartbeat, report). Nothing sweeps
  or expires leases in the background.
- **Takeover and resume.** Another binding can claim an item whose lease is
  stale: the old lease becomes `superseded` and a `work.claim.taken-over`
  event is recorded (`_acquire_locked`). A superseded holder's heartbeat is
  refused with `claim-superseded`, and its report is kept but `rejected`. The
  same binding re-presenting the
  same claim key resumes its own lease (`resume_lease`).
- **Settlement.** An outcome report is always stored as evidence. The owner
  then settles it under the item's verification profile or records it as
  `rejected` (for example `lease-expired`, `claim-superseded`) without
  changing the item (`complete_lease`).
- **Basis binding.** Schema 29 captures the full item revision and current
  Release digest under the item lock at acquisition. The report path compares
  both with current owner state under that lock before writing a Decision. An
  edit or new Release makes the lease basis stale; its report is retained,
  the lease is released, and no Decision is written. A schema-28 lease has no
  recoverable acquisition basis and remains unsettleable after migration. A
  null Release digest is a valid pinned absence only when the revision pin is
  present and there is still no current Release.
- **Shared locking only.** Leases and reservations share the repo-scoped
  advisory lock (`_lock_repo_for_claims`) so that maintenance activation, which
  counts both, cannot race a claim. A terminal item decision settles any
  active lease on the item.

The "no TTL, no heartbeat, no lease" statements in this document and in
[reservation discipline](../advanced/reservation-discipline.md) apply to
reservations only.

## Backend parity evidence

Backend parity means equivalent accepted/rejected histories and public contract
shapes for the bounded scenarios, not identical SQL. Neither backend arbitrates
who may reserve: the `idx_reservation_active_execute` partial unique index that
once made exclusivity a database law was removed in SQLite schema 22 and
PostgreSQL schema 12, because a constraint that refuses registration cannot
prevent work — only its record. Independent connections on both backends
create overlapping execution reservations, all of which commit and are then
reported as conflicts.

The serialization that remains is narrower and exists for a different reason.
SQLite opens `BEGIN IMMEDIATE`, taking a whole-database write lock; PostgreSQL
takes a repo-scoped `pg_advisory_xact_lock`. Both do so because maintenance
activation gates on a *count* of active reservations, which no index can
enforce: without that lock, an activation counting zero and a concurrent
`reserve` could both commit. An active exact-plan maintenance capability is
consequently the only condition under which `reserve` still refuses, and it is
a property of the repository rather than of who else is working on the item.

Both backends durably record reservation creation, touch, reassignment, and
release as rows, and append the same lifecycle events —
`reservation.reserved`, `reservation.interrupted`, `reservation.reassigned`,
`reservation.released` — as system events on the item. Since reservations
carry no credential, that trail is the only durable record of who displaced
whom and why, so it is pinned on both backends rather than assumed. `touch`
deliberately appends no event: it moves a clock, and an event per bump would
recreate the heartbeat log v3 removed. One role taxonomy and one policy module
serve both facades, so they cannot drift. The visibility result is classified as `concurrency-tested`, not
as a general cross-operation linearizability proof.

## Schema compatibility

The runtime admits only the PostgreSQL schemas from `MINIMUM_SCHEMA_VERSION` to
`CURRENT_SCHEMA_VERSION` in `sprintctl/pg_migrations.py`; the
[schema compatibility reference](../reference/postgres-schema-compatibility.md)
gives the current range. Every admitted schema has the reservation model in its
present form: reservation storage arrived in schema 8, the live `claim`
relation disappeared in 10, and the overlap and role correction is 12.
Migrations are deployment-owned.

Retired claim rows survive only in `claim_history`, with `claim_token` cleared
and the other columns, `lease_epoch` included, kept as audit evidence. See the
[archive boundary](../claim-archive-boundary.md).
