"""Two clean clients against a disposable served stack, over real HTTP.

Each client is a separate process tree with its own HOME, checkout, profile,
credential and outbox.  Everything here is synthetic and on loopback.  The
gateway-admission job runs this file and refuses a skip.
"""

from __future__ import annotations

from contextlib import closing
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time

import pytest

from tests._served_stack import ENVIRONMENT, REPO_ID, write_certificate
from tests.test_native_proposal_intake import payload

pytest.importorskip("uvicorn", reason="the gateway-test extra is absent")
pytest.importorskip("vuoro_service", reason="the gateway-test extra is absent")
pytest.importorskip("vuoro_client", reason="the served extra is absent")

ROOT = Path(__file__).resolve().parents[1]
AUTHORITIES = ["work:read", "work:write", "work:lifecycle", "work:sprint", "work:claim", "work:evidence"]


class Stack:
    def __init__(self, root: Path, *missing_operations: str):
        self.root = root
        root.mkdir()
        _, self.certificate = write_certificate(root)
        self.tokens: dict[str, dict] = {}
        self._save()
        self.process = subprocess.Popen(
            [sys.executable, "-m", "tests._served_stack", str(root), *missing_operations],
            cwd=ROOT, stdout=subprocess.PIPE, text=True,
        )
        line = self.process.stdout.readline()
        assert line.strip().isdigit(), "the served stack did not start"
        self.endpoint = f"https://127.0.0.1:{int(line)}"

    def _save(self) -> None:
        temporary = self.root / "tokens.tmp"
        temporary.write_text(json.dumps(self.tokens))
        os.replace(temporary, self.root / "tokens.json")

    def issue(self, token: str, actor: str, *, repo_ids=(REPO_ID,)) -> str:
        self.tokens[token] = {"actor": actor, "repo_ids": list(repo_ids), "authorities": AUTHORITIES}
        self._save()
        return token

    def revoke(self, token: str) -> None:
        self.tokens[token]["revoked"] = True
        self._save()

    def stop(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()


class Client:
    """One external user's machine: nothing is shared with another client."""

    def __init__(self, root: Path, endpoint: str, token: str, certificate: Path):
        self.home, self.repo = root / "home", root / "repo"
        self.credential = self.home / "credential"
        self.marker = self.repo / ".sprintctl" / "backend.json"
        self.marker.parent.mkdir(parents=True)
        self.home.mkdir()
        (self.repo / ".git").mkdir()
        self.marker.write_text(json.dumps({"backend": "served", "repo_id": REPO_ID}))
        self.set_token(token)
        profile = self.home / "profile.json"
        profile.write_text(json.dumps({
            "schema_version": "vuoro-client-profile/v1", "id": "onboarding",
            "target": {"environment_id": ENVIRONMENT, "endpoint": endpoint},
            "credential_ref": f"file:{self.credential}",
        }))
        self.env = {
            "HOME": str(self.home), "PATH": os.environ["PATH"], "PYTHONPATH": str(ROOT),
            "SPRINTCTL_BACKEND": "served", "SPRINTCTL_VUORO_PROFILE": str(profile),
            "SSL_CERT_FILE": str(certificate),
            "SPRINTCTL_RUNTIME_SESSION_ID": f"session-{root.name}",
        }

    def set_token(self, token: str) -> None:
        self.credential.write_text(token + "\n")
        self.credential.chmod(0o600)

    def run(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "sprintctl", *args], cwd=self.repo, env=self.env,
            capture_output=True, text=True, timeout=timeout,
        )

    def json(self, *args: str):
        result = self.run(*args, "--json")
        assert result.returncode == 0, (args, result.stdout, result.stderr)
        return json.loads(result.stdout)

    def doctor(self, expected_exit: int) -> dict:
        result = self.run("doctor", "--json")
        assert result.returncode == expected_exit, (
            [line for line in result.stdout.splitlines() if "message" in line], result.stderr)
        return json.loads(result.stdout)

    def condition(self, expected_exit: int) -> dict:
        """Return the only served finding of a doctor that must fail this way."""
        report = self.doctor(expected_exit)
        [finding] = [f for f in report["findings"] if f["code"].startswith("served-")]
        assert finding["severity"] == "error" and finding["guidance"]
        assert self.credential.read_text().strip() not in json.dumps(report)
        return finding

    def databases(self) -> list[str]:
        roots = (self.home, self.repo)
        return sorted(p.name for root in roots for p in root.rglob("*.db"))


@pytest.fixture
def stack(tmp_path):
    served = Stack(tmp_path / "server")
    yield served
    served.stop()


@pytest.fixture
def clients(tmp_path, stack):
    return [
        Client(tmp_path / name, stack.endpoint, stack.issue(f"token-{name}", f"user-{name}"),
               stack.certificate)
        for name in ("first", "second")
    ]


def test_first_sprint_from_two_clean_clients(stack, clients):
    first, second = clients
    for client, actor in ((first, "user-first"), (second, "user-second")):
        report = client.doctor(0)
        assert report["schema"]["authenticated_actor"] == actor
        assert report["schema"]["conditions"] == []
        assert report["backend"]["repo_id"] == REPO_ID
        assert report["backend"]["repo_source"] == "marker"

    sprint = first.json("sprint", "create", "--name", "First sprint", "--status", "active")
    sprint_id = sprint.get("id") or sprint["sprint"]["id"]
    item = first.json("item", "add", "--sprint-id", str(sprint_id), "--track", "onboarding",
                      "--title", "First item")
    item_id = item.get("id") or item["item"]["id"]

    assert [s["name"] for s in second.json("sprint", "list")] == ["First sprint"]
    seen = second.json("item", "show", "--id", str(item_id))
    assert seen["item"]["title"] == "First item"
    assert seen["resolved_context"]["backend"] == "served"

    noted = second.run("item", "note", "--id", str(item_id), "--type", "decision", "--summary", "Seen")
    assert noted.returncode == 0, noted.stderr
    [note] = [e for e in first.json("item", "show", "--id", str(item_id))["events"]
              if e["event_type"] == "decision"]
    assert note["actor"] == "user-second"
    # The store is the server's.  Neither client made a local one.
    assert first.databases() == second.databases() == []

    # Intent captured offline stays in each client's own outbox.
    queued = []
    for client in clients:
        request, binding = payload(REPO_ID)
        for name, value in (("request", request), ("binding", binding)):
            (client.home / f"{name}.json").write_text(json.dumps(value))
        kept = client.run("authority", "proposal-queue", "--request", str(client.home / "request.json"),
                          "--run-binding", str(client.home / "binding.json"))
        assert kept.returncode == 0, kept.stderr
        queued.append(json.loads(kept.stdout)["request_id"])
        assert client.databases() == ["authority-command-outbox.db"]
        [outbox] = client.repo.rglob("authority-command-outbox.db")
        with closing(sqlite3.connect(outbox)) as conn:
            rows = conn.execute("SELECT request_id FROM native_proposal_request").fetchall()
        assert rows == [(queued[-1],)]
    assert queued[0] != queued[1]
    for client, identity in zip(clients, queued):
        status = json.loads(client.run("authority", "proposal-status").stdout)
        assert status["pending_proposal_request_ids"] == [identity]


def test_a_revoked_credential_fails_promptly_and_a_replacement_restores_access(stack, clients):
    first, second = clients
    marker = first.marker.read_bytes()
    first.json("sprint", "create", "--name", "Kept", "--status", "active")
    stack.revoke("token-first")

    started = time.monotonic()
    refused = first.run("sprint", "list", "--json")
    assert time.monotonic() - started < 30
    assert refused.returncode == 1 and refused.stdout == ""
    assert "identity-revoked" in refused.stderr
    assert "identity-revoked" in first.condition(5)["message"]
    assert second.doctor(0)["status"] != "error"
    assert first.databases() == []

    first.set_token(stack.issue("token-replacement", "user-first"))
    first.doctor(0)
    assert [s["name"] for s in first.json("sprint", "list")] == ["Kept"]
    assert first.marker.read_bytes() == marker


def test_doctor_tells_the_credential_failures_apart(tmp_path, stack):
    unknown = Client(tmp_path / "unknown", stack.endpoint, "token-never-issued", stack.certificate)
    assert unknown.condition(4)["code"] == "served-not-authenticated"

    other = stack.issue("token-other", "user-other", repo_ids=("another-repository",))
    scoped = Client(tmp_path / "scoped", stack.endpoint, other, stack.certificate)
    finding = scoped.condition(6)
    assert finding["code"] == "served-repository-unauthorized"
    assert "repo-unauthorized" in finding["message"]

    missing = Client(tmp_path / "missing", stack.endpoint, "unused", stack.certificate)
    missing.credential.write_text("")
    [finding] = [f for f in missing.doctor(4)["findings"] if f["code"].startswith("served-")]
    assert finding["code"] == "served-not-authenticated"


def test_doctor_names_the_operations_a_catalog_lacks(tmp_path):
    served = Stack(tmp_path / "server", "work.reservation.reserve", "work.item.create")
    try:
        client = Client(tmp_path / "client", served.endpoint, served.issue("token", "user"),
                        served.certificate)
        finding = client.condition(7)
        assert finding["code"] == "served-catalog-incomplete"
        assert finding["message"].endswith(": work.item.create, work.reservation.reserve")
    finally:
        served.stop()


def test_doctor_is_bounded_when_nothing_or_nobody_useful_answers(tmp_path):
    key, certificate = write_certificate(tmp_path)
    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]
    client = Client(tmp_path / "refused", f"https://127.0.0.1:{port}", "token", certificate)
    assert client.condition(3)["code"] == "served-unreachable"

    # Accepts, then sends one header byte at a time and never finishes.
    stop = threading.Event()
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(certificate, key)
    listener = context.wrap_socket(socket.create_server(("127.0.0.1", 0)), server_side=True)

    def trickle() -> None:
        conn, _ = listener.accept()
        with conn:
            conn.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            while not stop.wait(0.5):
                try:
                    conn.sendall(b"x")
                except OSError:
                    return

    thread = threading.Thread(target=trickle, daemon=True)
    thread.start()
    try:
        slow = Client(tmp_path / "slow", f"https://127.0.0.1:{listener.getsockname()[1]}", "token",
                      certificate)
        started = time.monotonic()
        finding = slow.condition(3)
        assert finding["code"] == "served-unreachable"
        assert "within 20 seconds" in finding["message"]
        assert time.monotonic() - started < 60
    finally:
        stop.set()
        listener.close()
        thread.join(timeout=5)
    assert client.databases() == slow.databases() == []


def test_a_served_checkout_never_opens_postgresql(tmp_path, stack):
    """A database URL beside the served marker is refused, not used as a fallback."""
    client = Client(tmp_path / "client", stack.endpoint, stack.issue("token", "user"),
                    stack.certificate)
    stack.revoke("token")
    client.env["SPRINTCTL_URL"] = "postgresql://nobody@127.0.0.1:1/none"
    result = client.run("sprint", "list", "--json")
    assert result.returncode != 0 and result.stdout == ""
    assert "SPRINTCTL_URL" in result.stderr
    assert client.doctor(1)["status"] == "error"
    assert client.databases() == []


def test_the_stack_runs_the_pinned_releases():
    """External conformance is with released packages, not a source checkout."""
    import tomllib

    extras = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]
    for package, extra in (("vuoro-client", "served"), ("vuoro-service", "gateway-test")):
        try:
            installed = version(package)
        except PackageNotFoundError:
            pytest.fail(f"{package} is not installed as a release")
        [requirement] = [r for r in extras[extra] if r.startswith(f"{package} @")]
        assert f"/{package}-v{installed}/" in requirement
        assert "#sha256=" in requirement
