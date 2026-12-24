---
doc_id: sprintctl.authority-faults
status: draft
supersedes: null
---

# Authority fault verification boundary

This document defines the depth-2 verification boundary for four authority
faults required by `adr-outbox-sync-model`. It separates direct backend
behavior from the remote command and decision protocol. The executable
histories are verification evidence, not authorization to change product
semantics.

## Partitioned sessions and reservations

A reservation is an advisory signal, so a partitioned session cannot hold or
lose authority through one. The earlier fault in this section, a stale claim
heartbeat that revived an expired exclusive claim, is **retired as a fault**:
there is no claim, token, expiry or exclusivity left for it to violate. What
remains is accepted advisory behavior:

| Situation | Accepted behavior |
|---|---|
| A session is unreachable while its reservation is `active` | The row stays `active` and is shown as `stale` once idle past the display horizon. Nothing changes it because time passed |
| Another session reserves the same item meanwhile | Both reservations are active and each is reported to the other as a conflict |
| Another session takes over with `--interrupt-existing` | The old execution reservation becomes `interrupted`, with an event naming who did it |
| The partitioned session returns and touches its reservation | Accepted if the reservation is still active; refused if it was interrupted, reassigned or released |
| The partitioned session returns and writes to the item | Decided by the item's current revision and status, not by any reservation. See the next section |
| A response is lost after reserve, touch, reassign or release commits | List reservations before retrying; `reserve` would add a second row |

The [reservation protocol](reservation-model.md) owns these rules. The hosted
work lease does expire and does refuse a superseded holder; its contract is in
the [Vuoro work adapter reference](../reference/vuoro-work-adapter.md). Neither
mechanism fences effects outside Sprintctl.

## Stale item and sprint commands

Current direct backend calls re-read authoritative state. A second `done`
transition after item completion and a second close after sprint close raise an
invalid-transition error and do not apply a second mutation. The sprint close
path also retains exactly one close-boundary event.

The remote transport now retains the immutable command request and a
remote-authored `command.rejected` decision when its basis is stale. Identical
retry returns the first decision without a second effect. The retained direct
commands still provide only mutation safety and do not manufacture journal
history.

## Terminal status is a decision

Capability-receipt pointers were retired in PostgreSQL schema 14 (SQLite 23):
accepted receipts became legacy sprint-subject `accept` decisions and drafted
receipt events are listed in `work_legacy_evidence`. The arbiter now records
work decisions inside its effect savepoint. A decision that is not allowed
from the item's current status (anything on a terminal item, `accept` on an
item that is not active) is a semantic rejection, and the rolled-back effect
leaves neither a decision row nor a status change.

Legacy marks history, not open work: an item that was open when schema 14
ran still needs a decision to become done. During a rolling deploy an older
runtime that writes `done` directly is refused by the database
(`cannot become done without a terminal decision`), and a receipt it records
is folded by running `sprintctl remote-schema migrate` again once the new
pods are up; at schema 14 that re-runs only the idempotent receipt fold.

## Duplicate and conflicting proposals

The bounded reference model uses a stable proposal ID plus payload digest:

- an accepted proposal applies one effect;
- retrying the same ID and digest returns the same decision without another
  effect;
- reusing an accepted ID with a different digest yields a durable conflict
  rejection;
- retrying an invalid proposal returns the same rejection.

The model is exhaustively exercised for all length-three histories over two
payload digests, plus repeated invalid input. The authority request identity
and full-record fingerprint now implement that retry/conflict boundary for
shipped sprintctl command types. A broader proposal store remains outside this
tract.

## Evidence classification

| Boundary | Current evidence | Residual strength limit |
|---|---|---|
| Partitioned session returns | SQLite and PostgreSQL histories of takeover then a refused touch, `concurrency-tested` | Advisory only: no fencing or distributed ownership |
| Stale transitions | Direct mutation safety on both backends plus remote request/rejection history `concurrency-tested` | Retained direct commands do not emit journal decisions |
| Missing capability artifact | Direct validation plus remote semantic rejection `example-tested` | Artifact distribution remains external |
| Proposal idempotency | Reference model and shipped command identity/fingerprint path checked within bound | No generic cross-domain proposal store |
