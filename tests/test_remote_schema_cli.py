"""CLI boundaries for runtime schema checks and deployment migrations."""

from __future__ import annotations

import json

import pytest

from sprintctl import pg, pg_migrations
from sprintctl.cli import cli


class _Connection:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True

    def rollback(self):
        pass


def _remote_repo(tmp_path, monkeypatch):
    marker_dir = tmp_path / ".sprintctl"
    marker_dir.mkdir()
    (marker_dir / "backend.json").write_text(
        json.dumps({"backend": "remote", "repo_id": tmp_path.name}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SPRINTCTL_BACKEND", "remote")
    monkeypatch.setenv("SPRINTCTL_URL", "postgresql://example.invalid/work")


def test_normal_remote_command_is_rejected_before_any_postgres_connection(
    tmp_path,
    monkeypatch,
    runner,
):
    _remote_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(
        pg,
        "get_connection",
        lambda _url: pytest.fail("normal remote command opened PostgreSQL"),
    )

    result = runner.invoke(cli, ["repo", "list"])

    assert result.exit_code == 1, result.output
    assert "SPRINTCTL_BACKEND=remote is retired" in result.output


def test_remote_schema_migrate_command_returns_bounded_result(
    tmp_path,
    monkeypatch,
    runner,
):
    _remote_repo(tmp_path, monkeypatch)
    conn = _Connection()
    store = pg.PgStore(conn=conn, repo_id=tmp_path.name)
    monkeypatch.setattr(pg, "get_connection", lambda _url: store)
    monkeypatch.setattr(
        pg_migrations,
        "migrate_schema",
        lambda _store, target_version=None: {
            "schema_version": "sprintctl-remote-migration-result/v1",
            "from_version": 1,
            "to_version": 7,
            "applied_versions": [2, 3, 4, 5, 6, 7],
            "compatibility": {"compatible": True},
        },
    )

    result = runner.invoke(cli, ["remote-schema", "migrate", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["from_version"] == 1
    assert payload["to_version"] == 7
    assert payload["applied_versions"] == [2, 3, 4, 5, 6, 7]
    assert conn.closed is True


def test_remote_schema_stage_maintenance_bridge_is_explicit_and_bounded(
    tmp_path, monkeypatch, runner,
):
    _remote_repo(tmp_path, monkeypatch)
    conn = _Connection()
    store = pg.PgStore(conn=conn, repo_id=tmp_path.name)
    monkeypatch.setattr(pg, "get_connection", lambda _url: store)
    monkeypatch.setattr(
        pg_migrations,
        "stage_schema5_maintenance_bridge",
        lambda _store, target_version=None: {
            "schema_version": "sprintctl-schema5-maintenance-bridge-result/v1",
            "remote_schema": 5,
            "installed": True,
            "compatibility": {"compatible": True},
        },
    )

    result = runner.invoke(
        cli, ["remote-schema", "stage-maintenance-bridge", "--json"]
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["remote_schema"] == 5
    assert conn.closed is True


def test_remote_schema_connection_error_redacts_credentials(
    tmp_path,
    monkeypatch,
    runner,
):
    _remote_repo(tmp_path, monkeypatch)
    url = "postgresql://runtime:do-not-print@example.invalid/work"
    monkeypatch.setenv("SPRINTCTL_URL", url)

    def fail(value):
        raise RuntimeError(f"could not connect to {value}")

    monkeypatch.setattr(pg, "get_connection", fail)

    result = runner.invoke(cli, ["remote-schema", "check"])

    assert result.exit_code != 0
    assert "do-not-print" not in result.output
    assert "could not connect to PostgreSQL" in result.output


def test_remote_schema_migrate_explicit_predecessor_target(tmp_path, monkeypatch, runner):
    _remote_repo(tmp_path, monkeypatch)
    conn = _Connection()
    store = pg.PgStore(conn=conn, repo_id=tmp_path.name)
    monkeypatch.setattr(pg, "get_connection", lambda _url: store)
    targets = []

    def migrate(_store, *, target_version):
        targets.append(target_version)
        return {"from_version": 35, "to_version": 35, "applied_versions": [], "compatibility": {"compatible": True}}

    monkeypatch.setattr(pg_migrations, "migrate_schema", migrate)
    result = runner.invoke(cli, ["remote-schema", "migrate", "--target-version", "35", "--json"])
    assert result.exit_code == 0, result.output
    assert targets == [35] and json.loads(result.output)["to_version"] == 35
    assert conn.closed is True


@pytest.mark.parametrize(
    ("storage", "shown"),
    [
        (None, None),
        ({"available": True, "complete": True}, "installed"),
        ({"available": True, "complete": False}, "altered"),
        ({"available": False, "complete": True}, "not-installed"),
        ({"available": False, "complete": False}, "missing"),
    ],
)
def test_remote_schema_text_states_whether_historical_storage_is_installed(
    tmp_path, monkeypatch, runner, storage, shown
):
    _remote_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(
        pg, "get_connection",
        lambda _url: pg.PgStore(conn=_Connection(), repo_id=tmp_path.name),
    )
    handshake = {
        "work_api_version": "v1",
        "remote_schema": {"actual": 36},
        "compatible": True,
        "capabilities": {} if storage is None else {"historical_import_storage": storage},
    }
    monkeypatch.setattr(pg_migrations, "compatibility_handshake", lambda _store: handshake)
    monkeypatch.setattr(
        pg_migrations, "migrate_schema",
        lambda _store, target_version=None: {
            "from_version": 35, "to_version": 36, "applied_versions": [36],
            "compatibility": handshake,
        },
    )
    for command in ("check", "migrate"):
        result = runner.invoke(cli, ["remote-schema", command])
        assert result.exit_code == 0, result.output
        if shown is None:
            assert "historical_import_storage" not in result.output
        else:
            assert f"historical_import_storage={shown}\n" in result.output
