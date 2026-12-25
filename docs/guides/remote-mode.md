# Shared-work and legacy PostgreSQL recovery

`SPRINTCTL_BACKEND=remote` is retired. Normal Sprintctl client resolution
accepts only these modes:

| Mode | Use |
| --- | --- |
| `local` (ordinary default) | A repository-local SQLite database. |
| `served` | Shared work through the Vuoro service catalog. |

A stale `SPRINTCTL_BACKEND=remote` or `.sprintctl/backend.json` marker with
`"backend": "remote"` fails before Sprintctl imports `psycopg` or opens
PostgreSQL. `SPRINTCTL_URL` **on its own does not select a backend**. A resolved local
client ignores it; a served client refuses it. The stable failure message
names the migration path; it is intentionally a circuit breaker rather than a
best-effort fallback.

## Shared work: use served mode

Install `sprintctl[served]` with Python 3.12 or newer. Use a validated Vuoro
profile and no PostgreSQL URL:

```sh
export SPRINTCTL_BACKEND=served
export SPRINTCTL_VUORO_PROFILE=/path/to/vuoro-profile.json
unset SPRINTCTL_URL
sprintctl usage --context --json
```

An explicit profile takes precedence over a protected adapter handoff. Without
an explicit backend or profile, a served marker can select served mode only
when the exact worktree has a valid protected delegated handoff. An invalid
handoff refuses resolution; it does not authorize a local fallback. A marker
alone does not select served mode. See the
[delegated workspace contract](../reference/vuoro-work-adapter.md).

`SPRINTCTL_BACKEND=served` combined with `SPRINTCTL_URL` is refused. The
repository marker must likewise name `served` and retain its immutable
`repo_id`. `sprintctl doctor` validates the profile and catalog using the
served client, and proves that the credential is accepted for this repository;
its exit code says which of these failed (see the
[README](../../README.md)). It does not probe a legacy database. A server catalog gap fails
as `served-operation-unavailable` rather than falling back to PostgreSQL.

For exact repository selection, current coordinator operations and the
remaining project workflow gaps, see [served coordination](served-coordination.md).

## Local recovery

For a standalone local database, work from a separate directory with no served
or remote repository marker in its ancestry, or from an established local
repository. Set local mode explicitly and select the intended SQLite file:

```sh
cd /path/to/marker-free-recovery-directory
export SPRINTCTL_BACKEND=local
unset SPRINTCTL_URL SPRINTCTL_VUORO_PROFILE
export SPRINTCTL_DB=/path/to/recovery.db
sprintctl doctor
```

`SPRINTCTL_DB` selects the SQLite file; it does not override backend selection
or a repository marker. Unsetting the backend inside a protected delegated
worktree can select served mode, while selecting local mode in a served
repository is refused. Do not edit the shared marker to force recovery.

Do not change a repository marker to `served` until the matching profile,
backfill/cutover evidence, and operator approval exist. A marker is a
repository identity contract, not a shortcut around those prerequisites.

## Command availability and current work

A command appearing in `--help` does not establish that its served operation is
available or authorized. `maintain check [--sprint-id N] [--json]` invokes the
existing read-only `work.maintain.check` operation. With no active sprint it
returns an empty diagnostic; an unknown explicit sprint remains an error. Its
thresholds come from server policy; `--threshold` is local-only.

The CLI routes `maintain sweep`, `maintain carryover`, `sprint backlog-seed` and
`render` as unavailable in served mode. They
fail with `served-operation-unavailable`; do not switch a shared checkout to a
local database to work around that refusal.

For local work, `maintain check --sprint-id N --json` is read-only. It has no
`--fix` option. `maintain sweep --sprint-id N` mutates stale item status and can
also close sprints when `--auto-close` is explicitly supplied. It also interrupts
eligible stale reservations across the selected database: that reservation sweep
has no sprint filter. Run it only when those changes are intended. A local `render` is a derived snapshot of the selected
local authority, never a substitute for a shared served snapshot.

Advisory reservations record coordination, not permission.
Served item and sprint status commands carry their immutable basis through the
owner lifecycle operation; omit `--expected-revision` and `--actor` overrides.
Direct local status commands instead require the current `status_revision`
through `--expected-revision`. Hosted protected work claims and their heartbeats
are a separate protocol, not a prerequisite for ordinary CLI reservations or
status changes. See [reservation discipline](../advanced/reservation-discipline.md).

## Explicit legacy administration only

The following named operator utilities may still use a direct PostgreSQL URL
because they are migration, schema-owner, or point-in-time recovery tools, not
normal work clients:

- `sprintctl remote-schema check|migrate|stage-maintenance-bridge`
- `sprintctl migrate-to-remote`
- `sprintctl remote-backfill`
- `SPRINTCTL_BACKEND=remote sprintctl db recover-from-remote --output recovery.db --verify`

Supply the connection string in the environment, not as an argument. While a
command runs, its arguments show in the process list, and with them a password
in `--url` or `--source-url`. Both options still work.

| Connection | Variable | Option |
| --- | --- | --- |
| PostgreSQL authority, or the destination of a copy | `SPRINTCTL_URL` | `--url` |
| Source of `remote-backfill` | `SPRINTCTL_SOURCE_URL` | `--source-url` |

Set the variable for one command, from a secret that is already in a shell
variable:

```bash
SPRINTCTL_URL="$DATABASE_URL" sprintctl remote-schema check
```

Served mode refuses these commands. Where `SPRINTCTL_BACKEND=served` is set, put
`SPRINTCTL_BACKEND=` in front of the command as well.

`env SPRINTCTL_URL="$DATABASE_URL" sprintctl ...` does not help: the value is
then an argument of `env`. The same holds for `sudo` and other programs that
take `NAME=value` arguments. A password typed on the command line also ends up
in the shell history.

### Add older history to a repository that is in use

`remote-backfill` copies a repository into a database that has none of its rows.
If the repository moved without its history and has been used since, add
`--append`. Back up the destination first. Set `SPRINTCTL_SOURCE_URL` and
`SPRINTCTL_URL` as above, then:

```bash
sprintctl remote-backfill --repo-id NAME --append --dry-run   # counts per kind, writes nothing
sprintctl remote-backfill --repo-id NAME --append --yes       # prints the import id
sprintctl remote-backfill --repo-id NAME --verify-append IMPORT_ID
sprintctl remote-backfill --repo-id NAME --undo-append IMPORT_ID   # the way back
```

- Rows get new ids and keep their dates. Sprints and items keep their UUIDs. An
  event on each item gives its old number.
- Id fields in an event payload get the new id. These are fields named
  `item_id`, `sprint_id`, `track_id`, `event_id`, `ref_id`, `dep_id`, `claim_id`,
  `decision_id`, `reservation_id` or `release_id`, also with a prefix, as in
  `matched_takeup_event_id`, or as a list, as in `item_ids`. If a field names
  nothing in the copy, it is cleared, because another row may have that number
  here. Fields that name another repository are kept. Other fields and numbers
  in text are not rewritten.
- Payloads of a few event types are stored in today's form, for example with
  default fields. The receipt event keeps the original of every payload that
  changed, and the output counts them.
- The append is one transaction and compares every stored row with its source
  before it commits. Other sessions can keep working.
- An event payload that cannot be read exactly, such as a number with too many
  digits, is refused before anything is written.
- A repeat with the same source writes nothing. If the source has changed since,
  or only part of it is there, the command refuses.
- `not copied` lists the source tables that have rows but are not part of a copy.
  Claims go to the read-only claim history. Claim tokens are never copied, also
  not from event payloads.
- If no single place reaches both databases, write the source to a file with
  `--export-file PATH` and pass it as `--source-file PATH` to the append and the
  check. The file holds record contents, without claim tokens. It is readable
  only by its owner; keep it out of version control and delete it afterwards.
- The check compares by UUID and content. It also names appended rows that were
  changed on purpose afterwards, so run it directly after the append.
- The undo deletes only what the append added. It refuses if an appended sprint
  or item has changed, anything was added to one, or another record names one in
  one of these id fields; it does not search other fields or text. Close
  unwanted items with a reason instead. It also refuses if the append brought
  decisions or releases, which are append-only; `--dry-run` says so beforehand.
- While the undo runs, nothing else can write. It never waits for a lock: if
  another session or autovacuum is in the way, it tries again for 5 seconds and
  then stops without a change.

Treat these as explicitly authorized operational procedures. They are not a
supported way to resume work, read work state, or mutate shared sprint state.
`db recover-from-remote` is read-only against PostgreSQL and writes a new local
SQLite authority. Active reservations are recorded there as `interrupted`, one
recovery record says where the data came from, and sessions must reserve again.

## Operator checklist

- [ ] Shared sessions use `SPRINTCTL_BACKEND=served` and a validated profile.
- [ ] `SPRINTCTL_URL` is absent from normal developer and agent environments.
- [ ] Legacy `remote` markers are changed only under a documented, approved
  served cutover.
- [ ] Direct PostgreSQL credentials are supplied only to a named owner or
  recovery operation, never to normal Sprintctl dispatch.

## Related

- [Vuoro served-authority alignment](../plans/vuoro-served-authority-alignment.md)
- [#1164 gate-evidence ledger](../plans/1164-gate-evidence-ledger.md)
- [Reservation discipline](../advanced/reservation-discipline.md)
