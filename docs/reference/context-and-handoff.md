# Context and Handoff Contracts

This document defines the public read contracts that matter most for resuming
work safely.

## `usage --context --json`

`usage --context --json` is the primary live resume contract.

Contract version: `1`

Top-level shape:

```json
{
  "contract_version": "1",
  "sprint": {},
  "summary": {},
  "active_reservations": [],
  "active_unreserved_items": [],
  "conflicts": [],
  "ready_items": [],
  "blocked_items": [],
  "stale_items": [],
  "recent_decisions": [],
  "next_action": {}
}
```

Field intent:

- `sprint`: sprint identity and goal
- `summary`: counts for total, done, active, pending, blocked, stale, ready, waiting-on-dependencies, active-reservations, and active-unreserved items
- `active_reservations`: visible active reservation state (no secrets)
- `active_unreserved_items`: active items with no live reservation, usually indicating interrupted work that needs resume, reassignment, or status triage
- `conflicts`: reservation, unreserved-active-work, dependency, blocked-work, stale-work,
  or reason-coded truth findings (overdue/all-done sprint and unlinked
  code-evidence drift) that should change operator behavior
- `ready_items`: pending items with no unresolved blockers
- `blocked_items`: items in explicit `blocked` status
- `stale_items`: items that are drifting based on configured thresholds
- `recent_decisions`: bounded decision/history slice for fast reconstruction
- `next_action`: one concise recommendation explaining what matters now

Text output mirrors the same section order so human and agent paths stay aligned.

`maintain check --json` exposes the source diagnostics in `findings[]`. Each
finding has a stable `reason_code`: `active-sprint-overdue`,
`active-sprint-all-items-done`, `active-item-without-live-reservation`, or
`code-evidence-without-item-link`. The check is read-only: these findings do
not close sprints, transition items, or discard unlinked evidence. Context
surfaces mirror them through `conflicts[]` without changing the frozen
top-level contract.

## `next-work --explain`

`next-work --explain` enriches readiness output with exclusion reasons,
conflicts, and a next-step recommendation. In served mode it invokes the
single `work.read.next-work-explain` catalog aggregate; the client only
renders that response and never reads a local store. With `--project` it invokes
`work.project.next-work-explain`. Each ready and waiting item also carries
`graph_ready`, `dispatch_admissible` and `reasons`; see
[what is known against each item](../guides/project-scope.md#what-is-known-against-each-item).

- text mode (`next-work --explain`) renders a human-readable summary
- JSON mode (`next-work --json --explain`) emits the full typed contract below

Contract version: `1`

Top-level shape:

```json
{
  "contract_version": "1",
  "sprint": {},
  "summary": {},
  "ready_items": [],
  "dependency_waiting_items": [],
  "active_reservations": [],
  "active_unreserved_items": [],
  "conflicts": [],
  "next_action": {},
  "recommended_commands": [],
  "recommended_command_bundle": {},
  "projection": {}
}
```

Field intent:

- `summary.pending_total`: `ready + waiting_on_dependencies`
- `ready_items`: pending items with no unresolved blockers, each with `reason_code=ready-unblocked` and its `refs` array
- `dependency_waiting_items`: pending items excluded from ready output due to unresolved blockers, each with `reason_code=waiting-on-dependencies`
- `active_reservations`: current active reservation slice without secrets
- `active_unreserved_items`: active items with no live reservation
- `conflicts`: reservation, unreserved-active-work, and dependency conflicts derived from current sprint state
- `next_action`: the same recommendation as `usage --context`. It can name a blocked or stale item, which `conflicts` here does not list; see [the suggested next action](../guides/project-scope.md#the-suggested-next-action)
- `recommended_commands`: ordered command bundle aligned with `next_action`; some entries intentionally use placeholders like `<name>` where input is required
- `recommended_command_bundle`: structured version of `recommended_commands` with ordered `steps`; each step includes `kind`, `command`, `placeholders`, and `is_executable`/`requires_input` flags for automation
- `projection`: projection-read status (`enabled`, `source`, `fallback_reason`, watermark offset/age, `schema_version`) for how this payload was read

Command bundle schema:

```json
{
  "bundle_version": "1",
  "next_action_kind": "inspect-active-reservation",
  "steps": [
    {
      "step": 1,
      "kind": "item-show",
      "command": "sprintctl item show --id 1",
      "placeholders": [],
      "requires_input": false,
      "is_executable": true
    },
    {
      "step": 2,
      "kind": "reservation-show",
      "command": "sprintctl reservation show --id 3 --json",
      "placeholders": [],
      "requires_input": false,
      "is_executable": true
    }
  ]
}
```

`recommended_command_bundle.steps[*].kind` currently uses:
`reservation-reserve`, `reservation-reassign`, `reservation-touch`,
`reservation-show`, `item-show`, `usage-context`, `next-work`, and `other`.

Compatibility note:

- `next-work --json` (without `--explain`) preserves the legacy list-only output shape. Items carry the three dispatch fields as additions.

## `context-candidates --json`

`context-candidates` emits a bounded, deterministically ranked Tier-1
context-candidate packet -- a small advisory list instead of the full
backlog, for a consumer (e.g. actionq Tier-1 session start) that must not
turn an inferred candidate into an unreviewed reservation. See
`docs/ops-upgrade-plan.md` Tier 1 for the design rationale.

Contract version: `1`

```json
{
  "contract_version": "1",
  "sprint": {"id": 1, "name": "..."},
  "explicit_target": {"item_id": 123, "found": true},
  "bound": 5,
  "truncated": false,
  "watermark": {"ingest_offset": 42, "age_seconds": 12.3},
  "projection": {},
  "candidates": [
    {
      "item_id": 123,
      "title": "...",
      "status": "pending",
      "track": "...",
      "priority": 0,
      "rank": 1,
      "rank_reason": "explicit-target",
      "reason_detail": "Explicit item reference supplied by caller.",
      "reservation_admissible": true
    }
  ]
}
```

Ranking order (first match wins, ties keep stable incoming order):

1. `--item-id` explicit target (the only rank that can be `reservation_admissible: true`, and only while the item is `pending`)
2. `--path` (repeatable) overlap against item file/manifest/glob/doc scope refs
3. items carrying other linked documentation
4. `--query` deterministic lexical token overlap
5. remaining repo-level candidates, in the caller's incoming ready-item order

`explicit_target` is `null` when `--item-id` was not supplied, and
`{"item_id": N, "found": false}` when the given item does not exist --
never raises. A not-found explicit target is never counted toward
`truncated`: it was not a real candidate, so its absence must not make an
otherwise-complete packet look cut off.

`truncated` is `true` only when strictly more real candidates existed in
the pool (ready items, plus a found explicit target) than fit within
`bound` (`min(--limit, `command's configured max`)`).

`watermark` mirrors the cached-projection watermark/age used elsewhere in
this doc (`null` if no projection watermark is available); `--limit`
caps at the command's configured maximum regardless of the value passed.

In served mode this packet is returned by `work.read.context-candidates` from
the repository authority. Its `projection` field explicitly reports the
authority-backed read (`fallback_reason: "served-authority"`); a served client
never opens a local projection or a direct database to assemble the packet.

## Opt-in project union contracts

The `--project PROJECT_TOML` option adds a read-only multi-repository form to
`usage --context`, `next-work`, `item list`, and `sprint list`. It selects only
project members whose binding has `backlog = true` and adds `origin_repo` to
every returned row or nested record. See the
[multi-repository project scope guide](../guides/project-scope.md) for binding
resolution, sprint selection, and the local-mode boundary.

Project scope does not change the contracts above when the option is absent.
In particular:

- a nearby `project.toml` never activates implicitly;
- `usage --context --json` remains contract version `1`;
- `next-work --json --explain` remains contract version `1`;
- `next-work --json` remains the legacy list-only shape.

With `--project`, the list-only views remain lists and add `origin_repo` per
row. The richer context and explain views use contract version `project-1` and
wrap per-repository version-1 payloads in `repositories[]`, together with an
attributed union and aggregate summary. This wrapper is opt-in and therefore
does not widen the standalone contract.

## `session resume --json`

`session resume --json` is a convenience resume contract that bundles:

- `usage --context --json`
- `next-work --json --explain`
- current git metadata from `git-context` when available

Contract version: `2`

Top-level shape:

```json
{
  "contract_version": "2",
  "generated_at": "...",
  "sprint": {},
  "context": {},
  "next_work": {},
  "git_context": {},
  "reservation_status": {},
  "next_action": {},
  "recommended_sequence": [],
  "recommended_sequence_bundle": {}
}
```

Field intent:

- `context`: embedded `usage --context --json` contract
- `next_work`: embedded `next-work --json --explain` contract
- `git_context`: current branch/SHA/worktree/dirty-files when in a git repo; otherwise `null`
- `reservation_status`: active reservations for the current or matching identity, plus activity state
- `next_action`: primary recommendation for resume flows
- `recommended_sequence`: explicit follow-up command sequence
- `recommended_sequence_bundle`: structured metadata for `recommended_sequence`, using the same step schema as `next_work.recommended_command_bundle`

Consistency rule:

- `next_action` is canonical for this surface and is mirrored into
  `next_work.next_action` so resume output presents one recommendation.
- `next_work.recommended_commands` and `next_work.recommended_command_bundle`
  are recomputed from that canonical `next_action`.

## Backend Mode Expectations

The read-contract surfaces in this document are backend-agnostic: switching
between sqlite `local` mode and postgres `served` mode must not change the JSON
shape, contract versions, field names, or `next_action` semantics.

Resume-specific backend rules:

- `usage --context --json`, `next-work --json --explain`, and `handoff --format json`
  keep the same contract in local and served modes
- `session resume --json` is available in local SQLite mode; the combined
  command is deliberately unavailable in served mode. Served continuation uses
  the constituent context, next-work, reservation, and checkpoint reads
- backend selection happens before storage opens; callers should expect startup
  errors from mode mismatch or missing remote configuration before any contract
  payload is emitted
- `reservation_status` is part of `session resume --json` wherever that command is available
- remote mode reports reservation state from the shared authority and must not
  imply that a local credential recovery file exists or is required

Consumer guidance:

- treat the contract surface as stable across backends
- treat reservation handles as backend-specific operational metadata, not credentials
- do not infer the active backend from missing recovery files alone

## `handoff --format json`

`handoff --format json` is the serialized working-memory contract.

Bundle version: `1`

Top-level shape:

```json
{
  "bundle_type": "handoff",
  "bundle_version": "1",
  "sprintctl_version": "...",
  "generated_at": "...",
  "generated_from": {},
  "sprint": {},
  "summary": {},
  "active_reservations": [],
  "conflicts": [],
  "work": {},
  "recent_decisions": [],
  "recent_events": [],
  "next_action": {},
  "delta_since_last_handoff": {},
  "freshness": {},
  "evidence": {},
  "git_context": {},
  "last_checkpoint": null,
  "reservation_model": {},
  "resume_instructions": [],
  "agent_shutdown_protocol": {},
  "items": [],
  "events": []
}
```

Behavioral rules:

- one canonical bundle shape; no separate personas
- text mode is a rendering of the same semantics, not a different contract
- no credentials or secrets are included
- a `handoff-generated` event is recorded after successful bundle generation
  (in served mode the CLI writes or emits the fetched bundle first, then asks
  the tracker to append the event as the authenticated actor; if that second
  call fails, the CLI explicitly reports that recording is unconfirmed)
- `delta_since_last_handoff` compares against the most recent prior handoff event

## Served mode

`sprintctl handoff` uses `work.read.handoff` to obtain the same canonical
bundle as local mode. The client supplies its own git context explicitly; the
service never substitutes its deployment checkout. The bundle is rendered and
written by the client, then `work.handoff.record` appends the normal,
non-deduplicated `handoff-generated` event with the authenticated actor. No
local store fallback is permitted in served mode.

The PostgreSQL owner resolves the sprint and builds the bundle in one sibling
read-only repeatable-read snapshot, preserving the caller's existing transaction.
Predecessor selection, retained checkpoint and event delta reuse the same history
input. The later handoff recording remains a separate write; these guarantees do
not make read-plus-record atomic. The bounded independent-connection verification
is recorded in `verification/results/resume-handoff-read-snapshot.json`.

Important sections:

- `work.active_items`, `work.ready_items`, `work.blocked_items`, `work.stale_items`
- `freshness` for staleness and dirty-worktree visibility
- `evidence` for ref counts, dirty files, and validation placeholders
- `resume_instructions` for the recommended restart path

Text rendering also exposes `last_checkpoint`, current Git availability, and
handoff delta/freshness. Missing current Git context means unknown cleanliness,
even when older bundle counters contain zero. A missing prior handoff supplies no
change baseline. These presentation additions do not alter bundle version 1.

The bundle transfers recorded working context. It does not restore a native
provider session, transfer permissions, or prove that referenced repository or
artifact bytes are available on another host. A semantic session note and
native capture evidence may be linked through the existing evidence/ref paths;
they retain their own format, scope and provenance. Capture integrity, source
coverage, independent effect observation and work acceptance remain separate
questions. The [portable workflow refinement](../plans/2026-10-24-portable-agent-workflows.md#implementation-refinement-handoff-evidence-and-admission-2026-10-30)
specifies their use in a clean-host successor check without opening raw logs.

## Review mode

`sprintctl handoff --mode review --sprint-id N` is for a reviewer, not for
resuming work. It prints JSON (`bundle_type: review-handoff`), or text with
`--format text`; it writes a file only when `--output` names one. It records no
event and writes nothing to the store: the local database is opened read-only,
and the served form uses read operations only. SQLite may leave empty `-wal` and
`-shm` files beside a database in WAL mode.

- It lists completed items only. Open items, reservations and resume guidance
  are left out.
- `acceptance` comes from the terminal decision alone: `accepted`, `rejected`,
  `withdrawn`, `superseded`, or `unknown` when none is recorded, as for items
  closed before decisions existed.
- `decision` holds its kind, rationale and evidence digests, and `release` the
  release it names. `decision_notes` and `reported_results` are what people wrote
  on the item. They are not acceptance. `other_events` counts what is not shown.
- `gaps` names what is missing for an item. A `null` list was not readable; an
  empty list was read and is empty. `completeness` is `partial` if any read failed.
- `read_consistency` is `single-snapshot` locally and `non-atomic` when served,
  because the served form makes several reads.

It fetches no artifact, runs no check and verifies no reported result. Text
output escapes control and bidirectional characters.

## `run brief`

The served-only `run brief` command calls the existing bounded
`work.run.continuation-delta-v1` operation once. `--format json` emits its complete
owner response unchanged, including `delta.current`, comparison results,
reference cursor, independent predecessor cursors, and completeness flags.
Text presents the same owner facts, with an explicitly disclosed five-reference
excerpt and 200-character URL excerpts. It adds no API, database,
authority, artifact verification, or automatic pagination. The complete owner
checkpoint in `delta.current` is the input to `--checkpoint`; the Git
`source_checkpoint` is a different record. See the
[resume guide](../guides/resume-work.md#brief-one-served-item).

## `run collect-fetch`

The served-only `run collect-fetch` command follows the reference, predecessor
note, and predecessor evidence cursors returned by
`work.run.continuation-delta-v1`. It stops at the configured page budget or
caller-side deadline and stores each successful response in the existing
offline continuation collection format. `--output` refuses replacement and
writes the final archive atomically. An elapsed deadline is recorded as
`deadline-exhausted`; a page budget remains independently visible.

The deadline is checked between synchronous owner reads, so a single in-flight
read can exceed it and cannot be cancelled by the CLI. A valid late response is
retained as an observation and the archive warns that the caller deadline was
exceeded; if that response has cursors remaining, no further read is issued.
A refused, failed, or malformed read stops further paging; when successful
pages exist, they are preserved in a partial archive with a sanitized stop
reason. A first-page failure produces no archive. The command does not retry a
failed or response-lost read: the first request has no snapshot basis to
reconcile against, and a later fresh collection remains a separate attempt.
The archive
keeps request inputs, caller-reported
observation times, page responses, cursors, and per-list completeness separate.
It does not assert authenticity, currentness, atomicity, authority, or source
availability. For already captured pages, `run collect` remains offline and
`run collect-inspect` recomputes archive and page integrity without owner calls.

## Recent Decisions

`decision`, `pattern-noted`, `lesson-learned`, and `risk-accepted` are treated
as knowledge-bearing events for context reconstruction and backlog seeding.

Each recent decision entry includes:

- `event_id`
- `event_type`
- `created_at`
- `actor`
- `work_item_id`
- `summary`
- `detail`
- `tags`

## Reservation Model

- reservations are advisory coordination signals; there is no ownership proof
- `sprintctl reservation reassign` transfers the visible reservation to another session
- `sprintctl handoff` transfers recorded working context for a successor
- `sprintctl reservation list --all` finds active reservations when context is lost
- `session resume --json` surfaces reservation status without exposing any credential

## Design Constraints

- stdlib-only JSON contract surfaces
- no ORM requirement
- no distributed-coordination assumptions
- no extra personas or alternate bundle shapes until this contract is stable
