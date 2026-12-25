"""The exact served-mode CLI command allowlist for sprintctl #1195.

``LEGACY_REMOTE_COMMAND_PARITY`` in ``vuoro_adapter.py`` describes parity at
the level of prose command groups ("reservation touch|reassign|release",
"item status / sprint status"). That is not precise enough to gate a CLI
command before it opens SQLite, reads recovery state, or performs any other
side effect: each entry here is one exact Click command path.

Resolution notes from planning:

- Reservation lifecycle commands are separate Click commands mapped to their
  corresponding ``work.reservation.*`` operations.
- ``item status`` and ``sprint status`` are two separate Click commands,
  both mapped to ``work.lifecycle.arbitrate`` for the same reason.
- ``next-work`` is a single Click command whose behavior branches on
  ``--project``: without it, it maps to ``work.read.next-work``; with it, to
  ``work.project.next-work``. A route's ``precondition`` field encodes which
  option values the mapping is valid for.
- ``sprint list`` and (per its own catalog-parity entry) ``item show`` also
  accept a ``--project`` value, but no catalog operation exists for a
  project-scoped sprint listing or item read. Their served route only
  applies when ``--project`` is absent; the guard must reject the
  project-scoped invocation in served mode rather than silently treating it
  as project-scoped or falling back to a database read.
- ``work.project.batch`` ("project dispatch batching" in the parity table)
  has an application-layer implementation
  (``ProjectWorkApplication.invoke``, ``application.py:799``) but no
  existing CLI command invokes it. There is nothing to route: it is left
  out of this table. Exposing it is new CLI surface, not a legacy-command
  migration, and is out of #1195's scope.

This module intentionally does not import ``click`` or any store module — it
is pure data, checkable independent of the CLI wiring that will consume it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class ServedRoute:
    command_path: str
    operation: str
    precondition: str = ""
    notes: str = ""


@dataclass(frozen=True, slots=True)
class OperationSpec:
    """Immutable client binding for a catalog operation."""

    command_path: str
    cli_path: str
    operation: str
    disposition: "ServedDisposition"
    precondition: str = ""
    probe: bool = False
    notes: str = ""


SERVED_COMMAND_ROUTES: tuple[ServedRoute, ...] = (
    ServedRoute(
        "identity.current",
        "work.identity.current",
        notes="Internal dependency for authenticated durable-command actor selection.",
    ),
    ServedRoute("usage.context", "work.read.context", precondition="project_path is None"),
    ServedRoute("context-candidates", "work.read.context-candidates"),
    ServedRoute(
        "usage.context",
        "work.project.context",
        precondition="project_path is not None",
        notes="The catalog resolves its own canonical project binding; the CLI does not send project.toml data.",
    ),
    ServedRoute("handoff", "work.read.handoff"),
    ServedRoute("handoff.record", "work.handoff.record", notes="Internal post-output recording step for `handoff`."),
    # `handoff --mode review` composes existing reads and records nothing.
    ServedRoute("handoff.review.sprint", "work.read.sprint", precondition="mode == 'review'"),
    ServedRoute("handoff.review.items", "work.read.items", precondition="mode == 'review'"),
    ServedRoute("handoff.review.item", "work.read.item", precondition="mode == 'review'"),
    ServedRoute("handoff.review.decisions", "work.read.item-decisions", precondition="mode == 'review'"),
    ServedRoute("handoff.review.release", "work.read.release", precondition="mode == 'review'"),
    ServedRoute(
        "sprint.list",
        "work.read.sprints",
        precondition="project_path is None",
    ),
    ServedRoute("sprint.create", "work.sprint.create"),
    ServedRoute("sprint.kind", "work.sprint.kind"),
    ServedRoute(
        "sprint.list",
        "work.project.sprints",
        precondition="project_path is not None",
        notes="The catalog resolves its own canonical project binding; the CLI does not send project.toml data.",
    ),
    ServedRoute("item.show", "work.read.item"),
    ServedRoute("item.list", "work.read.items", precondition="project_path is None and not as_fzf"),
    ServedRoute(
        "item.list",
        "work.project.items",
        precondition="project_path is not None and not as_fzf",
        notes="The catalog resolves its canonical project binding and authorizes every member.",
    ),
    ServedRoute("reservation.list", "work.read.reservations"),
    ServedRoute("reservation.show", "work.read.reservation"),
    ServedRoute("reservation.overlaps", "work.read.write-scope-overlaps"),
    ServedRoute("item.ref.add", "work.item.ref.add"),
    ServedRoute("item.ref.list", "work.read.item"),
    ServedRoute("item.ref.remove", "work.item.ref.remove"),
    ServedRoute("item.dep.add", "work.item.dep.add", precondition="project_path is None"),
    ServedRoute("item.dep.list", "work.read.item", precondition="project_path is None"),
    ServedRoute("item.dep.remove", "work.item.dep.remove", precondition="project_path is None"),
    # Not in the doctor probe: an authority on an older schema has none of these.
    ServedRoute("item.dep.add.project", "work.project.dep.add-v1", precondition="project_path is not None"),
    ServedRoute("item.dep.list.project", "work.project.dep.list-v1", precondition="project_path is not None"),
    ServedRoute("item.dep.remove.project", "work.project.dep.remove-v1", precondition="project_path is not None"),
    ServedRoute("maintain.check", "work.maintain.check"),
    ServedRoute(
        "next-work",
        "work.read.next-work",
        precondition="project_path is None",
    ),
    ServedRoute(
        "next-work.explain",
        "work.read.next-work-explain",
        precondition="project_path is None and explain",
    ),
    ServedRoute(
        "next-work.explain",
        "work.project.next-work-explain",
        precondition="project_path is not None and explain",
    ),
    ServedRoute(
        "next-work",
        "work.project.next-work",
        precondition="project_path is not None",
        notes="Same Click command as the row above; operation depends on --project.",
    ),
    ServedRoute("reservation.reserve", "work.reservation.reserve"),
    ServedRoute("reservation.touch", "work.reservation.touch"),
    ServedRoute("reservation.reassign", "work.reservation.reassign"),
    ServedRoute("reservation.release", "work.reservation.release"),
    ServedRoute("item.status", "work.lifecycle.arbitrate"),
    ServedRoute("sprint.status", "work.lifecycle.arbitrate"),
    ServedRoute("event.observation.add", "work.evidence.ingest"),
    ServedRoute("event.list", "work.read.events"),
    ServedRoute("event.add", "work.event.add"),
    ServedRoute("event.log", "work.event.add", notes="Alias for `event add`."),
    ServedRoute("item.add", "work.item.create"),
    ServedRoute("item.edit", "work.item.edit"),
    ServedRoute("item.priority", "work.item.priority"),
    ServedRoute("sprint.show", "work.read.sprint"),
    ServedRoute("sprint.show.detail", "work.read.sprint-detail"),
    ServedRoute("item.note", "work.item.note"),
    ServedRoute("item.decide", "work.decision.record"),
    ServedRoute(
        "item.show.decisions",
        "work.read.item-decisions",
        precondition="item['terminal_decision_id'] is not None",
        notes="Second read of `item show`: the terminal decision of a closed item.",
    ),
    ServedRoute("result.packet.export", "work.read.item", precondition="--archive is not given"),
    ServedRoute("result.packet.export.decisions", "work.read.item-decisions", precondition="--archive is not given"),
    ServedRoute("result.packet.export.reservations", "work.read.reservations", precondition="--archive is not given"),
    ServedRoute(
        "result.packet.export.release", "work.read.release",
        precondition="--archive is not given", notes="One read per Release a Decision or reservation names.",
    ),
    ServedRoute("item.unbound", "work.read.unbound"),
    ServedRoute("item.impact", "work.read.item", notes="One read per item in the bounded scope."),
    ServedRoute(
        "item.impact.decisions",
        "work.read.item-decisions",
        precondition="--assumption is given",
        notes="Decisions of the items that declare the assumption.",
    ),
    ServedRoute("authority.sync", "work.batch.apply"),
    ServedRoute("authority.evidence-sync.resolve", "work.run.resolve-v1", notes="Binding read before the native evidence-sync append."),
    ServedRoute("authority.evidence-sync", "work.evidence.append-v1"),
    ServedRoute("authority.proposal-sync.resolve", "work.run.resolve-v1"),
    ServedRoute("authority.proposal-sync", "work.effect.propose-v1"),
    ServedRoute("authority.proposal-sync.bound", "work.effect.propose-bound-v1", notes="Captured bound request selects the additive owner operation."),
    ServedRoute("authority.reserve-sync.resolve", "work.run.resolve-v1"),
    ServedRoute("authority.reserve-sync", "work.reservation.reserve-v1"),
    ServedRoute("authority.reserve-sync.release", "work.read.release"),
    # Agent directory and inbox (schema 25) and run continuation: served-only verbs.
    ServedRoute("agent.register", "work.agent.register-v1"),
    ServedRoute("agent.observe", "work.agent.observe-v1"),
    ServedRoute("agent.retire", "work.agent.retire-v1"),
    ServedRoute("agent.list", "work.agent.list-v1"),
    ServedRoute("agent.describe", "work.agent.describe-v1"),
    ServedRoute("message.send", "work.message.send-v1"),
    ServedRoute("message.read", "work.message.read-v1"),
    ServedRoute("message.status", "work.message.status-v1"),
    ServedRoute("message.receipt", "work.message.receipt-v1"),
    ServedRoute("message.cancel", "work.message.cancel-v1"),
    ServedRoute("run.context", "work.run.predecessor-context-v1"),
    ServedRoute("run.note", "work.session-note.write-v1"),
    ServedRoute("run.brief", "work.run.continuation-delta-v1"),
    ServedRoute(
        "run.collect-fetch",
        "work.run.continuation-delta-v1",
        notes="Bounded owner reads saved in the offline continuation collection format.",
    ),
    ServedRoute("run.diagnose", "work.run.continuation-delta-v1"),
    ServedRoute("effect.explain", "work.effect.acceptance-snapshot-v1"),
    ServedRoute("repo.list", "work.read.repositories"),
)


# Every executable Click leaf is classified here, rather than leaving served
# support to an accidental consequence of whether its callback happens to call
# ``_get_store``.  ``catalog`` commands have a Vuoro route (some select a
# route from their options); ``local`` commands are intentionally backend-free
# diagnostics; and ``unavailable`` commands must fail before any store is
# constructed.  Keep this table in lockstep with the Click tree -- the CLI
# imports it and asserts exact coverage at import time.
ServedDisposition = Literal["catalog", "local", "unavailable"]

SERVED_COMMAND_DISPOSITIONS: dict[str, ServedDisposition] = {
    "doctor": "local",
    "sprint create": "catalog",
    "sprint show": "catalog",
    "sprint status": "catalog",
    "sprint list": "catalog",
    "sprint kind": "catalog",
    "sprint backlog-seed": "unavailable",
    "item add": "catalog",
    "item edit": "catalog",
    "item priority": "catalog",
    "item show": "catalog",
    "item list": "catalog",
    "item note": "catalog",
    "item status": "catalog",
    "item decide": "catalog",
    "item unbound": "catalog",
    "item impact": "catalog",
    "item ref add": "catalog",
    "item ref list": "catalog",
    "item ref remove": "catalog",
    "item dep add": "catalog",
    "item dep list": "catalog",
    "item dep remove": "catalog",
    "event observation add": "unavailable",
    "event observation list": "unavailable",
    "event add": "catalog",
    "event log": "catalog",
    "event list": "catalog",
    # This reads only the local durable outbox and terminal-decision receipts.
    # It is the diagnostic needed to recover an ordered served sync stream;
    # unlike the other authority administration commands it never opens a
    # database backend or mutates authority state.
    "authority status": "local",
    # Per-repository rollout configuration is local state.  It must remain
    # reachable in served consumers so a named pilot can be enabled without a
    # fictitious catalog operation.
    "authority mode": "local",
    "authority submit": "unavailable",
    "authority sync": "catalog",
    "authority evidence-queue": "local",
    "authority evidence-status": "local",
    "authority evidence-sync": "catalog",
    "authority proposal-queue": "local",
    "authority proposal-status": "local",
    "authority proposal-sync": "catalog",
    "authority reserve-queue": "local",
    "authority reserve-status": "local",
    "authority reserve-sync": "catalog",
    # Reconciliation reads the served authority ledger through its dedicated
    # client and writes only local terminal receipts; it is not a catalog
    # operation and must not be rejected by the generic served guard.
    "authority reconcile": "local",
    # Composes existing owner reads plus an explicitly selected activity probe.
    "authority doctor": "local",
    "authority quarantine": "local",
    "authority rollover": "local",
    "projection-reads status": "unavailable",
    "projection-reads enable": "unavailable",
    "projection-reads disable": "unavailable",
    "sync": "unavailable",
    "takeup sweep": "unavailable",
    "takeup take": "unavailable",
    "takeup release": "unavailable",
    "takeup list": "unavailable",
    "takeup show": "unavailable",
    "maintain check": "catalog",
    "maintain sweep": "unavailable",
    "maintain carryover": "unavailable",
    "db vacuum": "unavailable",
    "db integrity": "unavailable",
    "db recover-from-remote": "unavailable",
    "export": "unavailable",
    "import": "unavailable",
    # Offline supplied read artifacts never resolve a backend.
    "result packet create": "local",
    "result packet inspect": "local",
    "result packet export": "catalog",
    "reservation reserve": "catalog",
    "reservation touch": "catalog",
    "reservation reassign": "catalog",
    "reservation release": "catalog",
    "reservation list": "catalog",
    "reservation show": "catalog",
    "reservation overlaps": "catalog",
    "handoff": "catalog",
    "agent-protocol": "local",
    "next-work": "catalog",
    "context-candidates": "catalog",
    "session resume": "unavailable",
    # The no-option form prints static command help. ``usage --context`` is
    # catalog-backed; the CLI selects that disposition from parsed options.
    "usage": "local",
    # Reads the served catalog through the same context read as ``usage --context``.
    "status": "catalog",
    "git-context": "local",
    "render": "unavailable",
    "remote-schema check": "unavailable",
    "remote-schema migrate": "unavailable",
    "remote-schema stage-maintenance-bridge": "unavailable",
    "migrate-to-remote": "unavailable",
    "remote-backfill": "unavailable",
    "repo list": "catalog",
    "agent register": "catalog",
    "agent observe": "catalog",
    "agent retire": "catalog",
    "agent list": "catalog",
    "agent describe": "catalog",
    "message send": "catalog",
    "message read": "catalog",
    "message status": "catalog",
    "message receipt": "catalog",
    "message cancel": "catalog",
    "run context": "catalog",
    "run note": "catalog",
    "run brief": "catalog",
    "run collect": "local",
    "run collect-fetch": "catalog",
    "run collect-inspect": "local",
    "run diagnose": "catalog",
    "effect explain": "catalog",
}


_ROUTES_BY_COMMAND: dict[str, tuple[ServedRoute, ...]] = {}
for _route in SERVED_COMMAND_ROUTES:
    _ROUTES_BY_COMMAND[_route.command_path] = (
        *_ROUTES_BY_COMMAND.get(_route.command_path, ()),
        _route,
    )


def routes_for(command_path: str) -> tuple[ServedRoute, ...]:
    """All routes registered for an exact command path (usually zero or one; `next-work` has two)."""

    return _ROUTES_BY_COMMAND.get(command_path, ())


# The doctor probes the catalog operations reached by normal served command
# paths.  Keep this routing metadata beside the route registry so the served
# client cannot maintain a second, drifting inventory.
_DOCTOR_PROBE_COMMAND_PATHS = (
    "identity.current",
    "usage.context",
    "context-candidates",
    "handoff",
    "handoff.record",
    "sprint.list",
    "sprint.create",
    "sprint.kind",
    "item.show",
    "item.list",
    "reservation.list",
    "reservation.show",
    "item.ref.add",
    "item.ref.list",
    "item.ref.remove",
    "item.dep.add",
    "item.dep.list",
    "item.dep.remove",
    "maintain.check",
    "next-work",
    "next-work.explain",
    "item.status",
    "sprint.status",
    "reservation.reserve",
    "reservation.touch",
    "reservation.reassign",
    "reservation.release",
    "item.note",
    "item.decide",
    "item.show.decisions",
    "item.unbound",
    "authority.sync",
    "event.list",
    "event.add",
    "item.add",
    "item.edit",
    "sprint.show",
    "sprint.show.detail",
)


def doctor_probe_operations() -> frozenset[str]:
    """Catalog operations that `sprintctl doctor` must discover."""
    return frozenset(
        spec.operation for spec in OPERATION_SPECS if spec.probe
    )


def doctor_probe_command_paths() -> tuple[str, ...]:
    """Exact route keys that contribute to the served doctor probe."""
    return _DOCTOR_PROBE_COMMAND_PATHS


def disposition_for(cli_path: str) -> ServedDisposition:
    """The served disposition for one executable Click path."""
    return SERVED_COMMAND_DISPOSITIONS[cli_path]


def classified_click_paths() -> frozenset[str]:
    """All executable paths classified by the registry."""
    return frozenset(SERVED_COMMAND_DISPOSITIONS)


def _cli_path(route_path: str) -> str:
    if route_path in {"authority.proposal-sync.resolve", "authority.proposal-sync.bound"}:
        return "authority proposal-sync"
    if route_path == "authority.evidence-sync.resolve":
        return "authority evidence-sync"
    if route_path in {"authority.reserve-sync.resolve", "authority.reserve-sync.release"}:
        return "authority reserve-sync"
    if route_path.startswith("item.dep."):
        route_path = route_path.removesuffix(".project")
    return route_path.replace(".", " ")


OPERATION_SPECS: tuple[OperationSpec, ...] = tuple(
    OperationSpec(
        command_path=route.command_path,
        cli_path=_cli_path(route.command_path),
        operation=route.operation,
        disposition=SERVED_COMMAND_DISPOSITIONS.get(
            _cli_path(route.command_path), "catalog"
        ),
        precondition=route.precondition,
        probe=route.command_path in _DOCTOR_PROBE_COMMAND_PATHS,
        notes=route.notes,
    )
    for route in SERVED_COMMAND_ROUTES
)


__all__ = [
    "ServedDisposition",
    "ServedRoute",
    "OperationSpec",
    "OPERATION_SPECS",
    "SERVED_COMMAND_DISPOSITIONS",
    "SERVED_COMMAND_ROUTES",
    "doctor_probe_operations",
    "doctor_probe_command_paths",
    "disposition_for",
    "classified_click_paths",
    "routes_for",
]
