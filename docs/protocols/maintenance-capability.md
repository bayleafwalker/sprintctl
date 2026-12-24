---
doc_id: sprintctl.maintenance-capability
status: draft
supersedes: null
---

# Exact-plan maintenance capability protocol

Sprintctl persists lifecycle authority for an independently reviewed
`maintenance-envelope/v1`. It does not execute Git, publication, backup,
migration, or cluster commands. The capability ID is a non-secret reference;
every state change is fenced by an exact revision and immutable request ID.

## Authority boundary

`prepare` freezes canonical envelope bytes, digest, exact plan reference,
operator decision, repositories, steps, commands, reviews, verification,
publication evidence, window, JIT constraints, abort, and audit policy.
`attest` records that preparation has been independently checked. Preparation
and attestation may occur while ordinary reservations are active.

`activate` is different: it counts reservations in the authoritative backend
and fails while any is active. On PostgreSQL it also fails while any work lease
is live, meaning its heartbeat has not expired. The frozen envelope's
`start_gate` must name `plan-1` and carry `dependent_implementation_sessions`
and `active_reservations`, each with `expected_count: 0`, `observed_at`,
`evidence_ref` and `receipt_ref`. After activation,
the maintenance capability—not a reservation, lease, credential, approval, recovery
record, or publication grant—is the sole authority for its exact reviewed
steps. A later reservation or lease does not enlarge the capability.

Each `activate` or `observe` effect identifies one exact step and registered
command plus content-addressed command and effect receipts. Required JIT values
must be declared in the envelope, match their frozen patterns, and be bound no
later than their target-step deadline. They cannot select commits, commands,
paths, reviewers, authority, or recovery policy.

## State and failure model

The durable sequence is `prepared → attested → active → observing →
reconciled`. `abort` and `revoke` terminalize any non-terminal capability;
evaluation at or after immutable `expires_at` terminalizes it as `expired`.
Expiry cannot be renewed or extended. Continuing work requires a new envelope,
new review, new capability ID, and a new zero-reservation activation gate.

Every request carries a canonical UUID and expected revision. Replaying the
same request and bytes returns the prior receipt; changing bytes under the same
request ID rejects. A new preparation evaluates expiry using database-observed
time after acquiring its writer transaction/lock and checking exact replay.
At or after `expires_at`, it rejects without creating a capability, receipt,
or resource binding. Supplied `at` remains audit data and cannot admit an
expired envelope or reject an otherwise valid one. Exact replay still returns
the original result even after the window closes.

Each receipt has two times. `created_at` is the supplied audit time.
`decided_at` is the database instant that decided admissibility, exactly as it
was compared with the window. Exact replay returns the original `decided_at`.
Receipts written before this field existed, or on a PostgreSQL schema without
it, have none: their decision instant is unknown, and `created_at` is not a
substitute. The served operations do not return `decided_at`; their result
contracts are unchanged.

A stale revision, wrong
plan/step/command, missing receipt,
late JIT binding, active reservation, invalid transition, or expired window
has no requested authority effect. SQLite uses `BEGIN IMMEDIATE`; PostgreSQL
serializes preparation with a repository-and-capability advisory lock, then
locks the repository-scoped capability row for transitions. This is bounded CAS/idempotency
evidence, not a general distributed linearizability claim.

## Recovery and audit

Recovery `observation` and `requested-command` records append immutable audit
input only and return `authority: none`. They cannot prepare, attest, activate,
advance, reconcile, abort, revoke, or expire a capability. Reconciliation must
retain command/effect/review/publication/JIT/start-gate/abort receipts, correlate
the incident and actor, export an append-only or content-addressed history, and
redact credentials and capability secrets.

PostgreSQL parity tests must use disposable repository scopes. Fault and
concurrency tests must never run against the shared served backend.
