# Objectives, assumptions and stopping

An objective is an ordinary work item that other items depend on. There is no
separate objective record, status or scheduler.

| Part of an objective | Where it is kept |
| --- | --- |
| Owner | item `assignee` |
| Success criteria | the acceptance contract of its frozen release |
| Stop criteria and review triggers | item description, or the design doc it references |
| Assumptions | refs labelled `assumption:<name>` or `assumption:<name>@<revision>` |
| Dependent work | `item dep add --id <objective> --blocks-item-id <dependent>` |

sprintctl stores stop criteria and review triggers but does not evaluate them.
A person or agent decides that one is met. Domain meaning, such as household
rules, stays in the referenced document and its own system.

## Stop

```bash
sprintctl item decide --id 40 --kind withdraw --rationale "Tariff no longer offered"
```

A dependency is satisfied when its blocker is accepted or superseded. A blocker
that was withdrawn or rejected never satisfies it, so its dependents:

- are left out of ready work, and cannot be claimed or moved to `active`;
- cannot settle a succeeded outcome report if they were already running;
- stay in their current status, with their history and dependency unchanged.

Items that depend on a stopped item stay stopped too. Withdraw each dependent
that is no longer wanted. To continue one anyway, remove its dependency or point
it at a new objective:

```bash
sprintctl item dep add --id 52 --blocks-item-id 41
sprintctl item dep remove --id 41 --dep-id 17
```

A refusal names the dependency and prints this command, for the first five
abandoned blockers when there are more. Removing a dependency
writes a `dep-removed` event on the item that was waiting, in the same
transaction, with the actor, both items and the blocker's status and resolution.
Carrying items to another sprint keeps the stop (see
[carryover](../protocols/carryover.md)).

A blocker in another repository of the project stops its dependents the same
way; see [dependencies between repositories](../guides/project-scope.md#dependencies-between-repositories).

Nothing is reopened or released automatically. The stop does not block an
explicit `item decide --kind accept` on work that is already active.

## Amend

Edit the item while the objective stays the same. When it is replaced, supersede
it and add a dependency on the replacement. Superseding alone releases the
dependents, because it says the work continues elsewhere; the replacement does
not hold them until you add that dependency.

## Impact

```bash
sprintctl item ref add --id 41 --type doc --url docs/plans/heating.md \
  --label "assumption:night-tariff@2026-11"
sprintctl item impact --id 40 --assumption night-tariff --json
```

`item impact` reads the item and up to `--limit` others: its dependents, nearest
first, then unstarted blockers outside them, to learn whether those are stopped.
It changes nothing.

- `item` and `dependents` give each item's status, open blockers and
  `stopped_by`. An active blocker can still finish, so it does not stop others.
- `stopped_by` is null when it is unknown. `unchecked_blocker_ids` names the
  blockers whose state was not determined: they are past the limit, wait on one
  that is, or come from a server too old to report resolutions. Such a server
  does not enforce the stop either.
- `affected_decisions` lists every decision on an item that declares the
  assumption, with the declared revision.
- `affected_undecided_items` declare it but have no decision yet.
- `unknown_links` lists every other item in the scope: those that declare no
  assumption, those that declare only others, those with a label that looks like
  a declaration but does not parse (`malformed-declaration`), and those past the
  limit (`not-read`). They are unknown, not unaffected.

The scope is one repository and one objective's dependents. Items that rely on
the assumption without a dependency path from the objective are not found. The
read is a series of owner reads, not one snapshot.
