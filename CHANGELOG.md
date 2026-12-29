# Changelog

## Unreleased

- `scripts/s4_shard_material.py freeze --archive` and `scripts/s4_shard_compare.py --archive` read shards from an archive repository that holds copies from many checkouts. They take one owning name at a time and every distinct line once. `names` lists the owning names. `freeze` now refuses more than 100,000 lines, the limit of one manifest.
- **Fix:** `scripts/s4_shard_import.py undo` could not remove an import from a storage with tens of thousands of records: two references had no index, so each deleted row read a whole table until the 10-second statement limit ended it. The undo now has both indexes while it runs, and `--statement-seconds` raises the limit. Nothing was changed when it stopped.
- **Fix:** `scripts/s4_shard_import.py undo` searched all of Work for rows that name the import while every write to Work waited. With a million rows that took longer than the 10-second limit, so it refused. It now searches before it takes its locks, and under them reads only the rows written since.

## 0.39.0

**Upgrade.** There is no migration: PostgreSQL stays at schema 38 (32 to 38 accepted) and SQLite at 26. Upgrade the server before the clients that use the new operations. To roll back, reinstall 0.38.0; no restore is needed. Tasks, comments and changes made meanwhile stay.

**Catalog.** New operations: `work.item.create-v2`, `work.item.update-v1`, `work.item.comment-v1`, `work.lease.acquire-v2`, `work.lease.heartbeat-v2`, `work.lease.report-outcome-v3`, `work.effect.state-v1` and `work.evidence.evaluate-v2`. New authority: `work:task.update`. No published operation changed its schema. A task creation retried across this upgrade with the same key, first as `create-v1` and then as `create-v2`, makes a second task.

- Bots and agents can write tasks. `work.item.create-v2` needs no `sprint_id`: it uses the active sprint, or `Open tasks` when several are active, or opens `Open tasks` when none is. `work.item.update-v1` changes title, description, priority, assignee and status, and `work.item.comment-v1` adds a comment that `work.read.item` lists. `work.lease.acquire-v2`, `heartbeat-v2` and `report-outcome-v3` are the lease operations with an optional `agent`. `agent` is a declared name, stored in task events beside the verified actor; it decides nothing. New authority: `work:task.update`. No published operation changed and there is no schema change. `work.event.add` and `work.item.note` now refuse the event types `item-created`, `item-updated`, `item-commented` and `agent-declared`. See `docs/reference/vuoro-work-adapter.md`, "Task operations for bots".
- Two new reads derive the state of an effect whose authorization was opened. An authorization that was used, without an independent record of the application, is `effect_uncertain`; time alone never changes that. `work.effect.state-v1` answers holders of `work.effect.mark-applied` by `intent_id`, also when the proposing run is gone. `work.evidence.evaluate-v2` adds the state to `evaluate-v1` for the proposing run. `evaluate-v1` is unchanged and there is no schema change. See `docs/reference/effect-attempts.md`.
- `scripts/s4_shard_import.py` approves, imports and undoes one prepared shard manifest, each in one transaction and each with `--dry-run`. `undo` removes exactly one import and restores the state from before its approval. `approve` refuses events that another import already holds, and `scripts/s4_shard_compare.py` now reports such events. No schema change. See `docs/guides/s4-evidence-rehearsal.md`.

## 0.38.0

**Upgrade.** There is no migration: PostgreSQL stays at schema 38 (32 to 38 accepted) and SQLite at 26.

1. Back up the database.
2. Upgrade the server before the clients. `reservation overlaps` needs a 0.38.0 server.
3. Upgrade everything that reads write scopes before you use a repository prefix in one.

To roll back, reinstall 0.37.0; no restore is needed. But 0.37.0 reads a stored scope with a repository prefix as no declared scope. An appended history stays readable; only 0.38.0 can check or undo it.

**Catalog.** One new operation, `work.read.write-scope-overlaps`. No other operation changed.

- `remote-schema`, `migrate-to-remote` and `remote-backfill` recommend `SPRINTCTL_URL` over `--url`, in their help and when no URL is given: a password in an argument shows in the process list. `--url` still works.
- `remote-backfill` reads its source from `SPRINTCTL_SOURCE_URL` if `--source-url` is not given.
- `remote-backfill --append` adds older history to a repository that already has rows in the destination. `--dry-run` counts it first, `--verify-append` compares it with the source, and `--undo-append` removes it while nothing has changed it. `--export-file` and `--source-file` carry the source where no single place reaches both databases. See `docs/guides/remote-mode.md`.
- **Fix:** `remote-backfill` left out the claims of a source older than schema 10 without saying so. It now copies them to the claim history, without their tokens, and lists every other source table with rows that are not copied.
- `work.lease.report-outcome-v2` waits up to 3 seconds for its table locks, not 1. Autovacuum takes the same kind of lock and gives way only after a waiter's `deadlock_timeout`, 1 second by default, so a report failed for as long as autovacuum worked on one of those tables. Nothing was written, and a retry with the same key was safe. If `deadlock_timeout` is set to 3 seconds or more, this can still happen. It can also happen while autovacuum prevents transaction ID wraparound, because it does not give way then. Row locks taken later in the same transaction wait up to 3 seconds too.
- `reservation overlaps` (`work.read.write-scope-overlaps`, needs `work:read` and a server of this version) compares the declared write scopes of the active execution reservations of one tracker repository. It lists the pairs that can touch the same path and the reservations whose scope is unknown. It reads only and blocks nothing. It stops at a fixed amount of work and then counts the pairs it left out.
- A write scope pattern may name its repository: `REPO//path/**`. **Upgrade order:** older versions refuse `//` and read a stored prefixed scope as no declared scope, so upgrade the server and the consumers of proposal exports and effect bases before using a prefix. Scopes without a prefix keep their bytes and digests.
- `scripts/s4_shard_material.py` prepares auditctl shards at pinned commits for the historical import, and `scripts/s4_shard_compare.py` derives every row an import should have written and compares it with the database. For rehearsals: there is no live import command. See `docs/guides/s4-evidence-rehearsal.md`.

## 0.37.0

**Upgrade.** There is no migration: PostgreSQL stays at schema 38 (32 to 38 accepted) and SQLite at 26.

1. Back up the database.
2. Upgrade the server before the clients. Older clients refuse the new contract when they read or write it.
3. To use independent checks, give at least one principal that does not do the work the new authority `work.outcome.verify`. Nobody has it by default.

To roll back, reinstall 0.36.0; no restore is needed. But 0.36.0 does not enforce independent checks: a plain accept closes such items, and after a `revise` a worker can settle them alone. Settle, withdraw or reject them before you roll back, and do not run both versions side by side while such items are open.

**Catalog.** One new operation, `work.outcome.verify-v1`. No other operation changed.

- Work can require checks from someone other than its worker. A Release contract with `verification_profile: identity-separated` is accepted only after another principal has verified the exact report with `work.outcome.verify-v1` and cited evidence for each check. `reservation reserve --independent-check NAME` sets it. The default stays `checked`, where a worker's own report settles its work and the authority does not interpret the report's payload.
- The requirement stays for the life of the item: a `revise`, a weaker contract or a carryover does not remove it. Where every session signs in as one principal, such an item can only be rejected, withdrawn or superseded.
- Effect proposal exports and effect basis reads refuse a Release with this contract, because their published results cannot carry it. Do not combine the two yet.
- For such work, settlement is refused when a check is not covered (`verification-unsatisfied`), evidence is missing (`evidence-missing`), recorded evidence says a check failed (`evidence-contradicts-report`), or the verifier ever held a lease on the work (`independent-verifier-required`). Plain accepts are refused too.
- The event `lease.outcome-verified` records each verdict.
- SQLite authenticates nobody, so it refuses to write such a contract and to accept an item that has one.
- **Behaviour change:** items that still have an `identity-separated` contract from 0.9.0 can be leased again and need a verdict, also after a `revise`. Before, a plain accept closed them, and a `revise` dropped the requirement.

See `docs/reference/independent-checks.md`.

## 0.36.0

**Upgrade.** There is no migration: PostgreSQL stays at schema 38 (32 to 38 accepted) and SQLite at 26.

1. Back up the database.
2. Upgrade every service that uses it at the same time. Do not run 0.35.0 and 0.36.0 side by side: 0.35.0 ignores the expiry of an attempt authorization and would redeem an expired one.
3. Upgrade the server before the clients. `repo list` and the `command_authorization` check of `authority doctor` need a 0.36.0 server.

To roll back, reinstall 0.35.0; no restore is needed. But 0.35.0 redeems an expired authorization, and its `work.effect.attempt-get-v1` refuses to return an authorization that has an expiry. Redeem or seal those first, or restore the backup.

**Catalog.** One new operation, `work.read.repositories`. Six changed: `work.identity.current` and the five `work.effect.attempt-*` operations. A consumer that checks results against the 0.35.0 schemas refuses an authorization that has `expires_at`, also right after `attempt-open`; update such consumers with the server.

- `work.effect.accept-v1` refuses an acceptor with the issuer and subject of the proposer, under any epoch (`effect-self-acceptance-refused`, 409).
- `work.approval.record-v1` compares issuer and subject too, so a new epoch no longer allows approving one's own run (`self-approval-refused`, 403).
- Attempt authorizations expire. `work.effect.attempt-open-v1` takes an optional `ttl_seconds` (1 to 86400, default 86400; a longer one is refused) and returns `authorization.expires_at`, which the digest covers. A later redemption is `effect-attempt-expired` (409) and is recorded on the item; the authorization stays readable and sealable. Authorizations opened before 0.36.0 have no expiry and stay open-ended until redeemed, sealed or overtaken by a changed basis. No migration; an older owner on the same database ignores an expiry, so do not run both side by side.
- The event type `effect-attempt-redeem-expired` is reserved for that record.
- **Behaviour change:** in served mode, `sprintctl doctor` fails if the server does not accept the credential for this repository. Before, it reported that in `identity_error` and exited 0.
- `sprintctl doctor` tells served failures apart by finding and exit code: unreachable (3), not authenticated (4), revoked or expired (5), repository not covered (6), catalog incomplete (7). These replace `schema-unavailable` and `schema-version-mismatch` for served mode. The served checks take at most 20 seconds together.
- `sprintctl doctor` names a served failure by a fixed reason, the HTTP status and a known server code. It never repeats the response body or a client's exception text, and does not name another repository a server answered for. An identity answer without this repository or an actor is a failure.
- `authority doctor` reports retired records and still judges the stream they are in. Before, one retired record made the whole outbox `outbox-inspection-unavailable`.
- `authority doctor` checks whether the caller may run `work.lifecycle.arbitrate` and `work.batch.apply` (`command_authorization`). It needs a server that reports the caller's authorities; older servers leave it unknown, so the preflight fails.
- `work.identity.current` returns an optional `authorities` list, the caller's own. It needs no new grant.
- `authority rollover` works on filesystems without hard links, clears a complete copy that a killed rollover left, and prints the command that moves a differing archive aside. The doctor names leftover copies.
- A receipt with loose permissions is reported with the `chmod` that fixes it, instead of a traceback. `authority reconcile` names a damaged served record as a conflict only the server's operator can repair. A command the server decided whose local copy is damaged is now listed under `confirmed` with `local_damage`, and `--apply` settles it.
- Directories that authority and producer commands create are exactly `0700`, also under a setgid parent. Existing directories are not changed.
- `authority doctor --json` adds `streams`: a verdict for the current stream, every archive and every kept copy. The overall status follows the worst, so a lost or damaged archive now fails the preflight. Archived records that the server does not have are counted, not failed. An archived record that no longer matches its digests fails, unless the server has it or it was already damaged when the stream was closed. The guide describes the JSON.
- `authority doctor` tells apart why a served read failed (no answer, revoked or unknown credential, wrong repository, missing authority) and gives the next step for each. A refusal is now `fail` instead of `unknown`.
- `authority quarantine` and `authority rollover` no longer print a command to repeat a request the server may already have accepted.
- A copy that cannot be read completely is never removed by `authority rollover` or suggested for removal.
- A damaged local record is never sent. `authority sync` delivers what comes before it, names it (`damaged_event_ids`) and exits 1; before, every pass failed without naming it. `authority reconcile` reports the state `damaged` and gives `quarantine`, then `rollover`.
- `authority reconcile` lists observations that the server already has (`delivered_observations`), and `--apply` keeps that proof, so `quarantine` and `rollover` no longer list them or say to record them again. An observation the server holds with other content is listed under `conflicts` and does not refuse `--apply`.
- A refused authority or projection-reads config no longer repeats its version or its unknown field names.
- `item status` and `sprint status` record no new request while a damaged earlier request has no local receipt, because it could repeat one that the server already decided. Run `authority reconcile`.
- Add `result packet export`: one item's records, the joins they declare and what is missing or unknown, from the local or served backend, a customer work archive (`--archive`) or saved effect reads (`--effect`). Fields that sprintctl uses for a session id, replay key, correlation reference, claim token, host name, worktree, instance or process id are taken out and listed; the export is refused when a digest covers one. Free text, or a field under another name, can still hold such a value. Blockers in other repositories are counted, not listed. See `docs/guides/inspect-result-packets.md`.
- `result packet inspect` opens these packets. `--artifact` checks that the accept Decision that closed the item names a file's digest; `--require-closed` fails on a missing or unknown join.
- `sprintctl export` carries the result packet of each item that has a Release or Decision, and records the reason when it cannot. `sprintctl import` verifies every packet first, writes everything or nothing, and keeps each packet on the copied item as an `accepted-result-imported` event; `result packet export --imported` returns the newest one. Older exports still import.
- `sprintctl import` refuses a malformed file with a short message instead of a traceback. A refusal names the record's position, and repeats neither the given path nor a value from the file.
- Add `handoff --mode review --sprint-id N`: completed items with their decision, release, refs, decision notes and reported results, and what the records do not show. It writes nothing to the store, prints to stdout unless `--output` names a file, and works on the local and served backends. The default `handoff` is unchanged.
- `repo list` works again, in served mode, with `--json`: the repositories you are authorized to read, through the new operation `work.read.repositories`. The server must run this release first; it is not part of the `doctor` catalog check. A repository is listed once it holds a sprint.
- `SPRINTCTL_DEBUG=1` also shows each local SQL statement with its timing, never its bound values (not for project views, `export` and `import`), and on the served backend each operation's duration, status, request id and catalog revision, then the local outbox against the served cursor. That last line costs one extra read when an outbox exists.
- A served profile whose endpoint contains a user name or password, or any `@`, `?` or `#`, no longer loads, because the endpoint is shown in output. Use the credential reference of the profile instead.

## 0.35.0

**Upgrade order.** This release adds PostgreSQL schemas 36, 37 and 38.

1. Back up the database.
2. Upgrade every service and CLI that uses it. This release still runs on schemas 32 to 35.
3. If your deployment grants tables to the runtime role one by one, let it use the new `project_dep` table before you migrate, as the migration role: `ALTER DEFAULT PRIVILEGES IN SCHEMA <schema> GRANT SELECT, INSERT, UPDATE ON TABLES TO <runtime role>`. Without the grant, ready work and status changes fail with "permission denied for table project_dep", and `remote-schema check` does not notice.
4. Run `remote-schema migrate` with the migration role, then `remote-schema check` as the runtime role, and `next-work` through the upgraded service (served mode). Only `next-work` shows a missing grant.

Releases up to 0.34.0 refuse schema 36 and later, and there is no downgrade. To roll back, restore the backup and reinstall the earlier release. Work written after the backup is lost.

- Security: error messages could include part of a malformed connection string; upgrade. Affected releases: 0.2.21 to 0.34.0, in `remote-schema`, `migrate-to-remote`, `remote-backfill` and `db recover-from-remote`. A failed connection is now described by a fixed reason and the error type, never by the driver's text.
- Add PostgreSQL schema 36: private, append-only storage for imported historical evidence, written only by a dedicated importer role against an approved manifest. Imported records never count as decisions, execution facts or authority.
- The storage is installed only where a deployment provisions the `work_evidence` namespace and importer role. Other deployments run `remote-schema migrate` as before and need no new role. See `docs/reference/postgres-schema-compatibility.md`.
- Runtimes accept schemas 32–38. Releases up to 0.34.0 refuse schema 36, so upgrade every service that shares a database before migrating it.
- Evidence kind `historical-source/v1` and references starting `historical-material:` are reserved for the importer.
- Add `remote-schema migrate --target-version` to stage an older supported schema (35 or later).
- **Upgrade effect:** PostgreSQL schema 37 stores dependencies between repositories. A runtime without it refuses the schema, so upgrade every service before migrating.
- Items can depend on items of another repository in the project: `item dep add|list|remove --project` with `repo#id`, served by `work.project.dep.add-v1`, `list-v1` and `remove-v1` from schema 37. The waiting item leaves ready work and cannot be claimed, started or settled until the blocker is accepted or superseded. `next-work`, `item show`, `item dep list` and `item impact` name the blocker, or say that it is in a repository you cannot read.
- In the `work.public` reads, an item held only by another repository has `blocked: true` with an empty `blocked_by`.
- `item dep add` refuses a dependency that would close a cycle through another repository. Cycles inside one repository are accepted as before.
- `maintain carryover` copies dependencies on and from other repositories.
- Recovery, backfill and work archives report how many dependencies between repositories they leave out, and `--replace` is refused while an active one names an item of the repository.
- New maintenance capability receipts record `decided_at`, the exact database instant that decided admissibility. Earlier receipts have none and read as unknown; `created_at` stays the audit time. Served result contracts are unchanged.
- PostgreSQL schema 38 and SQLite schema 26 add the column. Runtimes record no instant below schema 38. To roll back, restore the backup taken before the migration. The maintenance catalog fingerprint changes at schema 38.
- `next-work`, with or without `--project` and `--explain`, states for each item whether the store holds a reason not to start it: `graph_ready`, `dispatch_admissible` (`false` or `"unknown"`, never `true`) and `reasons`. An item with neither a doc ref nor a `No doc:` decision is reported as `false`. Each reason lists the operations it `blocks`: a claim refused by active maintenance, a report awaiting its verifier or an unenforced verification profile is reported, and the item is `false` when every operation you may use is refused. See `docs/guides/project-scope.md`.
- Add dispatch holds: `event add --type dispatch-hold` sets or clears a gate that no dependency can express. The payload is checked, a clear names the hold it ends, and `maintain carryover` copies active holds. `next-work --explain`, `usage --context`, `handoff` and `session resume` now give one next action by one rule, and text output prints its reason. It skips held and refused items, and the new kind `document-ready-item` names an item that lacks only a document. Holds do not refuse reservations, leases or status changes.
- `next-work --project --explain` works in served mode. `work.project.next-work-explain` now returns each repository's explanation under `next_work` and project counts under `summary`. Upgrade the server first; no migration is needed.
- **Changed output:** an open item without a doc ref or a `No doc:` note is now suggested as `document-ready-item`, not `start-ready-item`. The served kind `triage-unreserved-active-item` is now `resume-unreserved-active-item`. `status` suggests a reservation only for the next action.
- `reservation reserve --write-scope PATTERN` records which repository paths the work expects to change, in the Release's acceptance contract. It is a declaration only: nothing is blocked, and a Release without one has an unknown scope. See `docs/reference/write-scope.md`.
- `reservation reserve --expected-revision` refuses the reservation if the item has changed since it was read.
- Releases without a write scope keep the same digest.
- `work.effect.export-proposal-v4` and `work.effect.basis-v2` carry a Release's declared write scope. The earlier versions are unchanged and refuse such a Release. **Upgrade order:** upgrade the server and every consumer of proposal exports or effect bases before declaring a scope on work that proposes effects.
- A `write_scope` stored by an older version that is not a valid scope reads as no declared scope, with a warning in text and JSON. It no longer blocks effect acceptance or the offline reserve journal. Stored bytes and digests are unchanged.
- Write scopes of active reservations are not compared yet.
- Remove the unreachable direct PostgreSQL client from the CLI. `SPRINTCTL_BACKEND=remote` and `remote` repository markers are still refused with the same migration guidance, and `remote-schema`, `migrate-to-remote`, `remote-backfill` and `db recover-from-remote` are unchanged.
- `sync` and `repo list`, which only that client could run, still exit 1 but no longer advise `SPRINTCTL_BACKEND=remote`. Use `authority sync` in served mode.
- A connection string in a setting or argument that expects something else, such as `SPRINTCTL_DB` or `--repo-id`, is refused by name and not repeated. Errors for a rejected backend, repository name, profile, threshold, timeout or mode name the setting and what it expects, without the value.
- **Changed output:** when a served command fails, a refusal keeps its code and message. Any other failure is reported as a fixed reason and the error type, for example `the server did not answer in time (ReadTimeout)`.
- `doctor` no longer shows `SPRINTCTL_REPO_ID` when the backend configuration is refused.
- Current documentation describes advisory reservations. The retired claim, heartbeat and proof instructions are gone.

## 0.34.0

- **Upgrade effect:** a dependency on a withdrawn or rejected item no longer counts as resolved. Open items that depend on one leave ready work, and can no longer be claimed, started or settled by an outcome report. This applies to existing data as soon as the server or local install is upgraded. To continue such an item, remove the dependency with the command the refusal prints. Accepted, superseded and legacy done blockers are unchanged.
- Add `item impact`: what depends on an item, what is stopped and by what, and which decisions declared a named assumption. Links and stops it could not determine are listed as unknown. See `docs/reference/objectives.md`.
- `maintain carryover` keeps dependencies on the copies, except those of finished dependents. Before, carrying a blocked item or its blocker to another sprint released it. Items carried earlier are not repaired.
- `item dep remove` writes a `dep-removed` event with the actor and the blocker's state; add `--actor` for direct backends.
- On PostgreSQL, superseding an item by its own blocker no longer deadlocks with a concurrent carryover of that blocker.
- Refusals name at most five blockers and count the rest.
- `item show` and `item dep list` show how a done blocker was closed.
- No migration or operation catalog change; PostgreSQL Work35 and runtime compatibility with schemas 32–35 are unchanged.

## 0.33.0

- `authority reconcile` lists retired records under `retired`, and `--apply` now settles current commands beside them instead of refusing. `conflicts` still names the record that stops a stream (`stream-blocked`); `stream_blockers` gives the next command.
- `authority quarantine` and `authority rollover` list every record they leave behind undelivered. With `--apply` they now require `--acknowledge-undelivered <digest>`, from the dry run, when one of those is valid.
- `authority rollover` archives a copy and starts the new stream in the live outbox under the producer lock, so a concurrent append is never lost. Pending native requests stay queued.
- `authority rollover` never replaces an existing archive, stops if an older sprintctl replaces the outbox while it runs, and reports a full disk without a traceback.
- `authority sync` delivers everything before a record that can never be sent, instead of failing the whole batch.
- `authority sync` and `authority reconcile` name an observation recorded as another actor (`foreign-actor`). `sync` sends the records before it and any the server has already moved past, lists it under `foreign_actor_event_ids` and exits 1.
- `item status` and `sprint status` name the record that blocks the stream and record no new request while it is known to be stuck. A `sprint status` retry sends the same request again.
- Reconcile no longer marks a request absent when it is admitted while the served ledger is being read.
- Upgrade every sprintctl that shares an outbox. An older `rollover` still renames the file without a lock.
- No migration or operation catalog change; PostgreSQL Work35 and runtime compatibility with schemas 32–35 are unchanged.

## 0.32.0

- Add revision-bound operator request deferral until a UTC deadline or a recorded blocker source change, with explicit clearing and replay-safe writes.
- Expose request attention through a separate read. Changed work, stale instructions, and later activity resurface for review without altering the existing request snapshot.
- Coordinate exclusive operator step starts across dependants with `work.request.steps-v1` and `work.request.progress-v2`. Both progress versions enforce ownership here. Use v2 to fail safely on older owners. Refreshes retain progress and uncertain steps require reconciliation.
- Keep PostgreSQL Work35 and runtime compatibility with schemas 32–35. No migration is required.

## 0.31.4

- Match operator-request catalog key validation to the owner parser and the generated TypeSpec contract.
- Report retired or unclassified records as reconciliation conflicts and exclude those records from replay.
- Add offline verification for immutable historical source material and typed index entries while preserving their existing provenance.
- Keep PostgreSQL Work35 and runtime compatibility with schemas 32–35.

## 0.31.3

- Retire the legacy ActionQ-backed local takeup sweep: old invocations fail closed without connecting to a provider or releasing any takeup.
- Preserve explicit reviewed local takeup release, historical records, and the served-mode refusal.
- No migration, operation catalog, or served schema compatibility change (Work35; runtime accepts 32–35).

## 0.31.2

- Allow hosted composition to bound the lifetime of transient PostgreSQL read-snapshot connections.
- Nested snapshots inherit the same scope; standalone stores retain the existing behavior.
- No migration, operation catalog, or schema compatibility changes (Work35; runtime accepts 32–35).

## 0.31.1

- Preserve typed owner rejections through PostgreSQL snapshot context managers.
- A repository without an active sprint returns the intended rejection instead of an internal handler error.
- No migration, operation catalog, or schema compatibility changes (Work35; runtime accepts 32–35).

## 0.31.0

- Added browser-administrator operations to export and restore repository work history.
- Restores assign destination task IDs, preserve dependencies, and retain source acceptance receipts separately from current workspace authority.
- Added PostgreSQL schema 35 for restore history. The runtime accepts schemas 32–35. Restore and restored history require schema 35.

## 0.30.0

- Added retry-safe task creation to the served API and CLI, with an option to require independent outcome review.
- Added a browser review queue and report-bound acceptance. Acceptance receipts remain readable after archival restore.
- Kept the existing PostgreSQL schema compatibility range (32–34).

## 0.29.0 — 2026-11-18

- Added `sprintctl status` (needs you / in flight / ready free vs reserved /
  `next:` commands; `--json` is `sprintctl.status/v1`). The root help is grouped
  by task with examples, bare `sprintctl` prints it (exit 0), a misspelled
  command suggests the right one, and `sprintctl usage` is generated from the
  command tree. `usage --context` and `next-work` mark reserved items, `usage --context`
  states real idle ages and prints the exact next command; empty results from
  a fallback database say so (`doctor` warns). Text `item list` defaults to
  open items of the active sprint with `--limit`/`--all`; `--json` stays
  unbounded and is compact off a TTY. `handoff` documents its file and event
  effects and gains `--dry-run`.
- Served operator-request reads now keep request headers, dependants and work
  revisions in one read-only snapshot while preserving caller transactions.

## 0.28.2 — 2026-11-09 (candidate)

The served extra now pins vuoro-client 0.1.8, which sends the invocation
request ID in `X-Request-ID` for workspace PAT correlation. The work schema
contract is unchanged: schema 34, accepting schemas 32–34.
The `gateway-test` extra intentionally stays on vuoro-service 0.1.104; it was
not re-qualified against 0.1.105 in this release.

## 0.28.1 — 2026-11-07 (candidate)

The private operator-request delivery and readback routes are default-off and
unmounted. They require independently authenticated Cloud service and gateway
identity before accessing owner state. Deployment and end-to-end acceptance
remain open.

## 0.27.0 — 2026-10-31 (candidate)

Schema 30 is a coordinated owner/runtime cutover. The requesting principal can
record an immutable, retry-safe assertion of receipt for affected work against
the current human-attested resolution, material packet and status token. The
owner selects active session routing metadata; this is not proof of session
delivery, consumption or wake. Status tokens do not detect status ABA or
description changes. Source verification and full OA-04 acceptance remain open.

- Add exact schema-30 receipt storage and read-only startup catalog checks;
  preserve the existing continuation-v1 response and request event revisions.
- Serialize receipt with request and work status updates, and deduplicate
  logical receipts across idempotency keys. A replay is a historical receipt.

## 0.25.0 — 2026-10-26 (candidate)

Schema 29 is a coordinated owner/runtime cutover. New work leases bind to the
full item revision and current Release observed at acquisition. Existing leases
are basis-unknown and cannot settle after the migration; concurrent item or
Release changes are refused before a terminal Decision is written.

### Added

- Exact schema-29 storage checks and deployment-only migration for revision- and
  Release-bound work leases. Runtime startup remains read-only.
- Database guards block unbound lease inserts from old runtimes and block lease
  settlement Decisions unless the current basis was checked under the item lock.

## 0.24.0 — 2026-10-25 (candidate)

Same PostgreSQL schema 28 as 0.23.0; no database migration is required.

### Added

- Session-note writes accept at most 16,384 Unicode characters. Predecessor
  context pages are limited to 200 entries per list and 1 MiB of compact
  UTF-8 JSON, with independent cursors that may advance on a short page when
  the byte budget is reached. A single historical row that cannot fit is
  refused explicitly without truncation or cursor advancement.

## 0.23.0 — 2026-10-24 (candidate)

Schema 28 is a coordinated owner/runtime cutover. This source candidate adds
durable operator-request packets, revisioned dependants and append-only request
events, including procedure progress, performed reports, human attestation,
decline and supersession. Reads and writes are scoped to the caller's
authenticated workspace and repository. Source verification, offline
reconciliation and continuation delivery remain follow-on work; this candidate
does not claim those flows are qualified.

### Added

- A separate `operator-request/v1` owner record family. It does not change work
  status, effect acceptance or agent inbox records.
- Catalog operations for publishing, reading, revising, listing, linking
  dependants and recording request outcomes, with request operations withheld
  from schema-27 owners.
- Typed Python client transport methods and TypeSpec request models.

## 0.22.0 — 2026-10-20

Same schema 27 as 0.21.0: no owner migration. All existing operation
descriptors remain byte-for-byte unchanged.

### Added

- Exact immutable evidence reads by run and chain sequence, with the full
  repository/principal/workspace/client/grant binding (`work.evidence.entry-v1`).
- Bounded item-linked parking history (`work.lease.parking-context-v1`),
  publishing only digest-validated denial scalars and declared models for the
  cited parked report and successor lease. Private predecessor evidence
  chains remain inaccessible to successors. No model choice or automatic
  release is introduced (agentops#2826, prerequisite for E4 #2472).
- PostgreSQL privacy, nonmutation and optional real Vuoro edge composition
  tests, including older citations and reclaim replay after later appends.

## 0.21.0 — 2026-10-20

Same schema 27 as 0.20.0: no owner migration.

### Fixed

- Served clients complete the Vuoro handshake before invoking an authenticated
  operation; 0.20.0 went straight from catalog to invoke.
- SQLite refused reserve, item-status and sprint mutations keep the caller's
  open transaction; reservation lifecycle, stale sweeps, stale-item blocking,
  carryover and backlog seeding each commit atomically with their events.
- Approval expiry compares UTC instants; maintenance prepare checks expiry
  after taking the writer lock; fresh retirement decisions require a reason.
- Graph-ready dispatch admissibility stays unknown instead of inferred;
  scoped reservation recommendations are executable commands.
- Repository reads are classified for bounded connection recovery.
- Existing served maintenance checks are exposed through the CLI; agent
  protocol status commands are labelled by backend; note results are JSON for
  served coordination.

### Added

- Opt-in local CLI debug summaries.
- Offline inspection of bounded owner-read result packets (new `inspection`
  extra) and of authority producer preflight evidence.
- Effect explanation reports the exact acceptance facts without inventing
  outcome proof.
- Bounded resume briefing and diagnosis of resume context gaps; served
  handoffs are built from one read snapshot.
- Served sprints are classified with scoped state-basis CAS.
- Passive bounded reader-event capture for qualification preparation
  (`scripts/collect_reader_events.py`, source checkout only).

### Changed

- Reservation admission and release, Decision writing, item and sprint status,
  sprint close, ready-item projection, unmet-obligation reporting, Release
  policy and dependency admission guards share one core across the SQLite and
  PostgreSQL drivers.

## 0.20.0 — 2026-10-17

Requires an explicit PostgreSQL owner migration to schema 27. Previous
schema-25 runtimes cannot serve the upgraded store.

### Added

- Run-scoped delegated credentials: owner-held SHA-256 bearer records, a closed
  operation allowlist, bounded expiry and explicit/settlement revocation.
  Delegated reads and writes recheck the live record in the owner transaction.
- Protected exact-CWD `.vuoro/profile.json` discovery lets launched sessions
  use their run credential without receiving the host inbox credential.

- `work.run.resolve-v2`: resolve-v1's binding, under the same binding rule,
  plus `issued_at` (the owner's `run.created_at`), `superseded_by_run_id`
  (a successor: the lowest `run_id` among runs registered with this run as
  `predecessor_run_id`, else null) and `state` (`active` or `superseded`; a run has no recorded close,
  so there is no `closed`). Consumers gate on `state`, never pin
  `superseded_by_run_id` (it can change as lower-id successors register).
  Superseding is workspace-wide (`work:evidence` + `work:read`) and
  permanent: any workspace agent can void another's run and its approval, an
  accepted denial-of-service trade-off among trusted agents. resolve-v1 is unchanged: its catalog descriptor
  is byte-frozen, so the new fields are a new version.
- Structured approvals: `work.approval.record-v1` records an immutable
  approval of a `transition` for a `run_id` until `expires_at` (at most 7
  days), as the authenticated approver, under the new `work:approve`
  authority (minting it is operator identity-registry policy, not
  code-enforced in vuoro's static-bearer registry; Vuoro Cloud's OAuth scope
  map and PAT allowlist exclude it); `work.approval.get-v1` (`work:read`) reads one
  by `approval_id` with the owner's `evaluated_at` and `expired`. A principal
  cannot approve its own run (`self-approval-refused`). Approvals are not
  consumed: the consumer must record each use itself. Rationales are
  readable by every `work:read` holder in the workspace. PostgreSQL only;
  standalone SQLite refuses them with `unsupported-backend`.
- PostgreSQL schema 26 (`_apply_schema_version_26`,
  `sprintctl/approval_schema.py`) adds the append-only `work_approval`
  table, makes `run_predecessor` append-only (supersession is permanent; a
  successor run can no longer be deleted) and makes a run's binding columns
  and `created_at` immutable. Successor registration and approval recording
  serialize on a `FOR NO KEY UPDATE` lock of the run. The compatibility handshake publishes `approval_storage` with an
  exact catalog fingerprint. The runtime admits exactly schema 26, so the
  next release is a coordinated cutover.

### Changed

- `work.effect.export-proposal-v3` admits schema 24, 25 or 26.
- Integration-test cleanup (`pg_testing`) and the archival-result closure
  know `work_approval`; an archival closure refuses a run with approvals.

## 0.19.0

### Added

- Agent directory and durable inbox, store side of vuoro contract
  `agent-directory-and-inbox` v1 (with the vuoro#219 `launch-ambiguous`
  amendment). Ten served operations: `work.agent.register-v1`,
  `observe-v1`, `retire-v1`, `list-v1` and `describe-v1`, and
  `work.message.send-v1`, `read-v1`, `status-v1`, `receipt-v1` and
  `cancel-v1`. They run on PostgreSQL only; standalone SQLite refuses them
  with `unsupported-backend`. See `docs/reference/agent-inbox.md`.
- PostgreSQL schema 25 (`_apply_schema_version_25`,
  `sprintctl/agent_inbox_schema.py`) adds instances, declaration revisions,
  observations, the per-repository `inbox_seq` counter row, messages and
  append-only receipts. The compatibility handshake now publishes
  `agent_inbox_storage` with an exact catalog fingerprint. The runtime
  admits exactly schema 25.
- CLI: `sprintctl agent register|observe|retire|list|describe`,
  `sprintctl message send|read|status|receipt|cancel`,
  `sprintctl run context --run-id` (`work.run.predecessor-context-v1`) and
  `sprintctl run note --run-id --note --idempotency-key`
  (`work.session-note.write-v1`). They read and print JSON, need served mode,
  and add the `agent-inbox/v1` capability.
- Test support: `sprintctl.pg_testing.freeze_inbox_clock`,
  `shift_inbox_clock` and `release_inbox_clock` control the owner's clock for
  one session. They take effect only after one of the first two switches on a
  process-local flag, and only on a database commented as disposable. A
  session setting alone is ignored.

### Changed

- `work.effect.export-proposal-v3` now admits schema 24 or 25 instead of
  exactly schema 24.
