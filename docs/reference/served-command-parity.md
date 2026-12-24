# Served command parity matrix

Status: current implementation inventory (2026-08-02; `usage --context` row
re-checked against `served_routes.py` 2026-09-29).  This is the command
level companion to `docs/plans/vuoro-served-authority-alignment.md`.  A
`served` command means it invokes the Vuoro catalog and never opens a direct
store.  `Unavailable` likewise never opens a store: it exits with the stable
`served-operation-unavailable` error instead of suggesting PostgreSQL support.

| Blind-agent loop command | Served status | Catalog operation / current guidance |
| --- | --- | --- |
| `usage --context` | Served (bare `usage` is local static help) | `work.read.context` (`served.read_context`) returns ContextContract v1 (`context_contract.build_context_contract`) inside one repeatable-read transaction when the backend provides `repeatable_read_snapshot` (PostgreSQL); `WorkApplication._read_context`. `--project` uses `work.project.context` (`ProjectWorkApplication._context`): it requires the server's canonical project binding and authorization for every member, builds each member's contract in that member's own repeatable-read snapshot (no global snapshot), returns a `project-1` envelope, and reports unavailable members without dropping authorized peers. |
| `context-candidates` | Served | `work.read.context-candidates` builds the bounded Tier-1 packet at the repository authority. Only a found, pending explicit target is reservation-eligible; this read never acquires a reservation. |
| `item list` | Served | `work.read.items` returns filtered repository-scoped rows; `--project` uses `work.project.items`; `--fzf` remains unavailable. |
| `item show` | Served | `work.read.item`, includes refs, dependencies, and active reservations. |
| `item ref list`, `item dep list` | Served | `work.read.item` supplies the exact item-scoped reference/dependency views. |
| `item ref add/remove`, `item dep add/remove` | Served | `work.item.ref.*` and `work.item.dep.*` are repository-scoped shaping writes. |
| `item dep add/list/remove --project` | Served only | `work.project.dep.add-v1`, `work.project.dep.list-v1`, `work.project.dep.remove-v1`: dependencies between member repositories, from schema 37. |
| `next-work` | Served | `work.read.next-work` preserves the list contract; `work.read.next-work-explain` returns the complete atomic explanation contract; with `--project`, `work.project.next-work` and `work.project.next-work-explain`. |
| `reservation reserve/touch/reassign/release` | Served | `work.reservation.reserve/touch/reassign/release`. Direct operations with no arbitration ledger: `reserve` always commits and returns the conflict set, and `--interrupt-existing` is an explicit takeover rather than an authorization bypass. |
| `reservation list`, `reservation show` | Served | `work.read.reservations` supports item-scoped inspection; `work.read.reservation` is deliberately non-secret. |
| `reservation overlaps` | Served | `work.read.write-scope-overlaps`: overlapping declared write scopes of the repository's active execution reservations, and those whose scope is unknown. Read-only. |
| `item add`, `item note`, `item status`, `event add/list` | Served | Existing catalog routes. |
| `item unbound` | Served | `work.read.unbound`: items not bound to a decision, in three categories, with done items counted by resolution. |
| `item impact` | Served | One `work.read.item` per item in the bounded scope, and `work.read.item-decisions` for items declaring `--assumption`. |
| `item decide` | Served | `work.decision.record`, keyed by the request idempotency key; the actor is the authenticated identity. `item show` reads the terminal decision through `work.read.item-decisions`. |
| `handoff` | Served | `work.read.handoff` builds the tracker snapshot; after local artifact output, `work.handoff.record` appends the authenticated tracker record. An unconfirmed record exits nonzero without discarding the artifact. |
| `handoff --mode review` | Served | `work.read.sprint` and `work.read.items` (done), then per item `work.read.item` and `work.read.item-decisions`, then `work.read.release` per named release. Separate reads, not one snapshot; nothing is recorded. |
| `repo list` | Served | `work.read.repositories`: stored repositories the authenticated identity is authorized for. It neither lists nor counts others. |

`reservation list` and `reservation show` are served-catalog-aware reads. They
return visible reservation state (no secrets) and are the primary way to find
active reservations after context loss. There is no credential recovery path.
`sprint list --project` uses `work.project.sprints` under the same
canonical-binding and per-member-authorization gate. Project aggregates never
read a client-side `project.toml`; without the server binding they fail closed.
Each member uses its own repeatable-read snapshot, preserves canonical order
and `origin_repo`, and reports unavailable members without discarding
authorized peers. `sprint show --detail` is served by the server-side
`work.read.sprint-detail` aggregate.

The source catalog is not a deployment assertion: Vuoro composition must construct
`ProjectWorkApplication` from its canonical binding (including ordered `backlog_repos`)
before these operations appear in a released served profile.
