# Multi-repository project scope

`--project` is an opt-in, read-only union over repositories selected by a
canonical `project.toml`. It does not create project state in sprintctl, add a
`project_id` column, or change any write command.

Supported views:

```sh
sprintctl sprint list --project /projects/dev/<home-repo>/project.toml --json
sprintctl item list --project /projects/dev/<home-repo>/project.toml --json
sprintctl next-work --project /projects/dev/<home-repo>/project.toml --json
sprintctl next-work --project /projects/dev/<home-repo>/project.toml --json --explain
sprintctl usage --context --project /projects/dev/<home-repo>/project.toml --json
```

When the command runs inside a project repo or materialized folder, omit the
value to resolve from the current directory:

```sh
sprintctl usage --context --project --json
```

Only members with `backlog = true` participate. Every returned sprint, item,
claim, conflict, decision, and next action carries `origin_repo`; text output
groups or labels rows by the same repository identity. This attribution is
required because numeric IDs are repository-scoped and may overlap.

The option accepts no value, the binding file, or a directory. With no value it
starts at the current directory. Directory resolution walks upward for
`project.toml`. From a derived project folder, it also follows the
`canonical_project` pointer in `project.context.json`, so a command run inside a
member worktree can use the folder or current directory as its project path.

## Sprint selection

Without `--sprint-id`, project context and next-work views select each member's
single non-closed `kind = "backlog"` sprint. If a member has no backlog, its
single active `active_sprint` is used as a compatibility fallback. Multiple
eligible backlogs or active sprints are reported as an unavailable repository;
other unambiguous members remain visible. `--sprint-id` looks for that explicit
ID in every selected repository and includes the repository that owns it.

The list views do not choose a default sprint: their existing filters are
applied independently to every selected repository and the rows are then
concatenated in project member order.

## JSON contracts

`next-work --project --json` remains a list, with `origin_repo` added to every
item. `item list` and `sprint list` follow the same rule.

The richer `next-work --json --explain` and `usage --context --json` project
forms use `contract_version = "project-1"`. They contain:

- project identity and ordered backlog repository IDs;
- an aggregate summary;
- attributed union lists for the primary view;
- a `repositories` array retaining each repository's existing version-1
  contract, plus explicit unavailable entries where selection was ambiguous.

The repository-local contracts are not redefined. Project scope wraps and
attributes them.

## Graph readiness and dispatch context

Repository and project next-work operations suggest items from the dependency
graph. A nonempty ready list reports `graph_ready: true`,
`dispatch_admissible: "unknown"` and
`dispatch_reason: "dispatch-context-required"`. These requests carry sprint
selection, without a dispatch intent, operation, authority or evidence context;
the graph cannot establish positive dispatch admissibility.

An empty graph reports `graph_ready: false`, `dispatch_admissible: "inadmissible"`
and `dispatch_reason: "no-ready-items"`. A project with an unavailable member
keeps available suggestions but reports `graph_ready: false`,
`dispatch_admissible: "unknown"` and `dispatch_reason: "member-unavailable"`.
Member results retain their own graph and dispatch fields.

Those fields describe the graph of a repository or project. Read the assessment
on each item to see whether it may be started.

### What is known against each item

Every item in `ready_items`, `dependency_waiting_items` and
`waiting_on_other_repositories` carries:

```json
{
  "graph_ready": true,
  "dispatch_admissible": false,
  "reasons": [
    {"kind": "do-not-dispatch", "source": "event:812", "summary": "Wait for the cutover",
     "blocks": [], "hold_id": "5f0c...", "set_by": "coordinator"}
  ]
}
```

An item is started by a claim (`work.lease.acquire-v1`, needs `work:claim`) or by
a status change (`work.lifecycle.arbitrate`, needs `work:lifecycle`). `blocks`
lists the operations that refuse because of the reason. An empty list means the
reason is advice: nothing enforces it.

`dispatch_admissible` is `false` when any reason is advice against starting, or
when every operation you have the authority for is refused. Otherwise it is
`"unknown"`, also when only one of two operations is refused; the refusal is then
still listed. It is never `true`.

| Kind | Reported when | Source | Blocks |
| --- | --- | --- | --- |
| `unresolved-dependency` | A blocker in the same repository is open, or was rejected or withdrawn | `item:<id>` | both |
| `external-dependency` | A blocker in another repository is open, or was rejected or withdrawn | `project-dep:<id>` | both |
| `external-dependency` | A dispatch hold of that kind is active | `event:<id>` | advice |
| `do-not-dispatch` | A dispatch hold of that kind is active | `event:<id>` | advice |
| `missing-governing-artifact` | The item, and any item it was carried over from, has neither a `doc` ref nor a decision note starting `No doc:` | `item:<id>` | advice |
| `maintenance-active` | An exact-plan maintenance capability is active in the repository. Reservations are refused too | `store` | claim |
| `work-awaiting-verification` | An outcome report on the item awaits its verifier | `item:<id>` | claim |
| `verification-unsupported` | A Release of the item requires a verification that the authority does not enforce | `item:<id>` | claim |
| `work-parked` | A failure report parked the item, and it was not released to pending since. Such an item is never in `ready_items` | `item:<id>` | claim |
| `missing-authority` | The served caller has neither `work:lifecycle` nor `work:claim` | `caller` | both |
| `dispatch-context-required` | Something is left that is not refused; the result is `"unknown"` | `store` | |

A local SQLite store has no claims, so only blockers are refused there.

These refusals are not reported. `work-not-found`, `work-settled`, `lease-held`,
`not-found` and `invalid-transition` cannot happen to a pending item. `stale-basis`,
`invalid-command`, `unsupported-command`, `repository-mismatch`, `actor-mismatch`
and `validation-failed` depend on the command that is sent.

Not checked, so never a reason: whether a named document exists, the intent and
basis revision of the work, and anything written only in titles or notes. Unmet
evidence obligations appear after acceptance, so they say nothing about starting.
The answer is read without locks, so a claim can still be refused later.

### The suggested next action

`next-work --explain`, `usage --context`, `handoff` and `session resume` give the
same next action for the same caller, and text output prints its reason. Stale
reservations, active work without a reservation, blockers that can be resolved,
blocked or stale items and active reservations come first. After those:

1. `start-ready-item`: the first ready item that is not `false`.
2. `document-ready-item`: the first ready item that lacks only a document. Add a
   `doc` ref, or a decision note starting `No doc:`. A claim is not refused without
   one.
3. `resolve-blocker` or `no-action`: no ready item should be started now. The reason
   names each ready item with the kinds that speak against it.

`status` suggests reserving an item only when that item is this next action. When
something else comes first, it lists the ready items without suggesting one.

### Dispatch holds

Record a gate that no dependency can express as a hold on the item:

```bash
sprintctl event add --sprint-id 17 --item-id 42 --type dispatch-hold \
  --payload '{"action": "set", "kind": "do-not-dispatch", "summary": "Wait for the cutover"}'
sprintctl event add --sprint-id 17 --item-id 42 --type dispatch-hold \
  --payload '{"action": "clear", "hold_id": "<hold_id from the reason>", "summary": "Cutover done"}'
```

Add `--actor` for a local store. Text output does not show `hold_id`;
use `--json`. The kinds are `do-not-dispatch` and
`external-dependency`; `detail` is optional. Any identity that may add events can
set or clear a hold, and `item show --json` keeps both events with their actors.
A clear ends only the hold it names, so a hold set at the same moment stays. A
done item takes no holds. Carryover copies active holds with their `hold_id`.

A hold is advice to whoever dispatches. It does not refuse a reservation, a
lease or a status change. Releases up to 0.34.0 list the events but do not
report, check or carry over holds.

## Dependencies between repositories

An item can wait on an item of another member repository. This needs the served
PostgreSQL authority on schema 37 or later:

```bash
sprintctl item dep add --project --id agentops#7 --blocks-item-id outctl#42
sprintctl item dep list --project --id outctl#42
sprintctl item dep remove --project --id outctl#42 --dep-id 9
```

The waiting item is held by the same rule as for a blocker in its own
repository: only an accepted or superseded blocker releases it, and a withdrawn
or rejected one stops it until the dependency is removed. The hold applies to
ready work, claims, activation, outcome reports and reviewed acceptance.
Next-work names the blocker as `repo#id`, under `waiting_on_other_repositories`,
and `item show` lists both directions under `remote_blocked_by` and
`remote_blocks`.

What you may name and see:

- Adding needs the lifecycle authority and access to both repositories. Removing
  needs the lifecycle authority and access to the waiting item's repository,
  which owns the dependency. If you may not read the blocker's repository, the
  answer does not name the blocker. Listing the whole project needs access to every member; listing
  one item needs access to that item's repository.
  Vuoro currently admits only an identity with access to every member to any
  project operation.
- A reference that does not exist, is outside the project or is not yours to use
  gets the same refusal.
- If you may not read the blocker's repository, the item is still held. You see
  that something in a repository you cannot read blocks it and whether that is
  resolved, but no repository, item, title or outcome.
- A refused claim, start, outcome report or acceptance names the blockers you may
  read and counts the others. Refusals that are kept, for lifecycle commands and
  outcome reports, only store the count; the names are added to each answer.
- A `dependency-cycle` refusal can tell you that the blocker already waits on the
  other item through a repository you cannot read. It does not name the path.

A repeated add of an existing dependency returns it. Removing one keeps its row
as history and records `project-dep-removed` on the waiting item; adding it again
makes a new dependency with a new ID. A dependency that would close a cycle
through more than one repository is refused. When a blocker's repository leaves
the project the dependency still holds. Anyone who may write to the waiting item's
repository can remove it, also when that repository has left the project or the
dependency was added in another project. `item show` gives its ID.

Limits:

- A local SQLite store holds one repository. `--project` is refused there.
- Whether a blocker in another repository is itself stopped is not worked out;
  the item is reported as waiting with an unknown stop state.
- Copies of a repository leave these dependencies out, so an item they held is
  ready in the copy. `db recover-from-remote` and `remote-backfill` print how many
  were left out. A work archive has the count in `omitted_project_dependencies`,
  only when it is not zero, and restoring it returns the count. Releases without
  schema 37 refuse an archive with that field.
- Replacing a repository's rows (`--replace`) is refused with
  `project-dependencies-active` while an active dependency names one of its items,
  waiting or blocking. Remove those dependencies first. The replacement deletes the
  history rows of dependencies already removed.
- A repository of another PostgreSQL authority cannot be named.

## Backend boundary

Remote mode creates one read store per member over the same PostgreSQL
connection and changes only the `repo_id` discriminator. This is the only
multi-repository execution path.

Local SQLite mode accepts a project with one `backlog = true` member when that
member matches the current repository. It rejects multi-repository projects
with a clear error; it never opens or combines sibling SQLite databases.

Omitting `--project` is the standalone path. A nearby `project.toml` is not
auto-activated, and the legacy output is byte-identical whether or not that file
exists.
