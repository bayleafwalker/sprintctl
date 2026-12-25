import json
import os
import re
import secrets
import sqlite3
import socket
import stat
import subprocess
import sys
import time
import uuid
from functools import wraps
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, TextIO
from urllib.parse import urlsplit

import click

from .. import __version__
from .. import application as _application
from .. import backend as _backend
from .. import orientation as _orientation
from .. import cli_help as _cli_help
from .. import authority as _authority
from .. import authority_config as _authority_config
from .. import commands as _commands
from .. import context_candidates as _context_candidates
from .. import context_contract as _context_contract
from .. import contracts as _contracts
from .. import dispatchcore as _dispatchcore
from .. import db as _db
from .. import reservation as _reservation
from .. import reservation_policy as _reservation_policy
from .. import review_handoff as _review
from .. import debug_diagnostics as _debug_diagnostics
from .. import doctor as _doctor
from .. import maintain as _maintain
from .. import observations as _observations
from .. import outbox as _outbox
from .. import pg as _pg
from .. import project as _project
from .. import projection as _projection
from .. import projection_reads as _projection_reads
from .. import served as _served
from .. import served_routes as _served_routes
from .. import sync as _sync
from ..cli_support import URL_ARGUMENT_WARNING, _redacted_postgres_error, postgres_url_advice
from ..render import render_sprint_doc

def _target(config) -> str:
    """Local database path, or the credential-free backend target."""
    return _orientation.db_label() if config.mode == "local" else _backend_target(config)


def _echo_handoff_plan(sid, dest, content, target) -> None:
    where = "stdout" if dest == "-" else f"{dest} ({'exists, would be overwritten' if os.path.exists(dest) else 'new file'})"
    click.echo(f"dry run: would write {len(content.encode())} bytes to {where}")
    click.echo(f"dry run: would record a handoff-generated event on sprint #{sid} at {target}")
    click.echo("nothing written, nothing recorded")


def _local_read_failure(path, exc: sqlite3.Error) -> click.ClickException:
    """A fixed reason; SQLite's own text can quote the file or a statement."""
    text = str(exc)
    reason = next((reason for part, reason in (
        ("not a database", "the file is not a SQLite database"),
        ("malformed", "the file is damaged"),
        ("locked", "another process has locked it"),
        ("no such", "a table or column is missing"),
        ("readonly", "its directory is read-only, and SQLite needs a -shm file there to read a database in WAL mode"),
        ("unable to open", "the file cannot be opened"),
    ) if part in text), "the read failed")
    return click.ClickException(f"cannot read the local database at {path}: {reason} ({type(exc).__name__})")


def _open_local_read_only(obj) -> sqlite3.Connection:
    """The local store in one read transaction, on a connection that cannot write.

    ``_get_store`` initializes and upgrades the database, so a review does not
    use it.
    """
    path = _db.get_db_path()
    if not path.is_file():
        raise click.ClickException(f"no local database at {path}")
    try:
        conn = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro", uri=True, **_debug_diagnostics.connect_options(obj)
        )
        click.get_current_context().call_on_close(conn.close)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        row = conn.execute("SELECT version FROM schema_version").fetchone()
    except sqlite3.Error as exc:
        raise _local_read_failure(path, exc) from None
    version = row[0] if row else None
    if isinstance(version, int) and version > _db.CURRENT_SCHEMA_VERSION:
        raise click.ClickException(
            f"the local database has schema {version}; this sprintctl reads {_db.CURRENT_SCHEMA_VERSION}. Upgrade sprintctl."
        )
    if version != _db.CURRENT_SCHEMA_VERSION:
        raise click.ClickException(
            f"the local database has schema {version}; this sprintctl reads {_db.CURRENT_SCHEMA_VERSION}. "
            "A review never upgrades it. Run 'sprintctl sprint list' to upgrade it, then retry."
        )
    _debug_diagnostics.capture_local(obj, conn, path)
    return conn


def _served_review_facts(config, sprint_id: int) -> dict[str, Any]:
    """Compose the review from existing owner reads; several reads, no snapshot."""
    context = _resolved_context(config)

    def read(calls):
        results = _run_served(
            "handoff", _served.read_many, config.served_profile, calls,
            repo_id=config.repo_id, resolved_context=context,
        )
        if any(result is not None and result["repo_id"] != config.repo_id for result in results):
            raise click.ClickException(f"the owner answered for a repository other than {config.repo_id}")
        return results

    sprint, listing = read([
        ("work.read.sprint", {"sprint_id": sprint_id}),
        ("work.read.items", {"sprint_id": sprint_id, "status": "done"}),
    ])
    if sprint is None or listing is None:
        return {"sprint": None}
    items = listing["items"]
    ids = [item["id"] for item in items]
    found = read([
        (operation, {"item_id": item_id})
        for operation in ("work.read.item", "work.read.item-decisions") for item_id in ids
    ])
    entries = {ident: entry for ident, entry in zip(ids, found) if entry is not None}
    decisions = {
        ident: result["decisions"] for ident, result in zip(ids, found[len(ids):]) if result is not None
    }
    digests = sorted({
        row["release_digest"] for rows in decisions.values() for row in rows if row["release_digest"]
    })
    releases = dict(zip(digests, read([
        ("work.read.release", {"release_digest": digest}) for digest in digests
    ])))
    return {"sprint": sprint["sprint"], "items": items, "entries": entries,
            "decisions": decisions, "read_release": releases.get}


def _local_review_facts(conn: sqlite3.Connection, sprint_id: int) -> dict[str, Any]:
    sprint = _db.get_sprint(conn, sprint_id)
    if sprint is None:
        return {"sprint": None}
    items = _db.list_work_items(conn, sprint_id=sprint_id, status="done")
    events: dict[int, list[dict]] = {item["id"]: [] for item in items}
    for event in _db.list_events(conn, sprint_id):
        if event["work_item_id"] in events:
            events[event["work_item_id"]].append(event)

    def read_release(digest):
        release = _db.get_release(conn, digest)
        return release and {"release": release, "commits": _db.list_release_commits(conn, digest)}

    return {
        "sprint": sprint, "items": items,
        "entries": {ident: {"refs": _db.list_refs(conn, ident), "events": rows} for ident, rows in events.items()},
        "decisions": {ident: _db.list_decisions(conn, ident) for ident in events},
        "read_release": read_release,
    }


def _review_bundle(obj, sprint_id) -> dict[str, Any]:
    config = _served_config_or_none(obj)
    if config is not None:
        facts = _served_review_facts(config, sprint_id)
    else:
        config = obj["backend_config"]
        facts = _local_review_facts(_open_local_read_only(obj), sprint_id)
    if facts["sprint"] is None:
        raise click.ClickException(f"Sprint #{sprint_id} not found in repository {config.repo_id or 'unknown'}.")
    return _review.build_review_bundle(
        repo_id=config.repo_id, backend=config.mode, atomic=config.mode == "local",
        version=__version__, generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        **facts,
    )


def _review_handoff(obj, sprint_id, output_path, fmt, dry_run) -> None:
    try:
        bundle = _review_bundle(obj, sprint_id)
    except sqlite3.Error as exc:
        raise _local_read_failure(_db.get_db_path(), exc) from None
    content = _review.render_review_text(bundle) if fmt == "text" else json.dumps(bundle, indent=2, default=str)
    if dry_run:
        where = "stdout" if output_path in (None, "-") else output_path
        click.echo(f"dry run: would write {len(content.encode())} bytes to {where}; review mode records nothing")
        return
    if output_path in (None, "-"):
        click.echo(content)
        return
    try:
        with open(output_path, "w", encoding="utf-8") as fh:
            fh.write(content + "\n")
    except OSError as exc:
        raise click.ClickException(f"cannot write {output_path}: {exc.strerror}") from exc
    click.echo(f"Review handoff for sprint #{sprint_id} written to {output_path}; nothing recorded")


@click.command("handoff")
@click.option(
    "--mode", default="execution", show_default=True, type=click.Choice(["execution", "review"]),
    help="execution: resume the work. review: read-only record of completed items, to stdout by default",
)
@click.option("--sprint-id", type=int, default=None, help="Sprint ID (defaults to active)")
@click.option("--output", "output_path", default=None, help="Output file path (default: handoff-N.json or handoff-N.txt)")
@click.option("--events", "events_limit", type=int, default=50, help="Recent events to include (default: 50)")
@click.option(
    "--format", "fmt",
    default="json",
    type=click.Choice(["json", "text"]),
    help="Output format: json (default) or text (human-readable summary)",
)
@click.option("--dry-run", is_flag=True, default=False, help="Print what would be written and recorded; change nothing")
@click.pass_obj
def handoff_cmd(obj, mode, sprint_id, output_path, events_limit, fmt, dry_run) -> None:
    """Write a handoff bundle (records an event).

    Writes handoff-N.json (or .txt) into the current directory, overwriting
    any existing file, and records a handoff-generated event on the sprint in
    the active backend (the shared one in served mode). --dry-run does neither.

    Use --format text for a human-readable summary suitable for LLM context injection.
    Use --format json (default) for a machine-parseable bundle.
    Pass --output - to write to stdout regardless of format.

    --mode review needs --sprint-id. It lists completed items with their
    decisions, releases, refs and notes, says what is missing, and records
    nothing. It writes a file only when --output names one.
    """
    if mode == "review":
        if sprint_id is None:
            raise click.UsageError("--mode review requires --sprint-id")
        source = click.get_current_context().get_parameter_source("events_limit")
        if source is not click.core.ParameterSource.DEFAULT:
            raise click.UsageError("--events does not apply to --mode review")
        _review_handoff(obj, sprint_id, output_path, fmt, dry_run)
        return
    config = _served_config_or_none(obj)
    if config is not None:
        bundle = _run_served("handoff", _served.read_handoff, config.served_profile,
            repo_id=config.repo_id, sprint_id=sprint_id, events_limit=events_limit,
            git_context=_detect_git_context(), resolved_context=_resolved_context(config))
        sid = bundle["sprint"]["id"]
        content = _render_handoff_text(bundle) if fmt == "text" else json.dumps(bundle, indent=2)
        ext = ".txt" if fmt == "text" else ".json"
        dest = output_path or f"handoff-{sid}{ext}"
        if dry_run:
            _echo_handoff_plan(sid, dest, content, _target(config))
            return
        if dest == "-":
            click.echo(content)
        else:
            with open(dest, "w") as fh:
                fh.write(content)
                if not content.endswith("\n"):
                    fh.write("\n")
        try:
            _served.handoff_record(config.served_profile, repo_id=config.repo_id,
                sprint_id=sid, bundle=bundle)
        except Exception as error:
            click.echo(f"Handoff bundle written, but served recording is unconfirmed: {_served_failure_detail(error)}", err=True)
            raise click.exceptions.Exit(1) from None
        if dest != "-":
            click.echo(f"Handoff bundle for sprint #{sid} written to {dest}")
        return
    store, m = _get_store(obj)
    if sprint_id is not None:
        s = m.get_sprint(store, sprint_id)
    else:
        s = _resolve_implicit_sprint(store, m=m)
    if s is None:
        click.echo("No sprint found. Use --sprint-id to specify one.", err=True)
        sys.exit(1)
    sid = s["id"]
    bundle = _build_handoff_bundle(store, s, events_limit, m=m)

    if fmt == "text":
        content = _render_handoff_text(bundle)
        ext = ".txt"
    else:
        content = json.dumps(bundle, indent=2)
        ext = ".json"

    dest = output_path or f"handoff-{sid}{ext}"
    if dry_run:
        _echo_handoff_plan(sid, dest, content, _target(obj["backend_config"]))
        return
    if dest == "-":
        click.echo(content)
        _record_handoff_generated(store, sid, bundle, m=m)
        return
    with open(dest, "w") as fh:
        fh.write(content)
        if not content.endswith("\n"):
            fh.write("\n")
    _record_handoff_generated(store, sid, bundle, m=m)
    click.echo(f"Handoff bundle for sprint #{sid} written to {dest}")


@click.command("agent-protocol")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON")
def agent_protocol_cmd(as_json) -> None:
    """Print the credential-free reservation protocol for agent consumption."""
    local_status_command = (
        "sprintctl item status --id <item_id> --status active|done|blocked "
        "--actor <name> --expected-revision <revision>"
    )
    served_status_command = (
        "sprintctl item status --id <item_id> --status active|done|blocked --json"
    )
    protocol = {
        "sprintctl_agent_protocol_version": "3",
        "reservation_model": {
            "ownership_proof": None,
            "exclusive": False,
            "conflict_policy": (
                "Overlapping reservations are recorded and reported, never refused. "
                "Two active execution reservations on one item are a warning to "
                "coordinate, not an error, and interrupting another session is a "
                "separate explicit act: reservation reserve --interrupt-existing."
            ),
            "activity": (
                "last_activity_at advances implicitly on successful item-scoped "
                "mutations attributed to the reservation's session; "
                "'reservation touch' stays available for work done outside sprintctl. "
                "There is no heartbeat and nothing lapses."
            ),
            **_reservation_policy.describe(),
            "roles": list(_reservation.ROLES)},
        "takeup_model": {
            "description": (
                "Sprint-level takeup is an append-only visibility signal, not ownership proof. "
                "Use it to mark which actors are actively looking at or operating on a sprint."
            ),
            "event_types": ["sprint-taken-up", "sprint-released"],
            "commands": {
                "take": (
                    "sprintctl takeup take --sprint-id <id> --actor <name> "
                    "[--instance-id <uuid>] [--context TEXT] [--force] [--json]"
                ),
                "release": (
                    "sprintctl takeup release --sprint-id <id> --actor <name> "
                    "[--instance-id <uuid>] [--reason TEXT] [--json]"
                ),
                "inspect": "sprintctl takeup list [--sprint-id <id>] [--all-history] [--json]",
            },
            "proof_note": "Takeup and reservations are advisory coordination signals; neither authorizes mutation.",
        },
        "lifecycle": {
            "1_startup": {
                "description": "Reserve the item before beginning work.",
                "command": (
                    "sprintctl reservation reserve --item-id <id> --actor <name> "
                    "[--session-id <env-session-id>] [--correlation-ref <actionq-ref>] --json"
                ),
                "store": "Save reservation_id only; no token or recovery secret exists.",
            },
            "2_activity": {
                "description": "Touch activity when useful; there is no lease or heartbeat requirement.",
                "command": "sprintctl reservation touch --id <reservation_id> [--session-id <id>]",
            },
            "3_status_transition": {
                "description": "Transition item status using the command for the selected backend.",
                # Keep the v3 command field as the existing direct-local alias.
                "command": local_status_command,
                "command_backend": "local",
                "backend_commands": {
                    "local": local_status_command,
                    "served": served_status_command,
                },
                "note": (
                    "Direct local mode requires the current status_revision through "
                    "--expected-revision. Served mode uses the authenticated actor "
                    "and carries its immutable basis; do not pass --expected-revision "
                    "or an actor override. Neither command gains authority from a reservation."
                ),
            },
            "4_handoff": {
                "description": "Reassign the advisory reservation to an incoming session when work continues.",
                "command": (
                    "sprintctl reservation reassign --id <reservation_id> --actor <next-agent-name> "
                    "--session-id <next-session-id> --json"
                ),
            },
            "5_release": {
                "description": "Release the reservation when work is complete and no reassignment is needed.",
                "command": "sprintctl reservation release --id <reservation_id> --actor <name>",
            },
        },
        "session_resumption": {
            "description": "If context is lost, list reservations and reassign or reserve as appropriate.",
            "command": "sprintctl reservation list --all --json",
            "recovery": "Reservations contain no recoverable credential.",
        },
        "shutdown_checklist": [
            "For each active reservation: reassign to the next session OR release.",
            "Run 'sprintctl handoff' to write a bundle for the incoming session.",
        ],
        "environment_hints": {
            "SPRINTCTL_RUNTIME_SESSION_ID": "Set to your runtime session ID (auto-detected from CODEX_THREAD_ID).",
            "SPRINTCTL_INSTANCE_ID": "Optional session metadata only; never a credential.",
            "SPRINTCTL_DB": "Override the database path (default: ~/.sprintctl/sprintctl.db).",
        },
    }
    if as_json:
        click.echo(json.dumps(protocol, indent=2))
        return

    click.echo("=== sprintctl Agent Reservation Protocol ===\n")
    click.echo("Ownership proof: none (reservations are advisory)\n")
    click.echo("Sprint takeup:")
    click.echo(f"  {protocol['takeup_model']['description']}")
    click.echo(f"  $ {protocol['takeup_model']['commands']['take']}")
    click.echo(f"  $ {protocol['takeup_model']['commands']['release']}")
    click.echo("")
    click.echo("Lifecycle steps:")
    for step, info in protocol["lifecycle"].items():
        click.echo(f"\n  {step}: {info['description']}")
        if "backend_commands" in info:
            for backend, command in info["backend_commands"].items():
                click.echo(f"    [{backend}] $ {command}")
        else:
            click.echo(f"    $ {info['command']}")
        for key in ("store", "frequency", "note", "coordinator_note"):
            if key in info:
                click.echo(f"    [{key}] {info[key]}")
    click.echo("\nSession resumption:")
    click.echo(f"  $ {protocol['session_resumption']['command']}")
    click.echo(f"  {protocol['session_resumption']['recovery']}")
    click.echo("\nShutdown checklist:")
    for item in protocol["shutdown_checklist"]:
        click.echo(f"  - {item}")
    click.echo("\nEnvironment variables:")
    for var, desc in protocol["environment_hints"].items():
        click.echo(f"  {var}: {desc}")


def _extract_next_action(detail: str | None) -> str | None:
    """Pull a visible ``next_action: ...`` segment out of a checkpoint detail.

    Checkpoint details are free-text and often long; next_action is the one
    piece a successor session must not have to hunt for mid-paragraph, so it
    is surfaced separately (agentops#2475).
    """
    if not detail:
        return None
    marker = "next_action:"
    idx = detail.find(marker)
    if idx == -1:
        return None
    tail = detail[idx:]
    end_candidates = [i for i in (tail.find("\n"), tail.find(";")) if i != -1]
    if end_candidates:
        tail = tail[: min(end_candidates)]
    return tail.strip()


def _echo_checkpointed_unacked_section(checkpoints: list[dict]) -> None:
    """Render the checkpointed_unacked bucket the same way ready items render.

    2450-S6c (agentops#2475): the branch/sha/next_action a successor needs to
    pick up an interrupted item, so a plain `next-work` read carries the same
    pickup evidence as the runbook's "Interrupted items" step already
    documents for the --explain --json path.

    The table only ever carries the short fields (ID/TITLE/BRANCH/SHA);
    checkpoint ``detail`` text is free-form, often 1000+ characters and
    multi-line, so it is rendered as indented continuation lines beneath the
    table instead of a table column -- the same convention
    `_render_next_work_explained_text` uses for per-item ``refs`` text.
    """
    click.echo(f"Checkpointed unacked items ({len(checkpoints)}):")
    rows: list[list[str]] = []
    for checkpoint in checkpoints:
        rows.append(
            [
                f"#{checkpoint['item_id']}",
                checkpoint.get("title") or "-",
                checkpoint.get("branch") or "-",
                checkpoint.get("sha") or "-",
            ]
        )
    for line in _render_table(["ID", "TITLE", "BRANCH", "SHA"], rows):
        click.echo(f"  {line}")

    click.echo("  Next action:")
    has_next_action = False
    without_next_action: list[dict] = []
    for checkpoint in checkpoints:
        next_action = _extract_next_action(checkpoint.get("detail"))
        if next_action:
            has_next_action = True
            click.echo(f"    #{checkpoint['item_id']}  {next_action}")
        else:
            without_next_action.append(checkpoint)
    if without_next_action:
        ids = ", ".join(f"#{checkpoint['item_id']}" for checkpoint in without_next_action)
        if has_next_action:
            click.echo(f"    (no next_action: {ids})")
        else:
            click.echo(f"    (none — no checkpoint detail names a next_action: {ids})")

    click.echo("  Detail:")
    for checkpoint in checkpoints:
        detail = checkpoint.get("detail")
        if not detail:
            click.echo(f"    #{checkpoint['item_id']}  (none)")
            continue
        for detail_line in detail.splitlines():
            click.echo(f"    #{checkpoint['item_id']}  {detail_line}")


def _served_reservation_holders(config, sprint_id: int) -> dict[int, dict]:
    """Best-effort item -> active reservation map for marking served ready lists."""
    try:
        snapshot = _served.read_context(config.served_profile, repo_id=config.repo_id, sprint_id=sprint_id)
    except Exception:  # noqa: BLE001 - marking is advisory; never fail the list
        return {}
    return _orientation.reserved_by(snapshot)


def _echo_denials(ready) -> None:
    for line in _dispatchcore.denial_lines(ready):
        click.echo(f"  Not admissible for dispatch: {line}")


def _served_project_explain(config, sprint_id, context, *, as_json: bool) -> None:
    result = _run_served(
        "project next-work --explain",
        _served.project_next_work_explain,
        config.served_profile,
        sprint_id=sprint_id,
        resolved_context=context,
    )
    if any(row.get("status") != "unavailable" and "next_work" not in row for row in result["repositories"]):
        _served_operation_unavailable(
            "project next-work --explain",
            replacement="The server is older than this command: it sends no explanation per repository.",
        )
    if as_json:
        click.echo(json.dumps(result, indent=2))
        return
    click.echo(f"Project {result['project_id']}")
    for entry in result["repositories"]:
        click.echo(f"\n=== {entry['origin_repo']} ===")
        if entry.get("status") == "unavailable":
            click.echo(f"  Unavailable: {entry['message']}")
        else:
            click.echo(_render_next_work_explained_text(entry["next_work"]))
    click.echo(_render_resolved_context(context))


def _echo_waiting_on_other_repositories(result) -> None:
    for row in result.get("waiting_on_other_repositories", ()):
        refs = ", ".join(
            view["ref"] or "an item in a repository you cannot read"
            for view in row["unresolved_remote_blockers"]
        )
        click.echo(f"  Not ready: #{row['id']} {row['title']} waits on {refs}")


@click.command("next-work")
@click.option("--sprint-id", type=str, default=None, help="Sprint ID or repo#id (defaults to active)")
@click.option(
    "--project",
    "project_path",
    type=click.Path(path_type=Path),
    is_flag=False,
    flag_value=Path("."),
    help="Union backlog repositories from project.toml (a directory resolves upward).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON")
@click.option(
    "--explain",
    is_flag=True,
    default=False,
    help="Include exclusion reasons, conflicts, and next_action (detailed in --json mode).",
)
@click.option(
    "--include-checkpoints/--no-include-checkpoints",
    default=True,
    help=(
        "Include the checkpointed_unacked bucket: items with an unacknowledged "
        "lane.checkpoint note (branch, sha, next_action) that a session should pick up."
    ),
)
@click.pass_obj
def next_work_cmd(obj, sprint_id, project_path, as_json, explain, include_checkpoints) -> None:
    """Suggest pending items that are ready to start (no unresolved blocking deps).

    Items are listed by priority (p1 first), then creation order. Items blocked
    by incomplete predecessors are excluded; items with an active reservation
    are listed but marked [reserved: actor].
    """
    if sprint_id is not None:
        sprint_id = _apply_scoped_id(obj, sprint_id, field="sprint")
    config = _served_config_or_none(obj)
    if config is not None:
        context = _resolved_context(config)
        if explain:
            if project_path is not None:
                _served_project_explain(config, sprint_id, context, as_json=as_json)
                return
            payload = _run_served(
                "next-work --explain",
                _served.read_next_work_explain,
                config.served_profile,
                repo_id=config.repo_id,
                sprint_id=sprint_id,
                resolved_context=context,
            )
            if as_json:
                click.echo(json.dumps(payload, indent=2))
            else:
                click.echo(_render_next_work_explained_text(payload))
                click.echo(_render_resolved_context(context))
            return
        if project_path is None:
            result = _run_served(
                "next-work",
                _served.read_next_work,
                config.served_profile,
                repo_id=config.repo_id,
                sprint_id=sprint_id,
                resolved_context=context,
            )
            s = result["sprint"]
            ready = result["ready_items"]
            if as_json:
                click.echo(json.dumps(ready, indent=2))
                return
            if not ready:
                click.echo(f"No pending items ready to start in sprint #{s['id']} ({s['name']}).")
                _echo_waiting_on_other_repositories(result)
                click.echo(_render_resolved_context(context))
                return
            click.echo(f"Ready to start in sprint #{s['id']} ({s['name']}):")
            rows: list[list[str]] = []
            held = _served_reservation_holders(config, s["id"])
            for it in ready:
                assignee = it.get("assignee") or "-"
                rows.append(
                    [f"#{it['id']}", _format_priority(it), it["track_name"], assignee,
                     it["title"] + _orientation.reserved_tag(held.get(it["id"]))]
                )
            for line in _render_table(["ID", "PRI", "TRACK", "ASSIGNEE", "TITLE"], rows):
                click.echo(f"  {line}")
            _echo_denials(ready)
            _echo_waiting_on_other_repositories(result)
            click.echo(_render_resolved_context(context))
            return

        result = _run_served(
            "project next-work",
            _served.project_next_work,
            config.served_profile,
            sprint_id=sprint_id,
            resolved_context=context,
        )
        ready_items = result["ready_items"]
        repositories = result["repositories"]
        if as_json:
            click.echo(json.dumps(ready_items, indent=2))
            return
        click.echo(f"Project {result['project_id']}")
        for entry in repositories:
            repo_id = entry["origin_repo"]
            click.echo(f"\n=== {repo_id} ===")
            sprint_row = entry["sprint"]
            tagged_ready = entry["ready_items"]
            if not tagged_ready:
                click.echo(
                    f"No pending items ready to start in sprint #{sprint_row['id']} "
                    f"({sprint_row['name']})."
                )
                _echo_waiting_on_other_repositories(entry)
                continue
            rows = []
            for item_row in tagged_ready:
                rows.append(
                    [
                        f"#{item_row['id']}",
                        _format_priority(item_row),
                        item_row["track_name"],
                        item_row.get("assignee") or "-",
                        item_row["title"],
                    ]
                )
            for line in _render_table(["ID", "PRI", "TRACK", "ASSIGNEE", "TITLE"], rows):
                click.echo(f"  {line}")
            _echo_denials(tagged_ready)
            _echo_waiting_on_other_repositories(entry)
        click.echo(_render_resolved_context(context))
        return

    if project_path is None:
        store, m = _get_store(obj)
        if sprint_id is not None:
            s = m.get_sprint(store, sprint_id)
            if s is None:
                click.echo(f"Sprint #{sprint_id} not found.", err=True)
                sys.exit(1)
        else:
            s = _resolve_implicit_sprint(store, m=m)
            if s is None:
                _orientation.no_active_sprint()
        ready = _dispatchcore.assess(m, store, m.get_ready_items(store, s["id"]))
        payload = None
        # next-work suggestions require current item/dependency state, which
        # the cached projection never materializes (only observation events
        # are mirrored) -- always backend-sourced; only freshness disclosure
        # is flag-gated here, same rationale as item_list.
        projection_status = _projection_surface_status(_projection_health(), supported=False)
        if explain:
            payload = _collect_next_work_explained_payload(
                conn=store,
                sprint=s,
                now=datetime.now(timezone.utc),
                m=m,
                repo_id=None,
            )
            payload["projection"] = projection_status
        # Interrupted items surface here too (2450-S6c, agentops#2475): a plain
        # `next-work` read is the same audience as --explain --json for a
        # session picking its next item, so it must not require the explain
        # path just to see an unacked lane.checkpoint note.
        checkpoints: list[dict] = []
        if include_checkpoints and not explain:
            checkpoints = _application._checkpointed_unacked_items(
                m, store, s["id"], datetime.now(timezone.utc)
            )
        if as_json:
            if explain:
                click.echo(json.dumps(payload, indent=2))
                return
            # NOTE: bare-array JSON shape preserved for compatibility, same as
            # item_list --json; use `projection-reads status --json` instead.
            click.echo(json.dumps(ready, indent=2))
            return
        status_line = _projection_status_line(projection_status)
        if explain:
            if status_line:
                click.echo(status_line)
            click.echo(_render_next_work_explained_text(payload))
            return
        if status_line:
            click.echo(status_line)
        if not ready:
            click.echo(f"No pending items ready to start in sprint #{s['id']} ({s['name']}).")
            _orientation.echo_fallback_notice()
        else:
            click.echo(f"Ready to start in sprint #{s['id']} ({s['name']}):")
            rows: list[list[str]] = []
            held = _orientation.reserved_by(
                {"active_reservations": m.list_reservations_by_sprint(store, s["id"], active_only=True)}
            )
            for it in ready:
                assignee = it.get("assignee") or "-"
                rows.append(
                    [f"#{it['id']}", _format_priority(it), it["track_name"], assignee,
                     it["title"] + _orientation.reserved_tag(held.get(it["id"]))]
                )
            for line in _render_table(["ID", "PRI", "TRACK", "ASSIGNEE", "TITLE"], rows):
                click.echo(f"  {line}")
            _echo_denials(ready)
        if checkpoints:
            click.echo("")
            _echo_checkpointed_unacked_section(checkpoints)
        return

    project, scopes = _get_project_stores(obj, project_path)
    resolved, unavailable = _project_sprints(scopes, sprint_id)
    now = datetime.now(timezone.utc)
    ready_items: list[dict] = []
    repositories: list[dict] = []
    for repo_id, store, m, sprint_row in resolved:
        ready = _dispatchcore.assess(m, store, m.get_ready_items(store, sprint_row["id"]))
        tagged_ready = [_with_origin(item, repo_id) for item in ready]
        ready_items.extend(tagged_ready)
        entry: dict = {
            "origin_repo": repo_id,
            "sprint": _with_origin(
                {
                    "id": sprint_row["id"],
                    "name": sprint_row["name"],
                    "status": sprint_row["status"],
                },
                repo_id,
            ),
            "ready_items": tagged_ready,
        }
        if explain:
            detailed = _collect_next_work_explained_payload(
                conn=store,
                sprint=sprint_row,
                now=now,
                m=m,
                repo_id=repo_id,
            )
            entry["next_work"] = _tag_next_work_payload(detailed, repo_id)
        repositories.append(entry)
    repositories.extend({**entry, "status": "unavailable"} for entry in unavailable)

    if as_json and not explain:
        click.echo(json.dumps(ready_items, indent=2))
        return
    if as_json:
        union_payload = {
            "contract_version": "project-1",
            "project": project.summary(),
            "summary": {
                "repositories": len(scopes),
                "repositories_with_sprints": len(resolved),
                "ready": len(ready_items),
            },
            "ready_items": ready_items,
            "repositories": repositories,
        }
        click.echo(json.dumps(union_payload, indent=2))
        return

    click.echo(f"Project {project.display_name} ({project.project_id})")
    for entry in repositories:
        repo_id = entry["origin_repo"]
        click.echo(f"\n=== {repo_id} ===")
        if entry.get("status") == "unavailable":
            click.echo(f"  Unavailable: {entry['message']}")
            continue
        if explain:
            click.echo(_render_next_work_explained_text(entry["next_work"]))
            continue
        tagged_ready = entry["ready_items"]
        sprint_row = entry["sprint"]
        if not tagged_ready:
            click.echo(
                f"No pending items ready to start in sprint #{sprint_row['id']} "
                f"({sprint_row['name']})."
            )
            continue
        rows = []
        for item_row in tagged_ready:
            rows.append(
                [
                    f"#{item_row['id']}",
                    _format_priority(item_row),
                    item_row["track_name"],
                    item_row.get("assignee") or "-",
                    item_row["title"],
                ]
            )
        for line in _render_table(["ID", "PRI", "TRACK", "ASSIGNEE", "TITLE"], rows):
            click.echo(f"  {line}")
        _echo_denials(tagged_ready)


@click.command("context-candidates")
@click.option("--sprint-id", type=str, default=None, help="Sprint ID or repo#id (defaults to active)")
@click.option(
    "--item-id",
    "explicit_item_id",
    type=str,
    default=None,
    help="Explicit item ID or repo#id (rank 1). Only this rank is reservation-admissible.",
)
@click.option(
    "--path",
    "target_paths",
    multiple=True,
    help=(
        "Repo-relative path to match against item file/manifest/glob/doc scope "
        "refs (rank 2). Repeatable."
    ),
)
@click.option(
    "--query",
    default=None,
    help="Free text tokenized for deterministic lexical fallback matching (rank 4).",
)
@click.option(
    "--limit",
    type=int,
    default=_context_candidates.DEFAULT_CANDIDATE_LIMIT,
    show_default=True,
    help=f"Bound the packet to at most this many candidates (capped at {_context_candidates.MAX_CANDIDATE_LIMIT}).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON")
@click.pass_obj
def context_candidates_cmd(obj, sprint_id, explicit_item_id, target_paths, query, limit, as_json) -> None:
    """Emit a bounded, deterministically ranked Tier-1 context-candidate packet.

    Ranks, in preference order: an explicit --item-id target, path/manifest/doc
    scope overlap (--path, repeatable), items carrying other linked
    documentation, deterministic lexical overlap (--query), then remaining
    repo-level candidates -- see docs/ops-upgrade-plan.md Tier 1. Only the
    explicit target (rank 1) is ever marked reservation_admissible; inferred candidates
    (ranks 2-5) are advisory context only. This command never claims anything
    itself. Includes the cached projection watermark and its age so a
    consumer knows how stale its view is.
    """
    if limit <= 0:
        click.echo("Error: --limit must be a positive integer.", err=True)
        sys.exit(1)
    if sprint_id is not None:
        sprint_id = _apply_scoped_id(obj, sprint_id, field="sprint")
    if explicit_item_id is not None:
        explicit_item_id = _apply_scoped_id(obj, explicit_item_id, field="item")
    config = _served_config_or_none(obj)
    if config is not None:
        payload = _run_served(
            "context-candidates",
            _served.context_candidates,
            config.served_profile,
            repo_id=config.repo_id,
            sprint_id=sprint_id,
            item_id=explicit_item_id,
            target_paths=list(target_paths),
            query=query,
            limit=limit,
        )
    else:
        store, m = _get_store(obj)
        if sprint_id is not None:
            s = m.get_sprint(store, sprint_id)
            if s is None:
                click.echo(f"Sprint #{sprint_id} not found.", err=True)
                sys.exit(1)
        else:
            s = _resolve_implicit_sprint(store, m=m)
            if s is None:
                _orientation.no_active_sprint()
        ready_items = m.get_ready_items(store, s["id"])
        refs_by_item = m.list_refs_for_items(store, [item["id"] for item in ready_items])
        explicit_item = m.get_work_item(store, explicit_item_id) if explicit_item_id is not None else None
        projection_status = _projection_surface_status(_projection_health(), supported=False)
        watermark = None
        if projection_status["watermark_offset"] is not None:
            watermark = {
                "ingest_offset": projection_status["watermark_offset"],
                "age_seconds": projection_status["watermark_age_seconds"],
            }
        try:
            payload = _context_candidates.build_context_candidates(
                ready_items=ready_items,
                refs_by_item=refs_by_item,
                explicit_item_id=explicit_item_id,
                explicit_item=explicit_item,
                target_paths=target_paths,
                query=query,
                limit=limit,
                watermark=watermark,
            )
        except _context_candidates.ContextCandidatesError as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(1)
        payload["sprint"] = {"id": s["id"], "name": s["name"]}
        payload["projection"] = projection_status

    s = payload["sprint"]
    projection_status = payload["projection"]
    watermark = payload["watermark"]

    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return

    click.echo(f"Context candidates for sprint #{s['id']} ({s['name']}):")
    status_line = _projection_status_line(projection_status)
    if status_line:
        click.echo(status_line)
    if watermark is not None:
        age = watermark["age_seconds"]
        age_text = f"{age:.0f}s" if age is not None else "unknown"
        click.echo(f"Watermark: offset={watermark['ingest_offset']} age={age_text}")
    explicit_target = payload["explicit_target"]
    if explicit_target is not None and not explicit_target["found"]:
        click.echo(f"Explicit target #{explicit_item_id} not found.")
    if not payload["candidates"]:
        click.echo("No candidates.")
        return
    rows = []
    for candidate in payload["candidates"]:
        rows.append(
            [
                f"#{candidate['item_id']}",
                str(candidate["rank"]),
                candidate["rank_reason"],
                "yes" if candidate["reservation_admissible"] else "no",
                candidate["title"] or "",
            ]
        )
    for line in _render_table(["ID", "RANK", "REASON", "CLAIM-OK", "TITLE"], rows):
        click.echo(f"  {line}")
    if payload["truncated"]:
        click.echo(f"(truncated to {payload['bound']} candidates)")


@click.group()
def session() -> None:
    """Session lifecycle helpers."""


@session.command("resume")
@click.option("--sprint-id", type=int, default=None, help="Sprint ID (defaults to active)")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON")
@click.pass_obj
def session_resume_cmd(obj, sprint_id, as_json) -> None:
    """Show a combined resume surface (context, next-work explain, and git context)."""
    if _served_config_or_none(obj) is not None:
        _served_operation_unavailable(
            "session resume",
            replacement="The combined session-resume contract is not yet served.",
        )
    store, m = _get_store(obj)
    sprint = _resolve_sprint(store, sprint_id, m=m)
    payload = _collect_session_resume_payload(
        conn=store,
        sprint=sprint,
        now=datetime.now(timezone.utc),
        m=m,
    )
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    click.echo(_render_session_resume_text(payload))


@click.command("status")
@click.option("--sprint-id", type=str, default=None, help="Sprint ID or repo#id (defaults to the active sprint)")
@click.option("--all", "show_all", is_flag=True, default=False, help="Show every row instead of the first five per section")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output a sprintctl.status/v1 object")
@click.pass_obj
def status_cmd(obj, sprint_id, show_all, as_json) -> None:
    """Show what needs you, what is in flight and what is free to start.

    Built on the same snapshot as `usage --context`; ends with `next:` commands.
    """
    if sprint_id is not None:
        sprint_id = _apply_scoped_id(obj, sprint_id, field="sprint")
    titles = None
    config = _served_config_or_none(obj)
    if config is not None:
        snapshot = _run_served(
            "status", _served.read_context, config.served_profile,
            repo_id=config.repo_id, sprint_id=sprint_id, resolved_context=_resolved_context(config),
        )
        try:  # reservation rows carry no titles; best effort, never fail the view
            items = _served.read_items(
                config.served_profile, repo_id=config.repo_id, sprint_id=snapshot["sprint"]["id"]
            )["items"]
            titles = {it["id"]: it["title"] for it in items}
        except Exception:  # noqa: BLE001
            titles = None
    else:
        store, m = _get_store(obj)
        config = obj["backend_config"]
        s = _resolve_sprint(store, sprint_id, m=m)
        snapshot = _collect_context_contract(store, s, datetime.now(timezone.utc), m=m)
        titles = {it["id"]: it["title"] for it in m.list_work_items(store, sprint_id=s["id"])}
    context = {
        **_resolved_context(config),
        "target": _target(config),
        "fallback": _orientation.fallback_reason(config),
    }
    status = _orientation.build_status(snapshot, context, titles=titles)
    if as_json:
        click.echo(_orientation.dumps(status))
        return
    click.echo(_orientation.render_status(status, show_all=show_all))


def _unavailable_in_active_backend(obj) -> set[str]:
    """Command paths the served backend cannot run (empty for local)."""
    try:
        config = _backend.load_backend_config(
            explicit_repo_id=obj.get("explicit_repo_id"),
            allow_markerless_nonlocal=obj.get("allow_markerless_nonlocal", False),
        )
    except _backend.BackendConfigError:
        return set()
    if config.mode != "served":
        return set()
    return {path for path, kind in _served_routes.SERVED_COMMAND_DISPOSITIONS.items() if kind == "unavailable"}


@click.command("usage")
@click.option(
    "--context",
    "as_context",
    is_flag=True,
    default=False,
    help="Emit current sprint context (active claims, stale/blocked items, ready work, recent decisions)",
)
@click.option("--sprint-id", type=int, default=None, help="Sprint ID for --context (defaults to active)")
@click.option(
    "--project",
    "project_path",
    type=click.Path(path_type=Path),
    is_flag=False,
    flag_value=Path("."),
    help="Union backlog repositories from project.toml for --context.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output --context as JSON")
@click.pass_obj
def usage_cmd(obj, as_context, sprint_id, project_path, as_json) -> None:
    """Print a compact command reference, or current sprint context with --context."""
    if project_path is not None and not as_context:
        raise click.ClickException("--project requires --context")
    if as_context:
        if _served_config_or_none(obj) is not None:
            if project_path is not None:
                config = obj["backend_config"]
                project_snapshot = _run_served(
                    "usage --context --project",
                    _served.project_context,
                    config.served_profile,
                    sprint_id=sprint_id,
                    resolved_context=_resolved_context(config),
                )
                if as_json:
                    click.echo(json.dumps(project_snapshot, indent=2))
                    return
                project = project_snapshot["project"]
                click.echo(
                    f"Project {project.get('display_name', project['project_id'])} "
                    f"({project['project_id']})"
                )
                for entry in project_snapshot["repositories"]:
                    click.echo(f"\n=== {entry['origin_repo']} ===")
                    if entry["status"] == "unavailable":
                        click.echo(f"  Unavailable: {entry['message']}")
                    else:
                        click.echo(_render_context_text(entry["context"]))
                return
            config = obj["backend_config"]
            context = _resolved_context(config)
            snapshot = _run_served(
                "usage --context", _served.read_context, config.served_profile,
                repo_id=config.repo_id, sprint_id=sprint_id, resolved_context=context,
            )
            if as_json:
                click.echo(json.dumps(snapshot, indent=2))
            else:
                click.echo(_render_context_text(snapshot))
            return
        if project_path is not None:
            project, scopes = _get_project_stores(obj, project_path)
            resolved, unavailable = _project_sprints(scopes, sprint_id)
            now = datetime.now(timezone.utc)
            repositories: list[dict] = []
            snapshots: list[dict] = []
            for repo_id, store, m, sprint_row in resolved:
                snapshot = _tag_context_payload(
                    _collect_context_contract(store, sprint_row, now, m=m), repo_id
                )
                snapshots.append(snapshot)
                repositories.append(
                    {
                        "origin_repo": repo_id,
                        "status": "ok",
                        "context": snapshot,
                    }
                )
            repositories.extend({**entry, "status": "unavailable"} for entry in unavailable)
            summary_keys = (
                "total",
                "done",
                "active",
                "pending",
                "blocked",
                "stale",
                "ready",
                "waiting_on_dependencies",
                "active_reservations",
                "active_unreserved",
            )
            union_payload = {
                "contract_version": "project-1",
                "project": project.summary(),
                "summary": {
                    key: sum(snapshot["summary"][key] for snapshot in snapshots)
                    for key in summary_keys
                },
                "sprints": [snapshot["sprint"] for snapshot in snapshots],
                "active_reservations": [
                    value for snapshot in snapshots for value in snapshot["active_reservations"]
                ],
                "active_unreserved_items": [
                    value
                    for snapshot in snapshots
                    for value in snapshot["active_unreserved_items"]
                ],
                "conflicts": [
                    value for snapshot in snapshots for value in snapshot["conflicts"]
                ],
                "ready_items": [
                    value for snapshot in snapshots for value in snapshot["ready_items"]
                ],
                "blocked_items": [
                    value for snapshot in snapshots for value in snapshot["blocked_items"]
                ],
                "stale_items": [
                    value for snapshot in snapshots for value in snapshot["stale_items"]
                ],
                "recent_decisions": [
                    value for snapshot in snapshots for value in snapshot["recent_decisions"]
                ],
                "next_actions": [snapshot["next_action"] for snapshot in snapshots],
                "repositories": repositories,
            }
            if as_json:
                click.echo(json.dumps(union_payload, indent=2))
                return
            click.echo(f"Project {project.display_name} ({project.project_id})")
            for entry in repositories:
                click.echo(f"\n=== {entry['origin_repo']} ===")
                if entry["status"] == "unavailable":
                    click.echo(f"  Unavailable: {entry['message']}")
                else:
                    click.echo(_render_context_text(entry["context"]))
            return
        store, m = _get_store(obj)
        s = _resolve_sprint(store, sprint_id, m=m)
        now = datetime.now(timezone.utc)
        snapshot = _collect_context_contract(store, s, now, m=m)
        # usage --context aggregates sprint/claim/item state that the cached
        # projection never materializes (only observation events are
        # mirrored) -- always backend-sourced; only freshness disclosure is
        # flag-gated here, same rationale as item_list/next-work. The
        # "projection" key is added only when the flag is enabled so the
        # default --json shape stays byte-for-byte unchanged.
        projection_status = _projection_surface_status(_projection_health(), supported=False)
        if projection_status["enabled"]:
            snapshot["projection"] = projection_status
        if as_json:
            click.echo(json.dumps(snapshot, indent=2))
            return
        status_line = _projection_status_line(projection_status)
        if status_line:
            click.echo(status_line)
        click.echo(_render_context_text(snapshot))
        return

    root = click.get_current_context().find_root().command
    click.echo(_cli_help.render_usage(root, version=__version__, unavailable=_unavailable_in_active_backend(obj)))
    click.echo("\n".join([
        "",
        "ENV",
        "  SPRINTCTL_DB                    Database path (default: ~/.sprintctl/sprintctl.db)",
        "  SPRINTCTL_STALE_THRESHOLD       Active item staleness in hours (default: 4)",
        "  SPRINTCTL_PENDING_STALE_THRESHOLD  Pending item staleness threshold (default: off)",
        "  SPRINTCTL_RUNTIME_SESSION_ID    Runtime session ID (auto-detected from CODEX_THREAD_ID)",
        "  SPRINTCTL_INSTANCE_ID           Stable per-process instance UUID",
        "  SPRINTCTL_PROJECTION_READS      Override projection-reads enable/disable for one invocation",
        "  SPRINTCTL_PROJECTION_STALE_SECONDS  Projection staleness threshold in seconds (default: 300)",
    ]))


# ---------------------------------------------------------------------------
# git-context
# ---------------------------------------------------------------------------


@click.command("git-context")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON")
def git_context_cmd(as_json) -> None:
    """Show the current git branch, commit SHA, and worktree path."""
    context = _detect_git_context()
    if context is None:
        click.echo("Error: not a git repository.", err=True)
        sys.exit(1)

    if as_json:
        click.echo(json.dumps(context))
        return
    click.echo(f"Branch:   {context['branch']}")
    click.echo(f"SHA:      {context['sha']}")
    click.echo(f"Worktree: {context['worktree']}")


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------

@click.command("render")
@click.option("--sprint-id", type=int, default=None, help="Sprint ID (defaults to active)")
@click.option("--output", "output_path", default=None, help="Write rendered doc to a file instead of stdout")
@click.pass_obj
def render_cmd(obj, sprint_id, output_path) -> None:
    """Render a plain-text sprint document."""
    store, m = _get_store(obj)
    if sprint_id is not None:
        s = m.get_sprint(store, sprint_id)
    else:
        s = _resolve_implicit_sprint(store, m=m)
    if s is None:
        click.echo("No sprint found. Use --sprint-id to specify one.", err=True)
        sys.exit(1)
    tracks = m.list_tracks(store, s["id"])
    all_items = m.list_work_items(store, sprint_id=s["id"])
    items_by_track: dict[int, list[dict]] = {}
    for it in all_items:
        items_by_track.setdefault(it["track_id"], []).append(it)
    refs_by_item: dict[int, list[dict]] = {}
    for it in all_items:
        item_refs = m.list_refs(store, it["id"])
        if item_refs:
            refs_by_item[it["id"]] = item_refs
    rendered_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    active_takeups = m.list_active_takeups(store, s["id"])
    doc = render_sprint_doc(
        s,
        tracks,
        items_by_track,
        rendered_at,
        refs_by_item=refs_by_item,
        active_takeups=active_takeups,
    )
    if output_path:
        with open(output_path, "w") as fh:
            fh.write(doc + "\n")
        click.echo(f"Sprint #{s['id']} rendered to {output_path}")
    else:
        click.echo(doc)


# ---------------------------------------------------------------------------
# migrate-to-remote — explicit SQLite-to-PostgreSQL state transfer
# ---------------------------------------------------------------------------

@click.command("migrate-to-remote")
@click.option("--url", "pg_url", default=None, help="Postgres URL (default: $SPRINTCTL_URL). " + URL_ARGUMENT_WARNING)
@click.option("--db", "db_path_override", default=None, help="Source sqlite path (default: auto-detect)")
@click.option("--repo-root", "repo_root_override", default=None, help="Repo root override")
@click.option("--repo-id", "repo_id_assert", default=None, help="Assert this repo_id (must match path-derived value)")
@click.option("--dry-run", is_flag=True, default=False, help="Validate without importing or freezing")
@click.option("--replace", is_flag=True, default=False, help="Delete existing pg rows for repo_id before import")
@click.option("--remap-ids", "remap_ids", is_flag=True, default=False, help="Let postgres assign new IDs (needed when shared DB already has conflicting global IDs)")
@click.option("--keep-ndjson", "keep_ndjson_path", default=None, help="Write NDJSON to this file for inspection")
@click.option("--yes", "skip_confirm", is_flag=True, default=False, help="Skip confirmation prompt before freezing sqlite")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit machine-readable summary")
def migrate_to_remote_cmd(
    pg_url,
    db_path_override,
    repo_root_override,
    repo_id_assert,
    dry_run,
    replace,
    remap_ids,
    keep_ndjson_path,
    skip_confirm,
    as_json,
) -> None:
    """Migrate a local sqlite database to remote postgres."""
    import io  # noqa: PLC0415
    from .. import pg as _pg  # noqa: PLC0415

    # 1. Preflight: resolve repo identity
    cwd = Path(repo_root_override) if repo_root_override else Path.cwd()
    try:
        repo_root, repo_id, marker = _backend.resolve_repo_identity(cwd)
    except _backend.BackendConfigError as e:
        click.echo(str(e), err=True)
        sys.exit(1)

    if repo_id is None:
        click.echo(
            "Error: cannot resolve repo_id. Run from inside a repository with .sprintctl/backend.json or .git.",
            err=True,
        )
        sys.exit(1)

    if repo_id_assert is not None and repo_id_assert != repo_id:
        click.echo(
            f"Error: --repo-id does not match path-derived repo_id='{repo_id}'.",
            err=True,
        )
        sys.exit(1)

    # Resolve pg URL
    url = pg_url or os.environ.get("SPRINTCTL_URL")
    if not url:
        click.echo("Error: Postgres URL required. " + postgres_url_advice("SPRINTCTL_URL", "--url"), err=True)
        sys.exit(1)

    # Resolve sqlite source path
    if db_path_override:
        sqlite_path = Path(db_path_override)
    elif os.environ.get("SPRINTCTL_DB"):
        sqlite_path = Path(os.environ["SPRINTCTL_DB"])
    elif repo_root:
        sqlite_path = repo_root / ".sprintctl" / "sprintctl.db"
    else:
        sqlite_path = _db.get_db_path()

    if not sqlite_path.exists() or not sqlite_path.is_file():
        click.echo(f"Error: sqlite source not found: {sqlite_path}", err=True)
        sys.exit(1)

    # Open and upgrade sqlite source
    sqlite_conn = _db.get_connection(sqlite_path)
    try:
        _db.init_db(sqlite_conn)
    except Exception as e:
        click.echo(f"Error: local migration failed before export: {e}", err=True)
        sys.exit(1)

    # Connect to pg and init schema
    try:
        pg_store = _pg.get_connection(url)
        _pg.init_db(pg_store)
    except Exception as e:
        click.echo(f"Error: could not connect to postgres from SPRINTCTL_URL: {_redacted_postgres_error(e)}", err=True)
        sys.exit(1)

    # Check for existing pg data
    try:
        with pg_store.conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM sprint WHERE repo_id = %s", (repo_id,))
            row = cur.fetchone()
            existing_count = row["cnt"] if row else 0
    except Exception:
        existing_count = 0

    if existing_count > 0 and not replace:
        click.echo(
            f"Error: remote repo_id '{repo_id}' already has data ({existing_count} sprints). "
            "Use --replace to re-import intentionally.",
            err=True,
        )
        sys.exit(1)

    # 2. Export NDJSON
    ndjson_buf = io.StringIO()
    try:
        counts = _pg.export_ndjson(sqlite_conn, repo_id, ndjson_buf)
    except Exception as e:
        click.echo(f"Error: NDJSON export failed: {e}", err=True)
        sys.exit(1)

    ndjson_content = ndjson_buf.getvalue()
    records = [json.loads(line) for line in ndjson_content.splitlines() if line.strip()]

    if keep_ndjson_path:
        try:
            Path(keep_ndjson_path).write_text(ndjson_content)
        except OSError as e:
            click.echo(f"Warning: could not write NDJSON to {keep_ndjson_path}: {e}", err=True)

    if dry_run:
        if as_json:
            click.echo(json.dumps({
                "dry_run": True,
                "repo_id": repo_id,
                "sqlite_path": str(sqlite_path),
                "counts": counts,
            }, indent=2))
        else:
            click.echo(f"Dry run for repo '{repo_id}' from {sqlite_path}")
            for table, count in counts.items():
                click.echo(f"  {table}: {count} rows")
        sqlite_conn.close()
        pg_store.conn.close()
        return

    # Confirm before freeze
    if not skip_confirm:
        total_rows = sum(counts.values())
        click.echo(
            f"About to migrate repo '{repo_id}' ({total_rows} rows) to postgres "
            f"and freeze {sqlite_path}."
        )
        if not click.confirm("Proceed?"):
            click.echo("Aborted.")
            sqlite_conn.close()
            pg_store.conn.close()
            sys.exit(0)

    # 3. Import to pg
    try:
        _pg.import_ndjson(
            pg_store,
            records,
            replace=replace,
            remap_ids=remap_ids,
            trusted_state_transfer=True,
        )
    except Exception as e:
        click.echo(f"Error: import failed: {e}", err=True)
        click.echo("Sqlite has NOT been modified. Fix the error and retry (use --replace if pg now has partial data).")
        sqlite_conn.close()
        pg_store.conn.close()
        sys.exit(1)

    sqlite_conn.close()

    # 4. Freeze local
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    frozen_path = sqlite_path.parent / f".sprintctl.db.frozen-{ts}"
    marker_path = sqlite_path.parent / "backend.json"
    sentinel_path = sqlite_path  # will become a directory

    try:
        sqlite_path.rename(frozen_path)
        marker_path.write_text(json.dumps({
            "backend": "remote",
            "repo_id": repo_id,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }, indent=2) + "\n")
        sentinel_path.mkdir(exist_ok=False)
    except Exception as e:
        click.echo(f"Error: freeze failed after successful import: {e}", err=True)
        click.echo(
            "The pg import succeeded. To complete the freeze manually:\n"
            f"  mv '{sqlite_path}' '{frozen_path}'\n"
            f"  echo '{{\"backend\":\"remote\",\"repo_id\":\"{repo_id}\"}}' > '{marker_path}'\n"
            f"  mkdir '{sentinel_path}'"
        )
        pg_store.conn.close()
        sys.exit(1)

    pg_store.conn.close()

    if as_json:
        click.echo(json.dumps({
            "repo_id": repo_id,
            "counts": counts,
            "frozen_sqlite": str(frozen_path),
            "backend_marker": str(marker_path),
        }, indent=2))
    else:
        click.echo(f"Migrated repo '{repo_id}' to remote postgres.")
        parts = [f"{v} {k}" for k, v in counts.items() if v > 0]
        click.echo(f"Imported: {', '.join(parts)}.")
        click.echo(f"Frozen sqlite: {frozen_path}")


# ---------------------------------------------------------------------------
# remote-backfill — PostgreSQL-to-PostgreSQL repo state transfer
#
# Generalizes the one-off manual procedure used for sprintctl #1164's own
# served-mode promotion (vuoro #1223 "production promotion record": a
# hand-run psql \copy / COPY FROM STDIN dance, table by table, done once for
# one repo). Every workstation repo still on direct-remote mode has its
# history in a database completely separate from vuoro-shared's -- this
# backfill is the prerequisite for any of them flipping to served mode
# without their sprint/item history going silently invisible.
# ---------------------------------------------------------------------------

@click.command("remote-backfill")
@click.option("--source-url", default=None, help="Source PostgreSQL URL, a separate, already-deployed sprintctl authority (default: $SPRINTCTL_SOURCE_URL). " + URL_ARGUMENT_WARNING)
@click.option("--url", "dest_url", default=None, help="Destination PostgreSQL URL (default: $SPRINTCTL_URL). " + URL_ARGUMENT_WARNING)
@click.option("--repo-id", "repo_id", required=True, help="Repository to copy (must be explicit -- this command is not run from inside a repo checkout)")
@click.option("--dry-run", is_flag=True, default=False, help="Report source/destination row counts without writing")
@click.option("--replace", is_flag=True, default=False, help="Delete existing destination rows for repo_id before import")
@click.option("--append", "append", is_flag=True, default=False, help="Add the history beside rows the destination already has; a repeat writes nothing")
@click.option("--verify-append", metavar="IMPORT_ID", default=None, help="Compare every source row with the row an earlier --append stored; writes nothing")
@click.option("--undo-append", metavar="IMPORT_ID", default=None, help="Delete what an earlier --append added, if nothing has changed it since; reads no source")
@click.option("--export-file", type=click.Path(dir_okay=False), default=None, help="Write the source rows to a new file and stop; needs no destination. The file holds record contents")
@click.option("--source-file", type=click.Path(exists=True, dir_okay=False), default=None, help="With --append or --verify-append: read the source from an --export-file file, not a database")
@click.option("--yes", "skip_confirm", is_flag=True, default=False, help="Skip the confirmation prompt before writing")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit machine-readable summary")
def remote_backfill_cmd(
    source_url,
    dest_url,
    repo_id,
    dry_run,
    replace,
    append,
    verify_append,
    undo_append,
    export_file,
    source_file,
    skip_confirm,
    as_json,
) -> None:
    """Copy one repository's history from another PostgreSQL authority.

    Always remaps IDs on import (never preserves the source's literal
    integer IDs): the destination is a shared, already-live database whose
    own identity sequences have advanced independently of the source's, so
    literal-ID preservation risks a silent collision with another repo's
    (or this repo's own later served-mode) rows. This is the same
    ``import_ndjson(remap_ids=True)`` path ``migrate-to-remote`` uses for
    exactly this reason when importing into a shared database.

    With --append the destination may hold rows of the repository and be in
    use. Dates and UUIDs are kept, and each item records its old number.
    """
    from .. import pg as _pg  # noqa: PLC0415
    from .. import project_deps as _project_deps  # noqa: PLC0415

    modes = [name for name, given in (("--replace", replace), ("--append", append),
                                      ("--verify-append", verify_append), ("--undo-append", undo_append),
                                      ("--export-file", export_file)) if given]
    if len(modes) > 1:
        raise click.UsageError(f"{' and '.join(modes)} cannot be combined.")
    if source_file and (source_url or not (append or verify_append)):
        raise click.UsageError("--source-file goes with --append or --verify-append, and not with --source-url.")
    if undo_append:
        _undo_append(dest_url, repo_id, undo_append, dry_run=dry_run, skip_confirm=skip_confirm, as_json=as_json)
        return

    source_store = None
    if not source_file:
        source_url = source_url or os.environ.get("SPRINTCTL_SOURCE_URL")
        if not source_url:
            click.echo("Error: source Postgres URL required. "
                       + postgres_url_advice("SPRINTCTL_SOURCE_URL", "--source-url"), err=True)
            sys.exit(1)
    dest_url = dest_url or os.environ.get("SPRINTCTL_URL")
    if not dest_url and not export_file:
        click.echo("Error: destination Postgres URL required. "
                   + postgres_url_advice("SPRINTCTL_URL", "--url"), err=True)
        sys.exit(1)

    if not source_file:
        try:
            source_store = _pg.get_connection(source_url)
        except Exception as e:
            click.echo(f"Error: could not connect to the source: {_redacted_postgres_error(e)}", err=True)
            sys.exit(1)
    if export_file:
        _export_source(source_store, repo_id, export_file, as_json=as_json)
        return
    try:
        dest_store = _pg.get_connection(dest_url)
    except Exception as e:
        click.echo(f"Error: could not connect to destination Postgres: {_redacted_postgres_error(e)}", err=True)
        if source_store is not None:
            source_store.conn.close()
        sys.exit(1)

    if append or verify_append:
        _append_or_verify(source_store, source_file, dest_store, repo_id, verify_append,
                          dry_run=dry_run, skip_confirm=skip_confirm, as_json=as_json)
        return

    try:
        source_counts = _pg.backfill_repo_row_counts(source_store.conn, repo_id)
        not_copied = _pg.uncopied_row_counts(source_store.conn, repo_id)
        omitted = _project_deps.count_active(source_store.conn, repo_id)
    except _pg.psycopg.Error as e:
        click.echo(f"Error: could not read the source: {_redacted_postgres_error(e)}", err=True)
        source_store.conn.close()
        dest_store.conn.close()
        sys.exit(1)
    if sum(source_counts.values()) == 0:
        click.echo(f"Error: no rows found for repo_id '{repo_id}' at the source.", err=True)
        source_store.conn.close()
        dest_store.conn.close()
        sys.exit(1)

    existing_dest_counts = _pg.backfill_repo_row_counts(dest_store.conn, repo_id)
    existing_total = sum(existing_dest_counts.values())

    if dry_run:
        # Report-only: never enforce the existing-destination-data guard
        # here, since dry-run makes no write for it to protect.
        if as_json:
            click.echo(json.dumps({
                "dry_run": True,
                "repo_id": repo_id,
                "source_counts": source_counts,
                "existing_destination_counts": existing_dest_counts,
                "omitted_project_dependencies": omitted,
                "not_copied": not_copied,
            }, indent=2))
        else:
            click.echo(f"Dry run for repo '{repo_id}'")
            for table, count in source_counts.items():
                click.echo(f"  {table}: {count} rows")
            if omitted:
                click.echo(f"  {_project_deps.omission_note(omitted)}")
            _echo_not_copied(not_copied)
            if existing_total > 0:
                click.echo(
                    f"Note: destination already has {existing_total} row(s) "
                    "for this repo_id; a real run would require --append or --replace."
                )
        source_store.conn.close()
        dest_store.conn.close()
        return

    if existing_total > 0 and not replace:
        click.echo(
            f"Error: destination already has data for repo_id '{repo_id}' "
            f"({existing_total} rows). Use --append to add the history beside it, or --replace to re-import intentionally.",
            err=True,
        )
        source_store.conn.close()
        dest_store.conn.close()
        sys.exit(1)

    if not skip_confirm:
        total_rows = sum(source_counts.values())
        click.echo(f"About to backfill repo '{repo_id}' ({total_rows} rows) into the destination Postgres.")
        if not click.confirm("Proceed?"):
            click.echo("Aborted.")
            source_store.conn.close()
            dest_store.conn.close()
            sys.exit(0)

    dest_store.repo_id = repo_id
    records = _pg.export_from_postgres(source_store.conn, repo_id)
    try:
        imported_counts = _pg.import_ndjson(
            dest_store,
            records,
            replace=replace,
            remap_ids=True,
            trusted_state_transfer=False,
        )
    except Exception as e:
        click.echo(f"Error: import failed: {e}", err=True)
        click.echo("Source has NOT been modified. Fix the error and retry (use --replace if the destination now has partial data).", err=True)
        source_store.conn.close()
        dest_store.conn.close()
        sys.exit(1)

    dest_counts = _pg.backfill_repo_row_counts(dest_store.conn, repo_id)
    source_store.conn.close()
    dest_store.conn.close()

    parity = {
        table: {"source": source_counts.get(table, 0), "destination": dest_counts.get(table, 0)}
        for table in source_counts
    }
    all_match = all(v["source"] == v["destination"] for v in parity.values())

    if as_json:
        click.echo(json.dumps({
            "repo_id": repo_id,
            "imported_counts": imported_counts,
            "parity": parity,
            "parity_ok": all_match,
            "omitted_project_dependencies": omitted,
            "not_copied": not_copied,
        }, indent=2))
    else:
        click.echo(f"Backfilled repo '{repo_id}'.")
        for table, v in parity.items():
            mark = "ok" if v["source"] == v["destination"] else "MISMATCH"
            click.echo(f"  {table}: source={v['source']} destination={v['destination']} [{mark}]")
        if omitted:
            click.echo(f"  {_project_deps.omission_note(omitted)}")
        _echo_not_copied(not_copied)
        if not all_match:
            click.echo("Error: row count parity check failed after import.", err=True)
            sys.exit(1)


def _echo_not_copied(counts: dict) -> None:
    for table, count in counts.items():
        click.echo(f"  not copied: {table}: " + ("not readable" if count is None else f"{count} rows"))


def _echo_counts(counts: dict) -> None:
    for table, count in counts.items():
        if count:
            click.echo(f"  {table}: {count} rows")


def _undo_append(dest_url, repo_id, import_id, *, dry_run, skip_confirm, as_json) -> None:
    from .. import history_append as _append  # noqa: PLC0415
    from .. import pg as _pg  # noqa: PLC0415

    dest_url = dest_url or os.environ.get("SPRINTCTL_URL")
    if not dest_url:
        click.echo("Error: destination Postgres URL required. "
                   + postgres_url_advice("SPRINTCTL_URL", "--url"), err=True)
        sys.exit(1)
    try:
        store = _pg.get_connection(dest_url)
    except Exception as e:
        click.echo(f"Error: could not connect to destination Postgres: {_redacted_postgres_error(e)}", err=True)
        sys.exit(1)
    store.repo_id = repo_id
    try:
        if not dry_run and not skip_confirm and not click.confirm(
            f"Delete the history that append {import_id} added to '{repo_id}'?"
        ):
            click.echo("Aborted.")
            return
        result = _append.undo(store, import_id, dry_run=dry_run)
    except _append.HistoryAppendError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except _pg.psycopg.Error as e:
        click.echo(f"Error: undo failed, nothing was deleted: {_redacted_postgres_error(e)}", err=True)
        sys.exit(1)
    finally:
        store.conn.close()
    if as_json:
        click.echo(json.dumps({"repo_id": repo_id, **result}, indent=2))
        return
    click.echo(f"{'Would delete' if dry_run else 'Deleted'} what append {import_id} added to '{repo_id}':")
    _echo_counts(result["removed"])


def _export_source(source_store, repo_id, path, *, as_json) -> None:
    from .. import history_append as _append  # noqa: PLC0415
    from .. import pg as _pg  # noqa: PLC0415

    try:
        source = _append.read_source(source_store.conn, repo_id)
        if not source["records"]:
            raise _append.HistoryAppendError(f"no rows found for repo_id {repo_id!r} at the source")
        _append.write_source_file(source, path)
    except FileExistsError:
        click.echo(f"Error: {path} exists; it was not changed.", err=True)
        sys.exit(1)
    except (ValueError, OSError) as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except _pg.psycopg.Error as e:
        click.echo(f"Error: could not read the source: {_redacted_postgres_error(e)}", err=True)
        sys.exit(1)
    finally:
        source_store.conn.close()
    report = {key: value for key, value in source.items() if key != "records"}
    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    click.echo(f"Wrote '{repo_id}' to {path}. The file holds record contents; delete it after the import.")
    _echo_counts(source["source_counts"])
    _echo_not_copied(source["not_copied"])


def _append_or_verify(source_store, source_file, dest_store, repo_id, verify_id, *, dry_run, skip_confirm, as_json) -> None:
    from .. import history_append as _append  # noqa: PLC0415
    from .. import pg as _pg  # noqa: PLC0415
    from .. import pg_migrations as _migrations  # noqa: PLC0415

    dest_store.repo_id = repo_id
    try:
        source = (_append.read_source_file(source_file, repo_id) if source_file
                  else _append.read_source(source_store.conn, repo_id))
        records, source_counts, not_copied = source["records"], source["source_counts"], source["not_copied"]
        handshake = _migrations.compatibility_handshake(dest_store)
        if not handshake["compatible"]:
            raise _append.HistoryAppendError(
                "this version does not support the destination's schema; run 'sprintctl remote-schema check'")
        dest_store.conn.rollback()
        if verify_id:
            result = _append.verify(dest_store, records, verify_id)
        else:
            result = _append.plan(dest_store, records)
            if not dry_run and result["state"] == "ready":
                if not skip_confirm:
                    click.echo(f"About to append {len(records)} rows to '{repo_id}'.")
                    if not click.confirm("Proceed?"):
                        click.echo("Aborted.")
                        return
                result = _append.append(dest_store, records)
    except (ValueError, OSError, _migrations.RemoteSchemaCompatibilityError) as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except _pg.psycopg.Error as e:
        click.echo(f"Error: failed, nothing was written: {_redacted_postgres_error(e)}", err=True)
        sys.exit(1)
    finally:
        if source_store is not None:
            source_store.conn.close()
        dest_store.conn.close()

    differences = result.get("differences", [])
    if as_json:
        click.echo(json.dumps({"repo_id": repo_id, "dry_run": dry_run, "source_counts": source_counts,
                               "not_copied": not_copied, **result}, indent=2))
    elif verify_id:
        click.echo(f"Compared '{repo_id}' with append {verify_id}: "
                   f"{result['matched']} of {sum(result['checked'].values())} rows match.")
        for row in differences:
            columns = f": {', '.join(row['columns'])}" if row.get("columns") else ""
            click.echo(f"  {row['table']} {row['source_id']} -> {row['id']}: {row['problem']}{columns}")
    elif result["state"] == "already-appended":
        click.echo(f"Already appended to '{repo_id}' as {result['import_id']}; nothing was written.")
    else:
        done = result["state"] == "appended"
        click.echo(f"Appended to '{repo_id}' as {result['import_id']}:" if done else f"Dry run: would append to '{repo_id}':")
        _echo_counts(source_counts)
        _echo_not_copied(not_copied)
        if result["payloads_changed"]:
            click.echo(f"  event payloads stored with new ids or in today's form: {result['payloads_changed']}"
                       + (" (originals in the receipt)" if done else ""))
        for old, new in result.get("open_items", {}).items():
            click.echo(f"  open item: old #{old} is now #{new}")
        if not done and not result["can_be_undone"]:
            click.echo("Note: the source has decisions or releases, which are append-only; this could not be undone.")
    if differences:
        sys.exit(1)


_RUNTIME: dict[str, object] = {}
__runtime_source: dict[str, object] | None = None


def _sync_runtime() -> None:
    source = __runtime_source if __runtime_source is not None else _RUNTIME
    globals().update({key: value for key, value in source.items() if not key.startswith("__")})


def _wrap_runtime_callbacks(command: click.Command) -> None:
    callback = getattr(command, "callback", None)
    if callback is not None and not getattr(callback, "__runtime_wrapped__", False):
        original = callback

        def wrapped(*args, **kwargs):
            _sync_runtime()
            return original(*args, **kwargs)

        wrapped.__name__ = getattr(original, "__name__", "callback")
        wrapped.__doc__ = getattr(original, "__doc__", None)
        wrapped.__runtime_wrapped__ = True
        command.callback = wrapped
    if isinstance(command, click.Group):
        for child in command.commands.values():
            _wrap_runtime_callbacks(child)


def register(root: click.Group, *, runtime: dict[str, object]) -> None:
    global __runtime_source
    __runtime_source = runtime
    _RUNTIME.clear()
    _RUNTIME.update({name: value for name, value in runtime.items() if not name.startswith("__")})
    _sync_runtime()
    for command in (handoff_cmd, agent_protocol_cmd, next_work_cmd, context_candidates_cmd, session, usage_cmd, git_context_cmd, render_cmd, migrate_to_remote_cmd, remote_backfill_cmd, status_cmd):
        root.add_command(command)
        _wrap_runtime_callbacks(command)
