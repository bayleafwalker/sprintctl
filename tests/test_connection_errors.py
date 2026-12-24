"""No output may repeat a password, or a piece of one, from a connection string."""

from __future__ import annotations

import ast
import logging
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

import pytest

from sprintctl import connection_errors
from sprintctl.cli import cli

ROOT = Path(__file__).resolve().parents[1]
#: One long run of digits and letters on each side of every reserved character.
AWKWARD = ["@", "&", "/", "?", "#", "%", "%zz", "%40", ":", "=", "[", "]", " ", "'", '"', "\\", "\n", "+", ";", ","]
PASSWORDS = [f"Qx7Lk2Wv{character}Rt9Jm4Hs" for character in AWKWARD]
PASSWORDS += ["Qx7Lk2Wv@Rt9J/m4Hs:Bn6Yc3Zd", "Qx7Lk2Wv:5432/Rt9Jm4Hs@Bn6Yc3Zd"]


def _forms(password: str) -> list[str]:
    forms = [
        f"postgresql://user:{password}@127.0.0.1:1/work",
        f"postgres://127.0.0.1:1/work?user=u&password={password}",
        f"host=127.0.0.1 port=1 user=u password={password}",
        f"password={password}",
        password,
    ]
    return [*forms, f"postgresql://user:{password}"]


CASES = [url for password in PASSWORDS for url in _forms(password)]


def _assert_no_fragment(text: str, *sources: str) -> None:
    pieces = {piece[i : i + 4] for piece in ("Qx7Lk2Wv", "Rt9Jm4Hs", "Rt9J", "m4Hs", "Bn6Yc3Zd") for i in range(len(piece) - 3)}
    found = sorted(piece for piece in pieces if piece in text)
    assert not found, (found, sources, text)


@pytest.mark.parametrize("url", CASES)
def test_the_connect_path_never_carries_the_drivers_text(url):
    pytest.importorskip("psycopg")
    from sprintctl import pg

    with pytest.raises(Exception) as caught:
        pg.get_connection(url)
    error = caught.value
    _assert_no_fragment("".join(traceback.format_exception(error)) + repr(error), url)
    assert error.__cause__ is None and error.__context__ is None


def _entry_points(source: Path, url: str) -> dict[str, tuple[list[str], str | None]]:
    return {
        "remote-schema check": (["remote-schema", "check", "--json", "--url", url], None),
        "remote-schema migrate": (["remote-schema", "migrate", "--url", url], None),
        "migrate-to-remote": (["migrate-to-remote", "--db", str(source), "--repo-id", source.parent.name, "--yes", "--url", url], None),
        "remote-backfill source": (["remote-backfill", "--repo-id", "r", "--source-url", url, "--url", url, "--repo-id", "r", "--yes"], None),
        "environment": (["remote-schema", "check"], url),
        "doctor": (["doctor", "--json"], url),
        "status": (["status"], url),
    }


ENTRY_POINTS = list(_entry_points(Path("x"), "x"))


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    from sprintctl import db

    (tmp_path / ".git").mkdir()
    source = tmp_path / "source.db"
    conn = db.get_connection(source)
    db.init_db(conn)
    conn.close()
    monkeypatch.chdir(tmp_path)
    for name in ("SPRINTCTL_BACKEND", "SPRINTCTL_VUORO_PROFILE", "SPRINTCTL_URL", "SPRINTCTL_REPO_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SPRINTCTL_DB", str(source))
    return source


@pytest.mark.parametrize("name", ENTRY_POINTS)
def test_no_entry_point_prints_a_fragment(name, workspace, monkeypatch, runner, caplog):
    pytest.importorskip("psycopg")
    caplog.set_level(logging.INFO)
    for url in CASES[::4]:
        args, setting = _entry_points(workspace, url)[name]
        if setting is not None:
            monkeypatch.setenv("SPRINTCTL_URL", setting.replace("\0", ""))
        result = runner.invoke(cli, args)
        shown = result.output + caplog.text
        if result.exception is not None:
            shown += "".join(traceback.format_exception(result.exception))
        _assert_no_fragment(shown, name, url)
        if name not in {"doctor", "status"}:
            assert result.exit_code != 0
            assert "could not connect" in result.output, result.output


def test_a_failure_names_a_useful_reason():
    pytest.importorskip("psycopg")
    from sprintctl import pg

    with pytest.raises(Exception, match="connection refused; check that the server runs") as caught:
        pg.get_connection("postgresql://user:Qx7Lk2Wv%40Rt9Jm4Hs@127.0.0.1:1/work")
    _assert_no_fragment(str(caught.value))


@pytest.mark.parametrize("message, reason", [
    ('connection failed: FATAL:  password authentication failed for user "{0}"', "refused the user name or password"),
    ('FATAL:  database "{0}" does not exist', "database or role does not exist"),
    ('definition of service "{0}" not found', "check the host, port, database"),
    ('invalid sslmode value: "{0}"', "check the host, port, database"),
    ("failed to resolve host '{0}'", "host name was not found"),
    ("connection timeout expired {0}", "timed out"),
])
def test_every_reason_is_fixed_text(message, reason):
    class OperationalError(Exception):
        pass

    error = OperationalError(message.format("Qx7Lk2WvRt9Jm4Hs"))
    text = connection_errors.describe(error)
    assert reason in text and text.endswith("(OperationalError)")
    _assert_no_fragment(text)
    # Describing the result again, as a command does, keeps the reason.
    assert connection_errors.describe(OperationalError(text)) == text


@pytest.mark.parametrize("setting", ["PGPORT", "PGSERVICE", "PGSSLMODE", "PGHOSTADDR", "PGHOST"])
def test_a_misused_driver_variable_is_not_repeated(setting, workspace, monkeypatch, runner):
    pytest.importorskip("psycopg")
    monkeypatch.setenv(setting, "postgresql://user:Qx7Lk2Wv@Rt9Jm4Hs@127.0.0.1/work")
    result = runner.invoke(cli, ["remote-schema", "check", "--url", "postgresql:///work"])
    assert result.exit_code == 1 and "could not connect" in result.output
    _assert_no_fragment(result.output, setting)


def _connection_sites(source: str) -> list[tuple[str, str]]:
    """Every use of a driver connect in ``source``, with the enclosing function."""
    sites = []

    def visit(node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        names = {"connect", "Connection", "AsyncConnection", "ConnectionPool", "AsyncConnectionPool"}
        if isinstance(node, ast.Attribute) and node.attr in names and "sqlite" not in ast.unparse(node.value):
            sites.append((function, ast.unparse(node)))
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in {"psycopg", "psycopg_pool"}:
            sites.extend((function, alias.name) for alias in node.names if alias.name in names)
        elif isinstance(node, ast.Call) and ast.unparse(node.func) in {"getattr", "importlib.import_module", "__import__"}:
            if "psycopg" in ast.unparse(node):
                sites.append((function, ast.unparse(node)))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(source), "")
    return sites


def test_only_one_place_opens_a_connection():
    """A new direct connect would hand callers the driver's own exception."""
    found = {
        path.relative_to(ROOT).as_posix(): sites
        for path in sorted((ROOT / "sprintctl").rglob("*.py"))
        if (sites := _connection_sites(path.read_text(encoding="utf-8")))
    }
    assert found == {"sprintctl/pg.py": [("_connect", "psycopg.connect")]}


@pytest.mark.parametrize("source", [
    "def f():\n    return psycopg.connect(url)",
    "factory = lambda: psycopg.connect(url)",
    "opened = getattr(psycopg, 'connect')(url)",
    "from psycopg import connect as c",
    "class A:\n    pool = ConnectionPools.psycopg_pool.ConnectionPool(url)",
])
def test_the_site_check_sees_each_way_to_connect(source):
    assert _connection_sites(source)


URL = "postgresql://user:Qx7Lk2Wv@db.invalid/work"
MISPLACED = [
    (["status"], "SPRINTCTL_BACKEND"),
    (["doctor", "--json"], "SPRINTCTL_BACKEND"),
    (["doctor", "--json"], "SPRINTCTL_DB"),
    (["doctor"], "SPRINTCTL_REPO_ID"),
    (["status"], "SPRINTCTL_REPO_ID"),
    (["status"], "SPRINTCTL_VUORO_PROFILE"),
    (["sprint", "list"], "SPRINTCTL_RUNTIME_SESSION_ID"),
]


#: Forms in which no password can be recognised for certain are refused as well.
UNCLEAR = [
    "postgresql://u:Qx7Lk2Wv", "postgresql://u:Qx7Lk2Wv/Rt9Jm4Hs", "postgresql://u/x:Qx7Lk2Wv@h/w",
    "postgresql://h/w?pass%77ord=Qx7Lk2Wv", "PGPASSWORD=Qx7Lk2Wv", "postgresql+psycopg://u:Qx7Lk2Wv/Rt9Jm4Hs@h/w",
    "postgresql+psycopg://u:Qx7Lk2Wv Rt9Jm4Hs@h/w", "postgresql+psycopg://u:Qx7Lk2Wv",
    "postgresql:/u:Qx7Lk2Wv@h/w", "postgresql//u:Qx7Lk2Wv@h/w", "https://user:Qx7Lk2Wv@db.invalid/work",
]


@pytest.mark.parametrize(
    "value", [URL, "postgresql://user:Qx7L k2Wv@db.invalid/work", "host=db.invalid password=Qx7Lk2Wv", *UNCLEAR]
)
@pytest.mark.parametrize(("args", "setting"), MISPLACED)
def test_a_connection_string_in_another_setting_is_refused_by_name(args, setting, value, workspace, monkeypatch, runner):
    monkeypatch.setenv(setting, value)
    result = runner.invoke(cli, args)
    assert result.exit_code == 1
    assert f"{setting} holds a connection string" in result.output
    _assert_no_fragment(result.output)
    assert not list(workspace.parent.glob("*:*"))


@pytest.mark.parametrize(
    "args",
    [
        ["remote-schema", "check", URL],
        ["db", "integrity", URL],
        ["export", "--sprint-id", "1", "--output", URL],
        ["import", f"--file={URL}"],
        ["--repo-id", URL, "status"],
        ["migrate-to-remote", "--db", "host=db.invalid password=Qx7Lk2Wv"],
        [URL],
        ["--repo-id", "postgresql://db.invalid/work?user=u&password=Qx7Lk2Wv", "status"],
        ["import", "--file", "sslmode=require password=Qx7Lk2Wv"],
        ["import", "--file", "service=work password=Qx7Lk2Wv"],
        ["import", "--file", f"'{URL}'"],
        ["import", "--file", f"jdbc:{URL}"],
        ["export", "--sprint-id", "1", "--output", f"SPRINTCTL_URL={URL}"],
        [f"SPRINTCTL_URL={URL}"],
        ["remote-schema", "check", "--json", URL],
        ["item", "ref", "add", "--id", "1", "--type", "command", "--url", URL],
        ["remote-backfill", f"--repo-id={URL}"],
        *([value] for value in UNCLEAR),
        *(["import", "--file", value] for value in UNCLEAR),
        *(["export", "--sprint-id", "1", "--output", value] for value in UNCLEAR),
        *(["item", "ref", "add", "--id", "1", "--type", "command", "--url", value] for value in UNCLEAR),
        ["item", "ref", "add", "--id", "1", "--type", "command", "--label", "migrate-to-remote", "--url", URL],
        ["--repo-id", "remote-schema", "session", "resume", "--url", URL],
        ["item", "status", "--id", "1", "--status", "active", "--reason", URL],
        ["result", "packet", "create", "--acceptance", URL],
        ["result", "packet", "create", f"--acceptance={URL}"],
    ],
)
def test_a_connection_string_in_another_argument_is_refused(args, workspace, runner):
    result = runner.invoke(cli, args)
    assert result.exit_code == 1
    assert "connection string" in result.output
    _assert_no_fragment(result.output)


@pytest.mark.parametrize("args", [
    ["remote-schema", "check", "--url", "postgresql://u:Qx7Lk2Wv", "Rt9Jm4Hs@h/w"],
    ["remote-schema", "check", "--url=host=h password=Qx7Lk2Wv", "Rt9Jm4Hs"],
    ["remote-schema", "check", "--url", "postgresql://u:Qx7Lk2Wv", "--Rt9Jm4Hs@h/w"],
    ["migrate-to-remote", "--url", "postgresql://u:Qx7Lk2Wv", "Rt9Jm4Hs@h/w"],
    ["remote-backfill", "--repo-id", "r", "--source-url", "postgresql://u:Qx7Lk2Wv", "Rt9Jm4Hs@h/w"],
    ["remote-schema", "--url", "postgresql://u:Qx7Lk2Wv", "Rt9Jm4Hs@h/w"],
])
def test_the_rest_of_an_unquoted_connection_string_is_not_repeated(args, workspace, runner):
    result = runner.invoke(cli, args)
    assert result.exit_code == 2
    assert "put quotes around the connection string" in result.output
    _assert_no_fragment(result.output)


def test_other_usage_errors_still_name_the_word(workspace, runner):
    assert "'extra'" in runner.invoke(cli, ["remote-schema", "check", "extra"]).output.replace("(extra)", "'extra'")
    assert "itme" in runner.invoke(cli, ["itme"]).output


BARE_SETTINGS = [
    "SPRINTCTL_BACKEND", "SPRINTCTL_VUORO_PROFILE", "SPRINTCTL_REPO_ID", "SPRINTCTL_PROJECTION_READS",
    "SPRINTCTL_RESERVATION_INTERRUPT_AFTER_DAYS",
    "SPRINTCTL_STALE_THRESHOLD", "SPRINTCTL_PENDING_STALE_THRESHOLD",
]


@pytest.mark.parametrize("setting", BARE_SETTINGS)
def test_a_bare_secret_in_a_mode_name_or_number_is_not_repeated(setting, workspace, monkeypatch, runner):
    marker = workspace.parent / ".sprintctl"
    marker.mkdir()
    (marker / "backend.json").write_text('{"backend": "local", "repo_id": "here"}', encoding="utf-8")
    runner.invoke(cli, ["sprint", "create", "--name", "S", "--status", "active"])
    if setting == "SPRINTCTL_VUORO_PROFILE":
        if sys.version_info < (3, 12):
            pytest.skip("served mode needs Python 3.12")
        monkeypatch.setenv("SPRINTCTL_BACKEND", "served")
    monkeypatch.setenv(setting, "Qx7Lk2WvRt9Jm4Hs")
    named = False
    for args in (["status"], ["doctor"], ["doctor", "--json"], ["reservation", "list"], ["maintain", "check"],
                 ["maintain", "sweep"], ["projection-reads", "status"], ["reservation", "sweep"]):
        result = runner.invoke(cli, args)
        shown = result.output + "".join(traceback.format_exception(result.exception) if result.exception else [])
        _assert_no_fragment(shown, setting, str(args))
        named = named or setting in shown or "repo_id" in shown and "mismatch" in shown
    assert named, "no command reported the setting"


def test_a_bad_stale_after_setting_is_not_repeated(monkeypatch):
    from sprintctl import reservation_policy

    monkeypatch.setenv("SPRINTCTL_RESERVATION_STALE_AFTER_HOURS", PASSWORDS[0])
    with pytest.raises(ValueError, match="SPRINTCTL_RESERVATION_STALE_AFTER_HOURS must be a positive number") as caught:
        reservation_policy.stale_after()
    assert caught.value.__context__ is None
    _assert_no_fragment(str(caught.value))


def test_a_refused_repository_flag_is_not_repeated(workspace, runner):
    for args in (["--repo-id", "Qx7Lk2WvRt9Jm4Hs", "status"],
                 ["migrate-to-remote", "--repo-id", "Qx7Lk2WvRt9Jm4Hs", "--url", "postgresql:///work", "--yes"]):
        result = runner.invoke(cli, args)
        assert result.exit_code == 1, result.output
        _assert_no_fragment(result.output, str(args))


@pytest.mark.parametrize("name", ["SPRINTCTL_REMOTE_SCHEMA_MODE", "SPRINTCTL_MIGRATION_LOCK_TIMEOUT"])
def test_the_hosted_owner_does_not_repeat_a_setting(name, monkeypatch):
    from sprintctl import pg_migrations

    environ = dict([(name, PASSWORDS[0])])
    monkeypatch.setenv(name, PASSWORDS[0])
    with pytest.raises(RuntimeError, match=name) as caught:
        if name == "SPRINTCTL_REMOTE_SCHEMA_MODE":
            pg_migrations.startup_schema_handshake(None, environ)
        else:
            pg_migrations.migrate_schema(None)
    _assert_no_fragment("".join(traceback.format_exception(caught.value)))


def test_ordinary_values_and_prose_are_left_alone():
    check = connection_errors.misplaced_connection_string
    assert check(["remote-schema", "check", "--url", URL], {"SPRINTCTL_URL": URL, "SPRINTCTL_TEST_PG_URL": URL}) is None
    assert check(["remote-backfill", f"--source-url={URL}"], {"OTHER": URL}) is None
    for text in (f"Reject {URL} here", URL, "password = must rotate", "postgres://localhost: ask ops@team"):
        assert check(["item", "note", "--id", "1", "--summary", text], {}) is None
        assert check(["item", "add", f"--title={text}"], {}) is None
    assert check(["--repo-id", "here", "remote-schema", "check", "--url", URL], {}) is None
    assert check(["takeup", "take", "--context", "the password = b field is unlabeled"], {}) is None
    for link in ("https://h:443/a@b", "http://localhost:3000/@fs/x", "https://o.invalid/x?password=reset",
                 "https://www.postgresql.org/docs/", "https://h/postgresql/x"):
        assert check(["item", "ref", "add", "--id", "1", "--type", "doc", "--url", link], {"SPRINTCTL_NOTE": link}) is None
    for value in ("/tmp/a@b:c.db", "https://example.invalid/a?b=c@d", "ssh://git@example.invalid/x", "a-b", "--password-file"):
        assert check(["--db", value], {"SPRINTCTL_DB": value, "SPRINTCTL_REPO_ID": "a-b"}) is None


def test_the_installed_command_prints_no_fragment(workspace):
    """The console entry point, with the interpreter's own traceback handling."""
    pytest.importorskip("psycopg")
    if shutil.which(sys.executable) is None:  # pragma: no cover
        pytest.skip("no interpreter path")
    program = "from sprintctl.cli import cli; cli()"
    for url in (CASES[0], CASES[3], CASES[6], PASSWORDS[0]):
        done = subprocess.run(
            [sys.executable, "-c", program, "remote-schema", "check", "--url", url],
            capture_output=True, text=True, timeout=60, check=False,
        )
        assert done.returncode != 0
        _assert_no_fragment(done.stdout + done.stderr, url)


SECRET = "Qx7Lk2WvRt9Jm4Hs"  # synthetic; gitleaks:allow
needs_served_mode = pytest.mark.skipif(sys.version_info < (3, 12), reason="served mode needs Python 3.12")
SERVED_COMMANDS = [
    ["authority", "reconcile", "--json"],
    ["authority", "sync"],
    ["item", "status", "--id", "4", "--status", "active", "--actor", "worker"],
    ["item", "show", "--id", "4"],
    ["item", "list", "--sprint-id", "1"],
    ["sprint", "status", "--id", "1", "--status", "active", "--actor", "worker"],
    ["next-work", "--sprint-id", "1", "--json"],
    ["doctor", "--json"],
]


@needs_served_mode
@pytest.mark.parametrize("args", SERVED_COMMANDS, ids=lambda args: " ".join(args[:2]))
def test_a_served_command_does_not_print_what_the_client_raised(args, tmp_path, monkeypatch, runner):
    from sprintctl import served, vuoro_credentials
    from tests.test_served_authority_sync import _append_observation, _configure_served_repo

    _configure_served_repo(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(vuoro_credentials, "resolve_file_credential", lambda _ref: "token")
    _append_observation(tmp_path)

    def fail(*_args, **_kwargs):
        raise RuntimeError(f"cannot use {SECRET} here")

    for name, value in vars(served).items():
        if not name.startswith("_") and callable(value) and getattr(value, "__module__", "") == served.__name__ \
                and not isinstance(value, type):
            monkeypatch.setattr(served, name, fail)
    result = runner.invoke(cli, args)
    _assert_no_fragment(result.output, *args)
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert "the served client failed" in result.output or "unavailable" in result.output, result.output


def test_a_served_failure_keeps_only_text_written_for_the_operator():
    from sprintctl.served import ServedRequestError

    describe = connection_errors.describe_served

    class Refused(Exception):
        code, status_code = "item-not-found", 404

    class Unusable(Exception):
        code, status_code = "transport-error", 502

    Refused.__module__ = Unusable.__module__ = "vuoro_client.errors"
    assert describe(Refused("item-not-found: Item #1 not found")) == "item-not-found: Item #1 not found"
    assert describe(ServedRequestError("needs a key")) == "needs a key"
    assert describe(Unusable(f"transport-error: <html>{SECRET}")) == (
        "transport-error: the server answered HTTP 502 without a usable result"
    )
    for error in (RuntimeError(SECRET), ValueError(SECRET), ConnectionResetError(f"{SECRET} reset by peer")):
        text = describe(error)
        _assert_no_fragment(text)
        assert text.endswith(f"({type(error).__name__})")


def _raw_served_output(source: str) -> list[int]:
    """Lines where a broad handler around a served call formats the exception itself."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Try) or not any(
            isinstance(name, ast.Name) and name.id == "_served"
            for statement in node.body for name in ast.walk(statement)
        ):
            continue
        for handler in node.handlers:
            caught = {name.id for name in ast.walk(handler.type or ast.Name("Exception")) if isinstance(name, ast.Name)}
            if not (caught & {"BaseException", "Exception", "RuntimeError"} and handler.name):
                continue
            for inner in ast.walk(ast.Module(handler.body, [])):
                shown = []
                if isinstance(inner, ast.FormattedValue):
                    shown = [inner.value]
                elif isinstance(inner, ast.Call) and getattr(inner.func, "attr", "") in {"echo", "ClickException"}:
                    shown = inner.args
                elif isinstance(inner, ast.Assign):
                    shown = [inner.value]
                for value in shown:
                    if isinstance(value, ast.Call) and getattr(value.func, "id", "") in {"str", "repr"} and value.args:
                        value = value.args[0]
                    if isinstance(value, ast.Name) and value.id == handler.name:
                        lines.append(inner.lineno if hasattr(inner, "lineno") else handler.lineno)
    return lines


def test_no_handler_around_a_served_call_prints_the_exception():
    found = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((ROOT / "sprintctl").rglob("*.py"))
        if (lines := _raw_served_output(path.read_text(encoding="utf-8")))
    }
    assert found == {}
    sample = "try:\n    _served.x()\nexcept Exception as exc:\n    {}"
    for body in ('click.echo(f"failed: {exc}")', "click.echo(str(exc))", 'result["error"] = str(exc)'):
        assert _raw_served_output(sample.replace("{}", body, 1)), body
        both = sample.replace("except Exception", "except (ValueError, RuntimeError)")
        assert _raw_served_output(both.replace("{}", body, 1)), body


#: Functions that may be given a failed served call's exception; none repeats a client's or driver's text.
DESCRIBERS = {
    "_connection_errors.describe_served", "_served_condition", "_served_failure_detail", "_served_stream_blocker",
}


def _exception_receivers(source: str) -> set[str]:
    """Functions to which a handler around a served call passes the exception itself."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Try) and any(
            isinstance(name, ast.Name) and name.id == "_served"
            for statement in node.body for name in ast.walk(statement)
        ):
            found |= {
                ast.unparse(call.func) for handler in node.handlers for call in ast.walk(handler)
                if isinstance(call, ast.Call) and any(
                    isinstance(value, ast.Name) and value.id == handler.name
                    for value in [*call.args, *(keyword.value for keyword in call.keywords)])
            }
    return found - {"isinstance", "str"}  # Printing str(exc) is what _raw_served_output finds.


def test_only_known_functions_describe_a_failed_served_call():
    """A classifier that formats the exception is as bad as a handler that does."""
    found = set().union(*(
        _exception_receivers(path.read_text(encoding="utf-8")) for path in (ROOT / "sprintctl").rglob("*.py")))
    assert found == DESCRIBERS
    sample = "try:\n    _served.x()\nexcept Exception as exc:\n    {}"
    for body in ("found(explain(exc))", "found(detail=explain(error=exc))"):
        assert _exception_receivers(sample.replace("{}", body)) == {"explain"}, body


@pytest.mark.parametrize("endpoint", [
    f"https://user:{SECRET}@h.invalid/", f"https://user:12/{SECRET}@h.invalid/", f"https://user:12#{SECRET}@h.invalid",
    f"https://user:12?{SECRET}@h.invalid", f"https://h.invalid/?token={SECRET}", f"https://h.invalid/#{SECRET}"])
def test_an_endpoint_with_a_password_is_refused(endpoint, tmp_path):
    from sprintctl import backend

    profile = {"schema_version": backend.SERVED_PROFILE_SCHEMA_VERSION, "id": "p", "credential_ref": "file:~/x",
               "target": {"environment_id": "e", "endpoint": endpoint}}
    with pytest.raises(backend.BackendConfigError, match="must not contain a user name or password") as caught:
        backend._load_served_profile_from_mapping(profile, tmp_path / "p.json")
    _assert_no_fragment(str(caught.value))
    profile["target"]["endpoint"] = "https://h.invalid:8443/a"
    assert backend._load_served_profile_from_mapping(profile, tmp_path / "p.json").endpoint == "https://h.invalid:8443/a"


def test_a_refused_marker_or_profile_value_is_not_repeated(tmp_path):
    from sprintctl import backend

    marker = tmp_path / "backend.json"
    marker.write_text(f'{{"backend": "{SECRET}"}}', encoding="utf-8")
    with pytest.raises(backend.BackendConfigError, match="not recognized") as caught:
        backend._load_marker(marker)
    _assert_no_fragment(str(caught.value))
    with pytest.raises(backend.BackendConfigError, match="unsupported schema_version") as caught:
        backend._load_served_profile_from_mapping({"schema_version": SECRET}, marker)
    _assert_no_fragment(str(caught.value))


def _refused(body):
    """The shape of an httpx.HTTPStatusError from a refused handshake or catalog read."""
    error = RuntimeError(f"Client error for url https://user:{SECRET}@h.invalid")
    error.response = type("Response", (), {"status_code": 401, "json": staticmethod(lambda: body)})()
    return error


@needs_served_mode
@pytest.mark.parametrize("stage", ["catalog_operation_names", "identity_current"])
@pytest.mark.parametrize("error", [
    RuntimeError(f"cannot use {SECRET} here"), TimeoutError(SECRET), ConnectionRefusedError(SECRET), KeyError(SECRET),
    _refused({"error": {"code": "identity-revoked", "message": SECRET}}),
    _refused({"error": {"code": SECRET, "message": "no"}}), _refused({"error": SECRET}),
], ids=["runtime", "timeout", "connection", "key", "message", "code", "shape"])
def test_the_doctor_repeats_nothing_from_a_failed_served_check(stage, error, tmp_path, monkeypatch, runner):
    pytest.importorskip("vuoro_client")
    from sprintctl import doctor, served, vuoro_credentials
    from tests.test_served_authority_sync import _configure_served_repo

    def fail(*_args, **_kwargs):
        raise error

    _configure_served_repo(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(vuoro_credentials, "resolve_file_credential", lambda _ref: "token")
    monkeypatch.setattr(served, "catalog_operation_names", lambda _profile: set(doctor._SERVED_EXPECTED_OPERATIONS))
    monkeypatch.setattr(served, stage, fail)
    for args in (["doctor"], ["doctor", "--json"]):
        result = runner.invoke(cli, args)
        assert result.exit_code in {1, 3, 4, 5}, result.output
        assert "served-" in result.output
        _assert_no_fragment(result.output, *args)


@needs_served_mode
def test_the_doctor_does_not_name_the_repository_another_answer_was_for(tmp_path, monkeypatch):
    pytest.importorskip("vuoro_client")
    from types import SimpleNamespace
    from sprintctl import doctor, served, vuoro_credentials

    monkeypatch.setattr(vuoro_credentials, "resolve_file_credential", lambda _ref: "token")
    monkeypatch.setattr(served, "catalog_operation_names", lambda _profile: set(doctor._SERVED_EXPECTED_OPERATIONS))
    monkeypatch.setattr(served, "identity_current", lambda *_a, **_k: {"actor": "a", "repo_id": SECRET})
    profile = SimpleNamespace(credential_ref="file:/x", name="p", endpoint="https://h.invalid", expected_environment="e")
    result = doctor._probe_served_backend({}, profile, repo_id="here")
    assert result["identity_error"] == "the server answered for another repository"
    _assert_no_fragment(str(result))
