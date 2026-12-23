"""CLI boundary for the repository inventory."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any

import click

from .. import cli_runtime as _runtime
from .. import served as _served


GetStore = Callable[[dict[str, Any]], tuple[Any, Any]]
_get_store: GetStore | None = None


@click.group()
def repo() -> None:
    """Repositories you may read on the served backend."""


def register(root: click.Group, *, get_store: GetStore) -> None:
    """Attach the repo group and its injected store boundary to the root CLI."""
    global _get_store
    _get_store = get_store
    root.add_command(repo)


def _registered_store(obj: dict[str, Any]) -> tuple[Any, Any]:
    if _get_store is None:
        raise AssertionError("repo commands must be registered before invocation")
    return _get_store(obj)


@repo.command("list")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON")
@click.pass_obj
def repo_list(obj: dict[str, Any], as_json: bool) -> None:
    """List the repositories you are authorized to read.

    Served backend only. A repository appears once it holds a sprint.
    Repositories you cannot read are neither listed nor counted.
    """
    config = _runtime._served_config_or_none(obj)
    context = None
    if config is not None:
        context = _runtime._resolved_context(config)
        repo_ids = [
            row["repo_id"]
            for row in _runtime._run_served(
                "repo list", _served.read_repositories, config.served_profile,
                repo_id=config.repo_id, resolved_context=context,
            )["repositories"]
        ]
    else:
        store, _module = _registered_store(obj)
        if not hasattr(store, "conn"):
            click.echo(
                "Error: repo list requires the served backend (SPRINTCTL_BACKEND=served)",
                err=True,
            )
            sys.exit(1)
        from .. import pg as _pg

        repo_ids = _pg.list_repos(store.conn)
    if as_json:
        click.echo(json.dumps({
            "repositories": [{"repo_id": repo_id} for repo_id in repo_ids],
            "resolved_context": context,
        }, indent=2))
        return
    for repo_id in repo_ids:
        click.echo(repo_id)
