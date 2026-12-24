# Remote authority commands

The authority-command journal is the opt-in migration path from direct backend
mutations to the outbox model in `adr-outbox-sync-model`. It covers item
transition and completion; sprint activation and close; and work decisions
(`decision.record`).

Completion is a decision. `item.done`, and `item.transition` to `done`, record
an `accept` decision and bind the item to it in the same transaction, so
outboxes written by older clients still apply. `decision.record` records any
kind (`accept`, `reject`, `withdraw`, `supersede`, `revise`) with its
rationale and evidence digests; `supersede` names the superseding item by
`superseded_by_aggregate_uuid`. A decision binds the item's current Release
unless it names a `release_digest`, which must be a release of that item (see
`docs/protocols/reservation-model.md`). The former capability-receipt commands are
retired and every `capability-receipt*` type is refused.

The path defaults to `off`. Existing item and sprint commands
continue to use their current backend implementation. Enabling this path does
not silently intercept those commands; operators invoke the explicit
`sprintctl authority` surface while rollout evidence is gathered.

## Modes

```sh
sprintctl authority status --json
sprintctl authority mode --set shadow
sprintctl authority mode --set enforce
```

| Mode | Generic `authority submit` | Authority mutation |
|---|---:|---:|
| `off` | no | only through the normal local or served commands |
| `shadow` | appends a local pending record | never from that record |
| `enforce` | retired; no direct PostgreSQL submission | through the corresponding served work command |

`authority submit` while the rollout mode is `enforce` no longer opens a direct
PostgreSQL arbitration path. It fails before opening a normal backend store. Use the
corresponding served lifecycle or work command; `authority sync` in a
served environment retries an already-recorded request. `shadow` remains useful
for inspecting command shapes, but a shadow request is pending evidence, not a
successful transition.

## Shadow submit commands

Every **shadow** submission records a strict command envelope in
`.sprintctl/authority-command-outbox.db`. Secret material is forbidden in the
envelope: `contracts.py` rejects it by field name, and no command payload
contract accepts a proof or a proof reference.

```sh
# Item 42: pending -> active
sprintctl authority submit \
  --type item.transition \
  --aggregate-id 42 \
  --payload '{"to_status":"active"}' \
  --actor operator \
  --json

# Sprint 7: active -> closed, including its close-boundary event
sprintctl authority submit \
  --type sprint.close \
  --aggregate-id 7 \
  --actor operator \
  --json
```

The CLI reads the current local aggregate revision unless `--basis-revision`
is given. Shadow submissions do not mutate shared authority. The served
authority validates the command basis, transitions, and decisions
when a corresponding served command is invoked or an already-recorded request
is retried through served `authority sync`.

## Authority preflight

With an existing validated served profile, inspect the producer before work:

```sh
sprintctl authority doctor --served --check-permissions --check-sequence --json
```

The diagnostic reports each selected check as `pass`, `fail` or `unknown`.
It checks terminal-directory ownership and exact `0700` mode, a single local
stream with contiguous sequences, current-stream quarantine/rollover evidence,
and the served cursor plus immutable committed record content. Missing cursors,
missing history, unavailable reads, concurrent changes and inspection limits
remain unknown; a matching next sequence alone cannot establish alignment.
The existing producer and ingestion fingerprint domains remain distinct: the
comparison reuses the owner's canonical portable-record validator.

The default path reads only: it never initializes or migrates an outbox,
allocates a sequence, replays a command or writes a recovery receipt. SQLite
may use WAL/SHM reader bookkeeping while its data transaction is read-only.
Inspection covers at most 10,000 local records/receipts and 10,000 served rows,
with 1 MiB per record/receipt and 64 MiB cumulative text/record/receipt budgets.
Incomplete history is unknown, never inferred empty. No diagnostic changes
directory modes. The strict mode check can flag inherited `02700` even where
the retained runtime explicitly tolerates that otherwise-private directory.
Retired claim-recovery and authority-credential directories are not recreated.

Records of a retired type stay in an old outbox for good. The doctor lists them
(`retired_records`) and compares them like any other record. One that the server
has not admitted can never be sent, so the check fails with
`retired-record-blocks-stream` and names it. Text output and `next_command` in
JSON say what to run next.

`command_authorization` answers whether this identity may call
`work.lifecycle.arbitrate` and `work.batch.apply`. The server reports the
caller's own authorities in `work.identity.current`, and the doctor compares them
with the `required_authority` the catalog gives for each operation. That is the
same comparison the service makes when it admits a call. Nothing is sent to
either operation. A server that does not report authorities, or a delegated run
credential, leaves the check `unknown`, which fails the preflight. A command can
still be refused on its own merits, such as a stale basis revision.

`rollover_leftovers` names a hidden working copy that a killed rollover left. If
it was read completely and holds nothing that is not kept elsewhere, the next
command removes it. Otherwise it may be the only copy: the command gives it a
visible name or, if it cannot be read completely, moves it to
`.sprintctl/set-aside/`. Do not run any of these while a rollover is running.

`streams` gives a verdict for the current stream and for every closed one: each
archive, and each other copy that rollover or an operator kept. The overall
status follows the worst. A closed stream passes while its file is complete.
Records that the server does not have are counted (`not_on_server_count`) and do
not fail it. The count does not say why they were left: an archive made before
rollover asked for an acknowledgement can hold records that nobody was shown.
A file that is missing or cannot be read completely fails. So does a record that
no longer matches the digests it was stored with, unless the server has it or it
was already damaged when rollover closed the stream. Restore the file from a backup, or set it aside
with the command shown; the doctor does not look in `.sprintctl/set-aside/`.

A served read that fails says why. No answer (`server-unreachable`) stays
`unknown`. A refusal fails: `credential-revoked`, `credential-not-accepted`,
`credential-file-unusable`, `repository-not-authorized` or
`read-authority-missing`. The report never quotes the error message.

### JSON report

`--json` prints one object. Fields can be added; ignore the ones you do not know.

| Field | Content |
|---|---|
| `repo_id` | The repository that was checked |
| `status` | `pass`, `fail` or `unknown`: the worst of `checks` |
| `checks` | One object per check, by name |
| `streams` | One object per stream file; empty without `--check-sequence` |
| `operations_exercised` | Served operations that answered |
| `authorizes_command_submission` | Always `false` |
| `scope`, `write_probe_scope`, `retired_paths` | Fixed notes |

Every check and stream has `status` and `reason`, a stable code. Either can have
`next_step` (text), `next_command` (a shell command), and `http_status` with
`server_code` for a refused read. The checks are `authenticated_identity`,
`command_authorization`, `write_probe`; `terminal_permissions` with
`--check-permissions`; and `local_sequence`, `rollover_leftovers`,
`stream_quarantine`, `server_sequence`, `archived_streams` with
`--check-sequence`. Without either option both groups run.

| Stream field | Content |
|---|---|
| `role` | `current`, `archive` or `kept-copy` |
| `path`, `stream_id` | The file and its stream; `stream_id` is `null` if the live outbox has none |
| `record_count`, `not_on_server_count` | Closed streams, when they could be determined |
| `damaged_sequences` | Closed streams: records that do not match their digests, at most 100 |

An authenticated read does not prove write access. Without an explicit probe,
`write_probe` remains unknown and the command exits 1. To record ordinary
activity on an existing active reservation in the current session, explicitly
select its ID:

```sh
sprintctl authority doctor --served --write-probe-reservation-id "$MY_RESERVATION_ID" --json
```

The probe runs only after clean selected checks (`command_authorization` is not
one of them, because a touch needs neither operation) and compares the authenticated
actor and current session with the reservation before and after touching it.
These are advisory metadata checks: reassignment can race the touch, and a
lost response leaves its activity outcome unknown. The command never retries
the write automatically or creates test work. A pass records only the specific
operations actually exercised; it does not prove authorization for another
operation or make the reservation a permission token.

Exit 0 requires every selected check, including the explicit probe, to pass;
failures and unknowns exit 1 after producing the report. This is an operator
aid, not a migration/cutover gate or a replacement for backup and owner
authorization checks. It introduces no served operation or grant.

## Lost responses and retry

The producer log is immutable, so a lost response is always safe to retry with
the *same* durable request: re-running `authority submit` with the original
`--event-id` reuses the recorded envelope instead of minting a new one, and the
served side keys idempotency off that `event_id`.

```sh
sprintctl authority sync --json
```

`sync` sends every outbox record that has no terminal decision receipt, in
order. A conclusively accepted or rejected command gets a local receipt under
`.sprintctl/authority-terminal-decisions/` (mode `0700`, each file `0600`,
validated before use) so later passes skip it; an unknown transport outcome
writes no receipt and stays replayable. Local direct-PostgreSQL `sync` is
retired.

Authority commands the served batch operation does not support
(`decision.record`, which served clients record directly through
`work.decision.record` / `sprintctl item decide`, or a retired type left in an
old outbox) are the one exception: `sync` reports them under
`unsupported_command_event_ids` rather than failing the chunk that contains
them.

Transient proof sidecars under `.sprintctl/authority-credentials/` are retired
along with claim arbitration. No command payload contract accepts proof
material, so no record can stall a sync pass waiting for one.

## Served-authoritative recovery

When a served stream has historical local records that cannot be replayed,
audit it before making any local recovery change:

```sh
sprintctl authority reconcile --json
sprintctl authority reconcile --apply --json
```

`reconcile` reads the served record and decision ledgers and treats them as
authoritative. `--apply` is refused while a command conflicts with the ledger. It writes local
receipts only: matching served decisions settle their local producer records;
an older local sequence that is absent below the served stream high-water is
recorded as `absent-from-served-ledger` and is never replayed. It does not
rewrite a local outbox, advance or rewind a served cursor, or invent a served
decision. Preserve the JSON audit output with the incident record.

Local commands of a retired type (such as `claim.renew`) are listed under
`retired`, with their position relative to the served high-water. They are never
sent or settled. Up to 0.32.0, `--apply` wrote nothing while one was present.
Now it settles the current commands and leaves the retired ones alone. A type that was never valid still refuses it
(`local-event-type-unclassified`).

`stream_blockers` names, for each stream, the record the served cursor needs
next, and the commands to run (`next_commands`). If a record there can never be
sent, `blocked` is true and `conflicts` holds a `stream-blocked` entry, so empty
`conflicts` still means the stream can advance. That entry alone does not refuse
`--apply`.

### Closing a stream that cannot advance

```sh
sprintctl authority quarantine --stream-id <uuid> --reason '<why>'
sprintctl authority rollover --reason '<why>'
```

Each command first shows what it would do and prints the exact command that
applies it. Closing a stream also leaves behind the valid records queued after
the stuck one. `reconcile` and both commands list each of them (`undelivered` in
JSON) with its sequence, type, target, age and how to reissue it.

If a listed record is valid, `--apply` needs `--acknowledge-undelivered <digest>`.
The dry run prints the digest (`acknowledgement` in JSON), and it covers exactly
the rows shown. It is checked while the producer lock is held, so nothing is
written if a record was added since.

Quarantine and rollover never contact the server, so they cannot tell whether a
request without a local receipt was accepted. Look for its event ID under
`confirmed` in `reconcile --json` before closing the stream, and do not reissue
it if it is there. Observations have no receipts. `reconcile` lists those that the
server has under `delivered_observations`, and `--apply` records that in
`.sprintctl/authority-observations.<stream>.delivered.json`, so that quarantine
and rollover no longer list them. An observation that the server holds with other
content is listed under `conflicts`; it does not refuse `--apply`.

Rollover copies the whole outbox to
`.sprintctl/authority-command-outbox.<stream>.quarantined.db`, then starts a new
stream in the live file. A producer that was waiting appends to the new stream.
An existing archive is never replaced: an identical one from an interrupted run is
kept, and a different one stops rollover. Rollover also stops if another process,
such as sprintctl 0.32.0 or older, replaces the live file while it runs.
A filesystem without hard links is supported. A rollover killed there can leave an
incomplete archive; the next run stops and prints the command that moves it aside.
Pending native evidence, reserve and proposal requests are not part of the
stream and stay queued.

`reconcile` also lists observations below the served cursor that its ledger does
not hold (`observations_missing_from_served_ledger`).

`sync` never sends a batch across a record that cannot be sent. If that record
blocks the stream, `sync` delivers everything before it, names it and exits 1.
The server also refuses an observation recorded as another actor
(`event observation add --actor`). `sync` sends the records around it, and
`reconcile` names it (`foreign-actor`) if it blocks the stream.

`item status` and `sprint status` record no new request while the stream is known
to be stuck. The error names the blocking sequence and the next command. If the
served cursor cannot be read, they say so and send the request; a retry sends the
same request again.

The producer outbox fingerprint and served ingestion fingerprint are distinct
integrity domains. Compare canonical record content through `reconcile`, not
their separately stored `record_sha256` columns.

A record can be damaged: a field is not valid, or the record does not match its
digests. A damaged record is never sent. `sync` sends what comes before it, names
it (`damaged_event_ids`) and exits 1. While a damaged request has no local receipt,
`item status` and `sprint status` record no new request, because it could repeat one
that the server already decided. The digests do not cover a record's event id,
sequence and `created_at`, so a change to those is not detected as damage. Run
`reconcile`:

- If the server decided the command, it is under `confirmed` with `local_damage`.
  Do not issue it again: run `reconcile --apply`, then `rollover`.
- If the server never received it, it blocks the stream with the state `damaged`.
  Run the `next_commands`: `quarantine`, then `rollover`. Then issue the request
  again if it is still wanted. The archive keeps the damaged copy, and the doctor
  counts it without failing.

If the server's copy is damaged, the conflict
is `served-record-invalid`. Only the server's operator can repair that, and the
doctor says the same.

`quarantine` and `rollover` do not ask the server. For a request that it may have
accepted they say how to check, and print no command that would repeat it.

Every command that reads receipts refuses a receipt that is not `0600`, or a
receipt directory open to others, and prints the `chmod` that fixes it. Check the
content first: another account may have changed it.

## Served decision evidence and atomicity

The served authority admits the command request, applies or rejects the
semantic effect, appends its decision, and records its request/decision binding
atomically. An infrastructure failure rolls all of those writes back. Semantic
rejection rolls back only the attempted effect and commits the request plus
rejection decision.

The local decision cache has an independent sparse watermark because command
requests, observations, and decisions share the server ingest sequence. The
cache is evidence and offline context; it never authorizes a transition.

## Rollback

```sh
sprintctl authority mode --set off
```

Rollback stops new authority-journal submissions immediately and leaves the
retained backend commands unchanged. Keep the outbox, the projection, and the
terminal-decision receipts until every pending request has an operator
disposition. Turning the mode off does not erase history or revoke an already
accepted decision.

This tract deliberately does not switch normal reads to the cached projection
or remove the retained direct backend. Those cutovers require their own parity
and rollout gates.
