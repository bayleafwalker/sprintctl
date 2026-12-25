"""CLI boundaries for runtime schema checks and deployment migrations."""

from __future__ import annotations

import json

import pytest

from sprintctl import connection_errors, db, pg, pg_migrations, project_deps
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


_SECRET_URL = "postgresql://u:s3cret@db.invalid/work"
_URL_COMMANDS = {
    "check": (["remote-schema", "check"], "SPRINTCTL_URL", "--url"),
    "migrate": (["remote-schema", "migrate"], "SPRINTCTL_URL", "--url"),
    "stage": (["remote-schema", "stage-maintenance-bridge"], "SPRINTCTL_URL", "--url"),
    "to-remote": (["migrate-to-remote"], "SPRINTCTL_URL", "--url"),
    "backfill": (["remote-backfill", "--repo-id", "r", "--source-url", "postgresql://src.invalid/w"],
                 "SPRINTCTL_URL", "--url"),
    "backfill source": (["remote-backfill", "--repo-id", "r"], "SPRINTCTL_SOURCE_URL", "--source-url"),
}


@pytest.mark.parametrize("name", _URL_COMMANDS)
def test_a_missing_url_is_asked_for_in_the_environment_first(tmp_path, monkeypatch, runner, name):
    args, variable, option = _URL_COMMANDS[name]
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    for unset in ("SPRINTCTL_URL", "SPRINTCTL_SOURCE_URL", "SPRINTCTL_BACKEND"):
        monkeypatch.delenv(unset, raising=False)
    monkeypatch.setattr(pg, "get_connection", lambda _url: pytest.fail("connected without a URL"))
    result = runner.invoke(cli, args)
    assert result.exit_code == 1
    assert f"Set {variable}, or pass {option} (its password then shows in the process list)." in result.output
    shown = " ".join(runner.invoke(cli, [*args, "--help"]).output.split())
    assert f"${variable}" in shown and "shows in the process list" in shown


@pytest.mark.parametrize("backend", [None, "", "local"])
@pytest.mark.parametrize("name", ["check", "migrate", "stage", "backfill", "backfill source"])
def test_the_variable_and_the_option_reach_the_same_connection(tmp_path, monkeypatch, runner, name, backend):
    args, variable, option = _URL_COMMANDS[name]
    monkeypatch.chdir(tmp_path)
    for unset in ("SPRINTCTL_URL", "SPRINTCTL_SOURCE_URL", "SPRINTCTL_BACKEND"):
        monkeypatch.delenv(unset, raising=False)
    if backend is not None:
        monkeypatch.setenv("SPRINTCTL_BACKEND", backend)
    seen = []

    def connect(url):
        seen.append(url)
        if url == _SECRET_URL:
            raise OSError(f"cannot reach {url}")
        return pg.PgStore(_Connection(), "r")

    monkeypatch.setattr(pg, "get_connection", connect)
    if name == "backfill source":
        monkeypatch.setenv("SPRINTCTL_URL", "postgresql://dest.invalid/w")
    passed = runner.invoke(cli, [*args, option, _SECRET_URL])
    by_option, seen[:] = list(seen), []
    monkeypatch.setenv(variable, _SECRET_URL)
    result = runner.invoke(cli, args)
    assert seen == by_option and seen[-1] == _SECRET_URL
    assert result.exit_code == passed.exit_code == 1 and result.output == passed.output
    assert "s3cret" not in result.output


@pytest.mark.parametrize("name", _URL_COMMANDS)
def test_served_mode_refuses_them_however_the_url_is_given(tmp_path, monkeypatch, runner, name):
    args, variable, option = _URL_COMMANDS[name]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SPRINTCTL_BACKEND", "served")
    monkeypatch.setattr(pg, "get_connection", lambda _url: pytest.fail("connected in served mode"))
    by_option = runner.invoke(cli, [*args, option, _SECRET_URL])
    monkeypatch.setenv(variable, _SECRET_URL)
    by_variable = runner.invoke(cli, args)
    assert by_option.exit_code == by_variable.exit_code == 1
    assert "s3cret" not in by_option.output + by_variable.output


_OPTION_URL, _VARIABLE_URL = "postgresql://option.invalid/w", "postgresql://variable.invalid/w"


def _connections(monkeypatch, tmp_path, fail=()):
    """Every URL a command connects to, in order.  The ones in ``fail`` cannot be reached."""
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    for unset in ("SPRINTCTL_URL", "SPRINTCTL_SOURCE_URL", "SPRINTCTL_BACKEND"):
        monkeypatch.delenv(unset, raising=False)
    monkeypatch.setenv("SPRINTCTL_DB", str(tmp_path / "local.db"))
    local = db.get_connection(tmp_path / "local.db")
    db.init_db(local)
    local.close()
    seen = []

    def connect(url):
        seen.append(url)
        if url in fail:
            raise OSError("unreachable")
        connection = _Connection()
        connection.url = url
        return pg.PgStore(connection, "r")

    monkeypatch.setattr(pg, "get_connection", connect)
    return seen


@pytest.mark.parametrize("name", _URL_COMMANDS)
def test_the_option_wins_over_the_variable(tmp_path, monkeypatch, runner, name):
    args, variable, option = _URL_COMMANDS[name]
    seen = _connections(monkeypatch, tmp_path, fail=(_OPTION_URL, _VARIABLE_URL))
    monkeypatch.setenv("SPRINTCTL_URL", "postgresql://dest.invalid/w")
    monkeypatch.setenv(variable, _VARIABLE_URL)
    result = runner.invoke(cli, [*args, option, _OPTION_URL])
    assert result.exit_code == 1
    assert seen[-1] == _OPTION_URL and _VARIABLE_URL not in seen


def test_a_missing_source_is_never_taken_from_the_destination(tmp_path, monkeypatch, runner):
    seen = _connections(monkeypatch, tmp_path)
    monkeypatch.setenv("SPRINTCTL_URL", _VARIABLE_URL)
    for args in ([], ["--url", _OPTION_URL]):
        result = runner.invoke(cli, ["remote-backfill", "--repo-id", "r", "--yes", *args])
        assert result.exit_code == 1 and "Set SPRINTCTL_SOURCE_URL, or pass --source-url" in result.output
    monkeypatch.delenv("SPRINTCTL_URL")
    monkeypatch.setenv("SPRINTCTL_SOURCE_URL", _VARIABLE_URL)
    result = runner.invoke(cli, ["remote-backfill", "--repo-id", "r", "--yes"])
    assert result.exit_code == 1 and "destination Postgres URL required. Set SPRINTCTL_URL" in result.output
    assert seen == []


def test_backfill_reads_the_source_and_asks_before_it_writes_the_destination(tmp_path, monkeypatch, runner):
    seen = _connections(monkeypatch, tmp_path)
    monkeypatch.setenv("SPRINTCTL_SOURCE_URL", "postgresql://src.invalid/w")
    monkeypatch.setenv("SPRINTCTL_URL", "postgresql://dest.invalid/w")
    counts, written = iter([{"sprint": 1}, {"sprint": 0}] * 2), []
    monkeypatch.setattr(pg, "backfill_repo_row_counts", lambda _conn, _repo: next(counts))
    monkeypatch.setattr(pg, "uncopied_row_counts", lambda _conn, _repo: {})
    monkeypatch.setattr(project_deps, "count_active", lambda _conn, _repo: 0)
    monkeypatch.setattr(pg, "export_from_postgres", lambda conn, _repo: [conn.url])

    def write(store, records, **_kwargs):
        written.append((records, store.conn.url))
        raise RuntimeError("stop here")

    monkeypatch.setattr(pg, "import_ndjson", write)
    refused = runner.invoke(cli, ["remote-backfill", "--repo-id", "r"], input="n\n")
    assert "Proceed?" in refused.output and "Aborted." in refused.output and written == []
    runner.invoke(cli, ["remote-backfill", "--repo-id", "r", "--yes"])
    assert written == [(["postgresql://src.invalid/w"], "postgresql://dest.invalid/w")]
    assert seen == ["postgresql://src.invalid/w", "postgresql://dest.invalid/w"] * 2


def test_a_misplaced_source_url_is_sent_to_the_right_place():
    message = connection_errors.misplaced_connection_string(
        ["remote-backfill", "--repo-id", "r", f"SPRINTCTL_SOURCE_URL={_SECRET_URL}"], {})
    for place in ("SPRINTCTL_URL", "--url", "SPRINTCTL_SOURCE_URL", "--source-url"):
        assert place in message.split("pass one only")[1]
    assert "s3cret" not in message


@pytest.mark.parametrize("args", [
    ["--append", "--replace"], ["--append", "--undo-append", "x"], ["--verify-append", "x", "--undo-append", "x"],
    ["--append", "--export-file", "x"],
])
def test_backfill_modes_exclude_each_other(tmp_path, monkeypatch, runner, args):
    seen = _connections(monkeypatch, tmp_path)
    result = runner.invoke(cli, ["remote-backfill", "--repo-id", "r", *args])
    assert result.exit_code == 2 and "cannot be combined" in result.output
    assert seen == []


def test_an_undo_needs_only_the_destination_and_asks_first(tmp_path, monkeypatch, runner):
    from sprintctl import history_append

    seen, undone = _connections(monkeypatch, tmp_path), []
    monkeypatch.setattr(history_append, "undo", lambda store, import_id, dry_run: undone.append(
        (store.repo_id, import_id, dry_run)) or {"import_id": import_id, "state": "undone", "removed": {"ref": 2}})
    command = ["remote-backfill", "--repo-id", "r", "--undo-append", "the-id"]
    missing = runner.invoke(cli, command)
    assert missing.exit_code == 1 and "Set SPRINTCTL_URL" in missing.output
    monkeypatch.setenv("SPRINTCTL_URL", "postgresql://dest.invalid/w")
    refused = runner.invoke(cli, command, input="n\n")
    assert "Aborted." in refused.output and undone == []
    done = runner.invoke(cli, [*command, "--yes"])
    assert done.exit_code == 0 and "ref: 2 rows" in done.output
    assert undone == [("r", "the-id", False)]
    assert seen == ["postgresql://dest.invalid/w"] * 2


def test_history_events_cannot_be_written_as_notes():
    from sprintctl import contracts

    for kind in (contracts.ITEM_APPENDED_EVENT_TYPE, contracts.HISTORY_APPENDED_EVENT_TYPE):
        assert contracts.is_archive_only_event_type(kind)


def test_a_source_file_goes_only_with_an_append_or_its_check(tmp_path, monkeypatch, runner):
    seen = _connections(monkeypatch, tmp_path)
    (tmp_path / "f.json").write_text("{}")
    base = ["remote-backfill", "--repo-id", "r", "--source-file", "f.json"]
    for args in ([], ["--replace"], ["--append", "--source-url", _OPTION_URL]):
        result = runner.invoke(cli, [*base, *args])
        assert result.exit_code == 2 and "--source-file goes with" in result.output
    assert seen == []
