"""The v0.3 credential-free reservation CLI."""

from __future__ import annotations

import json
from typing import Any

import click

from .. import db as _db
from .. import releases as _releases
from .. import served as _served


def _session(value: str | None) -> str:
    from ..cli_runtime import _detect_runtime_session_id

    return _detect_runtime_session_id(value) or "interactive"


@click.group("reservation")
def reservation() -> None:
    """Coordinate work with advisory reservations."""


_ACTOR_HELP = ("Reservation actor. Served mode always records the authenticated identity "
               "and defaults to it; local mode requires this option.")


@reservation.command("reserve")
@click.option("--item-id", type=str, required=True, help="Item ID or repo#id")
@click.option("--actor", default=None, help=_ACTOR_HELP)
@click.option("--session-id", default=None)
@click.option("--role", type=click.Choice(_db.RESERVATION_ROLES), default=_db.DEFAULT_RESERVATION_ROLE,
              help="Work relationship: execution, verification, or observation")
@click.option("--correlation-ref", default=None, help="ActionQ execution or receipt reference")
@click.option("--interrupt-existing", "interrupt_existing", is_flag=True, default=False,
              help="Deliberately interrupt the item's active execution reservations first")
@click.option("--expected-revision", default=None,
              help="Refuse if the item is no longer at this edit or release revision")
@click.option("--write-scope", "write_scope", multiple=True, metavar="PATTERN",
              help="Repository path or glob this work expects to change; repeat for more. "
                   "Recorded in the Release, not enforced. Needs --expected-revision and the execution role.")
@click.option("--independent-check", "independent_check", multiple=True, metavar="NAME",
              help="Check that a principal other than the worker must report before the work is accepted; "
                   "repeat for more. Served mode only. Needs --expected-revision and the execution role.")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def reserve(obj: dict[str, Any], item_id: str, actor: str | None, session_id: str | None, role: str,
            correlation_ref: str | None, interrupt_existing: bool, expected_revision: str | None,
            write_scope: tuple[str, ...], independent_check: tuple[str, ...], as_json: bool) -> None:
    """Register a reservation on a work item.

    Overlapping reservations are allowed and reported, not refused: a
    reservation is a coordination signal, not a lease.
    """
    from ..cli_runtime import _apply_scoped_id

    item_id = _apply_scoped_id(obj, item_id, field="item")
    # Sent only when given, so an ordinary reservation request is unchanged.
    basis: dict[str, Any] = {}
    if expected_revision is not None:
        basis["expected_revision"] = expected_revision
    contract: dict[str, Any] = {}
    if write_scope:
        contract["write_scope"] = list(write_scope)
    if independent_check:
        contract["verification_profile"] = _releases.INDEPENDENT_PROFILE
        contract["evidence_obligations"] = sorted(set(independent_check))
    if contract:
        if expected_revision is None or role != "execution":
            option = "--write-scope" if write_scope else "--independent-check"
            raise click.UsageError(f"{option} requires --expected-revision and the execution role")
        try:
            basis["acceptance_contract"] = _releases.normalize_acceptance_contract(
                {**_releases.DEFAULT_ACCEPTANCE_CONTRACT, **contract})
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    served = _served_result(obj, "work.reservation.reserve", {"item_id": item_id, "actor": actor, "session_id": _session(session_id), "role": role, "correlation_ref": correlation_ref, "interrupt_existing": interrupt_existing, **basis}, bind_actor=True)
    if served is not None:
        _echo(served["reservation"], as_json)
        return
    actor = _require_local_actor(actor)
    conn, _ = _db_store(obj)
    try:
        row = _db.reserve(conn, item_id, actor=actor, session_id=_session(session_id), role=role,
                          correlation_ref=correlation_ref, interrupt_existing=interrupt_existing, **basis)
    except (_db.ReservationConflict, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    _echo(row, as_json)


@reservation.command("touch")
@click.option("--id", "reservation_id", type=int, required=True)
@click.option("--session-id", default=None)
@click.option("--correlation-ref", default=None)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def touch(obj, reservation_id, session_id, correlation_ref, as_json) -> None:
    served = _served_result(obj, "work.reservation.touch", {"reservation_id": reservation_id, "session_id": _session(session_id), "correlation_ref": correlation_ref})
    if served is not None:
        _echo(served["reservation"], as_json)
        return
    conn, _ = _db_store(obj)
    try:
        row = _db.touch_reservation(conn, reservation_id, session_id=_session(session_id), correlation_ref=correlation_ref)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    _echo(row, as_json)


@reservation.command("reassign")
@click.option("--id", "reservation_id", type=int, required=True)
@click.option("--actor", default=None, help=_ACTOR_HELP)
@click.option("--session-id", required=True)
@click.option("--correlation-ref", default=None)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def reassign(obj, reservation_id, actor, session_id, correlation_ref, as_json) -> None:
    served = _served_result(obj, "work.reservation.reassign", {"reservation_id": reservation_id, "actor": actor, "session_id": session_id, "correlation_ref": correlation_ref}, bind_actor=True)
    if served is not None:
        _echo(served["reservation"], as_json)
        return
    actor = _require_local_actor(actor)
    conn, _ = _db_store(obj)
    try:
        row = _db.reassign_reservation(conn, reservation_id, actor=actor, session_id=session_id, correlation_ref=correlation_ref)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    _echo(row, as_json)


@reservation.command("release")
@click.option("--id", "reservation_id", type=int, required=True)
@click.option("--actor", default=None,
              help="Releasing actor. Served mode always records the authenticated identity.")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def release(obj, reservation_id, actor, as_json) -> None:
    served = _served_result(obj, "work.reservation.release", {"reservation_id": reservation_id, "actor": actor}, bind_actor=True)
    if served is not None:
        _echo(served["reservation"], as_json)
        return
    conn, _ = _db_store(obj)
    try:
        row = _db.release_reservation(conn, reservation_id, actor=actor)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    _echo(row, as_json)


@reservation.command("list")
@click.option("--item-id", type=str, default=None, help="Item ID or repo#id")
@click.option("--active-only/--all", default=True)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def list_(obj, item_id, active_only, as_json) -> None:
    from ..cli_runtime import _apply_scoped_id

    if item_id is not None:
        item_id = _apply_scoped_id(obj, item_id, field="item")
    served = _served_result(obj, "work.read.reservations", {"item_id": item_id, "active_only": active_only})
    if served is not None:
        _echo(served["reservations"], as_json)
        return
    conn, _ = _db_store(obj)
    rows = _db.list_reservations(conn, work_item_id=item_id, active_only=active_only)
    _echo(rows, as_json)


@reservation.command("show")
@click.option("--id", "reservation_id", type=int, required=True)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def show(obj, reservation_id, as_json) -> None:
    served = _served_result(obj, "work.read.reservation", {"reservation_id": reservation_id})
    if served is not None:
        _echo(served["reservation"], as_json)
        return
    conn, _ = _db_store(obj)
    row = _db.get_reservation(conn, reservation_id)
    if row is None:
        raise click.ClickException(f"Reservation #{reservation_id} not found")
    _echo(_releases.annotate_reservations([row], lambda digest: _db.get_release(conn, digest))[0], as_json)


@reservation.command("overlaps")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_obj
def overlaps(obj, as_json) -> None:
    """Report active execution reservations whose declared write scopes overlap.

    Compares the reservations of this tracker repository only, and lists the
    ones whose scope is unknown. It reports and refuses nothing.
    """
    from ..cli_runtime import _served_config_or_none

    config = _served_config_or_none(obj)
    if config is None:
        conn, _ = _db_store(obj)
        result = _db.write_scope_overlaps(conn, home=obj["backend_config"].repo_id)
    else:
        from ..cli_runtime import _resolved_context, _run_served, _served_operation_unavailable

        result = _run_served("reservation overlaps", _served.read_write_scope_overlaps, config.served_profile,
                             repo_id=config.repo_id, resolved_context=_resolved_context(config))
        if result is None:
            _served_operation_unavailable(
                "reservation overlaps",
                replacement="The server is older than this command: it does not offer "
                            "work.read.write-scope-overlaps.",
            )
    if as_json:
        click.echo(json.dumps(result, indent=2))
        return
    click.echo(_render_overlaps(result))


def _holder(holder: dict[str, Any]) -> str:
    return f"reservation #{holder['id']} (item #{holder['item_id']}, {holder['actor']})"


def _render_overlaps(result: dict[str, Any]) -> str:
    lines = [f"Declared write scopes compared: {result['reservations_compared']} active execution "
             f"reservation(s), {len(result['overlaps'])} overlapping pair(s)."]
    for found in result["overlaps"]:
        first, second = found["reservations"]
        same = "  [same item]" if found["same_item"] else ""
        lines.append(f"  {_holder(first)} and {_holder(second)}{same}")
        lines += [f"    {a}  <>  {b}" for a, b in found["patterns"]]
        more = found["pattern_pairs"] - len(found["patterns"])
        if more:
            lines.append(f"    and {more} more pattern pair(s)")
    if result["pairs_not_compared"]:
        lines.append(f"INCOMPLETE: {result['pairs_not_compared']} reservation pair(s) were not compared "
                     "because the work limit was reached. They may overlap.")
    if result["unknown_scope"]:
        lines.append("Scope unknown, so not compared:")
        lines += [f"  {_holder(holder)}: {holder['reason']}" for holder in result["unknown_scope"]]
    lines.append("This reports declarations. It refuses nothing.")
    return "\n".join(lines)


def _db_store(obj):
    conn = obj.get("conn")
    if conn is None:
        conn = _db.get_connection()
        _db.init_db(conn)
        obj["conn"] = conn
    return conn, _db


def _require_local_actor(actor: str | None) -> str:
    if actor is None:
        raise click.UsageError("--actor is required outside served mode.")
    return actor


def _served_result(obj: dict[str, Any], operation: str, arguments: dict[str, Any], *,
                   bind_actor: bool = False) -> dict | None:
    """Keep served reservation commands out of SQLite and direct PostgreSQL."""
    from ..cli_runtime import _served_config_or_none

    config = _served_config_or_none(obj)
    if config is None:
        return None
    assert config.served_profile is not None and config.repo_id is not None
    # Reservation commands are registered without the runtime table the other
    # served commands get, so this call used to reach vuoro_client directly and
    # a rejection escaped as a Python traceback.  A correct server-side refusal
    # -- "actor-mismatch: reservation actor must match the authenticated
    # identity" -- should read like every other served failure.  Imported here
    # rather than at module scope: cli_runtime imports this package.
    from ..cli_runtime import _run_served

    label = f"{operation.rsplit('.', 1)[-1]} reservation"
    if bind_actor:
        # The served authority binds reservation actors to the authenticated
        # identity and refuses anything else with actor-mismatch. Resolve that
        # identity up front -- as ``sprint status`` and ``item status`` do --
        # so an omitted --actor defaults to it and a different one is reported
        # and ignored instead of guessed at (agentops #2422).
        identity = _run_served(label, _served.identity_current, config.served_profile,
                               repo_id=config.repo_id)
        authenticated_actor = identity["actor"]
        given = arguments.get("actor")
        if given is not None and given != authenticated_actor:
            click.echo(
                f"Note: served mode records the authenticated identity "
                f"({authenticated_actor}); --actor {given!r} was not sent and is ignored.",
                err=True,
            )
        arguments = {**arguments, "actor": authenticated_actor}

    return _run_served(
        label,
        _served.reservation_operation,
        config.served_profile,
        operation,
        arguments,
        repo_id=config.repo_id,
    )


def _echo(value, as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps(value, indent=2, sort_keys=True))
    elif isinstance(value, list):
        for row in value:
            click.echo(f"#{row['id']} item #{row['work_item_id']} {row['actor']} {row['state']}")
    else:
        click.echo(f"Reservation #{value['id']} on item #{value['work_item_id']}: {value['state']}")
        if value.get("release_digest"):
            # Commits delivering this reservation's release carry it as a
            # ``Vuoro-Release:`` trailer (harvested at sync).
            click.echo(f"  release: {value['release_digest']}")
            click.echo(f"  commit trailer: Vuoro-Release: {value['release_digest']}")
        for warning in value.get("warnings") or []:
            click.echo(f"  warning: {warning}")
        for other in value.get("conflicting_reservations") or []:
            click.echo(
                f"  conflict: reservation #{other['id']} {other['role']} held by "
                f"{other['actor']} (session {other['session_id']}) is also active"
            )
        if value.get("conflict_severity") == "warning":
            click.echo("  warning: two sessions are executing this item; coordinate before editing.")


def register(root: click.Group) -> None:
    root.add_command(reservation)
