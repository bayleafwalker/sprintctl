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
    # With "@host" missing, "user:left@right" is a well-formed string whose host is
    # "right". No reader can tell that it was meant as a password.
    return forms if "@" in password else [*forms, f"postgresql://user:{password}"]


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
        "remote-backfill source": (["remote-backfill", "--source-url", url, "--url", url, "--repo-id", "r", "--yes"], None),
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


def test_a_well_formed_string_keeps_the_drivers_reason():
    pytest.importorskip("psycopg")
    from sprintctl import pg

    with pytest.raises(Exception, match="Connection refused|connection failed") as caught:
        pg.get_connection("postgresql://user:Qx7Lk2Wv%40Rt9Jm4Hs@127.0.0.1:1/work")
    _assert_no_fragment(str(caught.value))


def test_only_one_place_opens_a_connection():
    """A new direct connect would hand callers the driver's own exception."""
    sites = []
    for path in sorted((ROOT / "sprintctl").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(function):
                    if isinstance(node, ast.Attribute) and node.attr in {"connect", "ConnectionPool", "AsyncConnectionPool"}:
                        owner = ast.unparse(node.value)
                        if "sqlite" not in owner:
                            sites.append((path.relative_to(ROOT).as_posix(), function.name, owner))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in {"psycopg", "psycopg_pool"}:
                assert not {alias.name for alias in node.names} & {"connect", "Connection", "AsyncConnection", "ConnectionPool"}, path
    assert sites == [("sprintctl/pg.py", "_connect", "psycopg")]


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


@pytest.mark.parametrize("value", [URL, "postgresql://user:Qx7L k2Wv@db.invalid/work", "host=db.invalid password=Qx7Lk2Wv"])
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
    ],
)
def test_a_connection_string_in_another_argument_is_refused(args, workspace, runner):
    result = runner.invoke(cli, args)
    assert result.exit_code == 1
    assert "connection string" in result.output
    _assert_no_fragment(result.output)


@pytest.mark.parametrize("setting", ["SPRINTCTL_BACKEND", "SPRINTCTL_VUORO_PROFILE"])
def test_a_bare_secret_in_a_mode_or_path_setting_is_not_repeated(setting, workspace, monkeypatch, runner):
    if setting == "SPRINTCTL_VUORO_PROFILE":
        monkeypatch.setenv("SPRINTCTL_BACKEND", "served")
    monkeypatch.setenv(setting, "Qx7Lk2WvRt9Jm4Hs")
    for args in (["status"], ["doctor"], ["doctor", "--json"]):
        result = runner.invoke(cli, args)
        _assert_no_fragment(result.output, setting)


def test_ordinary_values_and_prose_are_left_alone():
    check = connection_errors.misplaced_connection_string
    assert check(["remote-schema", "check", "--url", URL], {"SPRINTCTL_URL": URL, "SPRINTCTL_TEST_PG_URL": URL}) is None
    assert check(["remote-backfill", f"--source-url={URL}"], {"OTHER": URL}) is None
    assert check(["item", "note", "--summary", f"Reject {URL} here"], {}) is None
    assert check(["--db", "/tmp/a@b:c.db"], {"SPRINTCTL_DB": "/tmp/a@b:c.db", "SPRINTCTL_REPO_ID": "a-b"}) is None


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
