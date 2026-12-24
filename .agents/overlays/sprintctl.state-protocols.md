# sprintctl state-protocol overlay

## Closed subjects

| Subject | State owner | Default depth | Primary anchors |
|---|---|---:|---|
| Reservation coordination (advisory) | SQLite or repository-scoped PostgreSQL `reservation` rows | 2 | `reserve`, `touch_reservation`, `reassign_reservation`, `release_reservation` in `sprintctl/db.py` and `sprintctl/pg.py`; [protocol](../../docs/protocols/reservation-model.md) |
| Command arbitration and idempotency | PostgreSQL request and decision ledger | 2 | `sprintctl/authority.py:arbitrate_command`; `idempotent_write` in `sprintctl/pg.py` |
| Hosted work lease | PostgreSQL `work_lease` rows | 2 | `acquire_lease`, `heartbeat_lease`, `complete_lease` in `sprintctl/pg.py` |
| Item status and dependencies | Backend work-item and dependency rows | 1 | status/dependency functions in `sprintctl/db.py` and `sprintctl/pg.py` |
| Event/history projections | Append-only event rows plus read surfaces | 1 | context, next-work, handoff, render builders |
| Sprint close boundary | Atomic sprint status/event write | 2 | `sprintctl/db.py`, `sprintctl/pg.py`: `close_sprint_with_boundary_event` |
| Work decisions and terminal status | Append-only `work_decision` rows plus the item's `terminal_decision_id`/`resolution` | 2 | `sprintctl/decisions.py`; `record_decision`/`_decide_locked` in `sprintctl/db.py` and `sprintctl/pg.py`; `sprintctl/authority.py:_handle_decision` |
| Document-linked work | sprintctl refs plus immutable repository documents | 1 | ref CRUD, item/resume surfaces, `docs/reference/doc-refs.md` |
| Backend parity | SQLite and PostgreSQL implementations | 2 | `sprintctl/db.py`, `sprintctl/pg.py`, PostgreSQL integration tests |

Escalate to Depth 3 for changes to revision compare-and-swap or command idempotency, hosted lease/fencing redesign, irreversible multi-object transitions, remote worker delegation, or semantics that cannot be covered by bounded independent-connection histories.

## Required scenarios

- Two independent sessions change one item from the same revision: one write is accepted and the other is refused as stale, with no second row or event effect, on each backend.
- Two independent sessions reserve one item concurrently on each backend: both commit and each later read reports the conflict.
- `--interrupt-existing` displaces execution reservations only, records who did it, and the displaced session's touch is refused.
- Response loss occurs after a command commits: an identical retry returns the first decision; changed content under the same identity is refused.
- Response loss occurs after an advisory reserve: the caller lists reservations first, because a blind retry adds a second row; `work.reservation.reserve-v1` replays instead.
- SQLite and PostgreSQL return equivalent accepted/rejected histories and public contract shapes.
- A shaped item resolves to one immutable governing document revision or an explicit `no-doc:` decision.
- Resume and close reconciliation detect missing, mutable, superseded, or revision-mismatched doc refs.
- Explicit close commits `closed` and exactly one `sprint-close-boundary` event atomically; its database-local reference is `event:<id>` and depends on preserving the event/source mapping.
- A non-legacy item reaches `done` only with a bound terminal decision whose kind matches its `resolution`; `done` never transitions back, `legacy` never changes, and decisions are never updated or deleted, on both backends.
- `item.done` and a transition to `done` record an `accept` decision in the same transaction; carryover records a `supersede` decision naming the new item.
- Archive import demotes typed lifecycle events; trusted backend migration preserves their IDs and rejects authority-event ID remapping.
- Event-insert failure leaves the sprint active, and maintenance auto-close emits no capability boundary.

## Current limitation to preserve in reports

Reservations are advisory: overlap is recorded and reported, never refused, so
no report may describe one as ownership, a lease or a fence. SQLite serializes
reservation creation with `BEGIN IMMEDIATE`; PostgreSQL takes a repository
advisory lock. That serialization exists for the maintenance activation count,
not to exclude a second session. Report overlap histories as
`concurrency-tested` visibility evidence, not as general linearizability.

Document linkage is a workflow convention in this rollout, not an enforced gate. Do not claim the CLI blocks an undocumented or draft-governed item.

Sprintctl performs no LLM inference, ratification, or publication. A decision
records digests of its evidence and, once Releases exist, of its Release; the
evidence itself stays outside sprintctl.

## Verification environment

Use temporary SQLite databases and a disposable PostgreSQL repository/schema. Give each actor an independent connection, synchronize immediately before the conflict check or target write, record invocation/completion histories, and retain minimized traces. Never use the shared sprint backend for fault or concurrency tests.
