"""The authority doctor and rollover must name every condition and the way out of it.

Every outbox and served ledger here is synthetic.
"""

from __future__ import annotations

from dataclasses import asdict
import errno
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import stat
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from uuid import uuid4

import pytest

from sprintctl import (
    authority_config, authority_doctor as doctor, evidence_intake, outbox, projection_reads,
    proposal_intake, reserve_intake,
)
from sprintctl.cli import cli

from tests.test_authority_recovery import ACK, _digest, _quarantine, _rollover
from tests.test_authority_retired_records import (
    _append_historical, _append_note, _reconcile, _serve, _transition,
)
from tests.test_authority_rollover_races import _event_ids, closed  # noqa: F401 - fixture
from tests.test_served_authority_sync import (
    _configure_served_repo, _decision_result, _rollout_paths,
)

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 12), reason="served mode requires Python 3.12+"
)
GRANTS = {"work.lifecycle.arbitrate": "work:lifecycle", "work.batch.apply": "work:batch"}


def _owner(monkeypatch, records, high_water, *, authorities=("work:batch", "work:lifecycle", "work:read"),
           required=GRANTS):
    identity = {"repo_id": "repo", "actor": "owner"}
    if authorities is not None:
        identity["authorities"] = authorities if isinstance(authorities, str) else list(authorities)
    monkeypatch.setattr(doctor.served, "identity_current", lambda *a, **k: identity)
    monkeypatch.setattr(doctor.served, "required_authorities", lambda *a: dict(required))
    monkeypatch.setattr(doctor.served, "read_records", lambda *a, **k: {
        "repo_id": "repo",
        "records": [{"ingest_offset": n, "record": r if isinstance(r, dict) else asdict(r)}
                    for n, r in enumerate(records, 1)],
        "stream_high_water": high_water,
    })


# --- retired records -------------------------------------------------------

@pytest.fixture
def mixed(tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    records = [_append_note(tmp_path), _append_historical(tmp_path, "claim.renew"), _append_note(tmp_path)]
    return _rollout_paths(tmp_path), records, records[0].origin_stream_id


def test_retired_records_are_reported_and_the_stream_is_still_judged(mixed, monkeypatch):
    paths, records, stream = mixed
    _owner(monkeypatch, records, {stream: 3})
    checks = doctor.diagnose(paths, None, repo_id="repo", check_permissions=False)["checks"]
    assert checks["local_sequence"]["status"] == "pass"
    assert checks["local_sequence"]["retired_record_count"] == 1
    assert checks["local_sequence"]["retired_records"] == [
        {"origin_seq": 2, "event_id": records[1].event_id, "event_type": "claim.renew"}]
    assert checks["server_sequence"]["reason"] == "server-client-committed-prefix-aligned"
    assert checks["server_sequence"]["compared_records"] == 3
    assert checks["stream_quarantine"]["status"] == "pass"


def test_an_undelivered_retired_record_is_named_as_the_blocker(mixed, monkeypatch):
    paths, records, stream = mixed
    _owner(monkeypatch, records[:1], {stream: 1})
    check = doctor.diagnose(paths, None, repo_id="repo")["checks"]["server_sequence"]
    assert (check["status"], check["reason"]) == ("fail", "retired-record-blocks-stream")
    assert check["blocking_record"]["origin_seq"] == 2
    assert check["next_command"] == "sprintctl authority reconcile --json"
    assert any("sequence 2 (claim.renew)" in line for line in doctor.render_details(check))


def test_a_changed_retired_record_is_divergence(mixed, monkeypatch):
    paths, records, stream = mixed
    changed = [records[0], {**asdict(records[1]), "actor": "someone-else"}, records[2]]
    _owner(monkeypatch, changed, {stream: 3})
    check = doctor.diagnose(paths, None, repo_id="repo")["checks"]["server_sequence"]
    assert (check["status"], check["reason"]) == ("fail", "server-client-record-divergence")


def test_a_gap_beside_retired_records_still_fails(mixed):
    paths, _, _ = mixed
    with sqlite3.connect(paths.outbox_path) as conn:
        conn.execute("UPDATE outbox_stream SET next_origin_seq=9")
    assert doctor.local_snapshot(paths.outbox_path)["reason"] == "local-sequence-gap-or-mismatch"


def test_a_type_that_was_never_valid_stays_unknown(tmp_path, monkeypatch):
    _configure_served_repo(tmp_path, monkeypatch)
    _append_historical(tmp_path, "never.valid")
    assert doctor.local_snapshot(_rollout_paths(tmp_path).outbox_path)["status"] == "unknown"


# --- authorization of the command operations ---------------------------------

@pytest.mark.parametrize("authorities, required, status, reason", [
    (("work:read", "work:lifecycle", "work:batch"), GRANTS, "pass", "owner-reported-authorities-cover-commands"),
    (("work:read", "work:batch"), GRANTS, "fail", "command-authority-missing"),
    ((), GRANTS, "fail", "command-authority-missing"),
    (None, GRANTS, "unknown", "owner-does-not-report-authorities"),
    ("work:lifecycle work:batch", GRANTS, "unknown", "owner-does-not-report-authorities"),
    ((1, "work:batch"), GRANTS, "unknown", "owner-does-not-report-authorities"),
    (("work:batch",), {"work.batch.apply": "work:batch"}, "fail", "command-operation-not-served"),
    (("work:batch",), {**GRANTS, "work.lifecycle.arbitrate": None}, "unknown", "required-authority-not-published"),
])
def test_command_authorization_needs_the_owner_to_report_the_grant(
    mixed, monkeypatch, authorities, required, status, reason
):
    paths, records, stream = mixed
    _owner(monkeypatch, records, {stream: 3}, authorities=authorities, required=required)
    report = doctor.diagnose(paths, None, repo_id="repo")
    check = report["checks"]["command_authorization"]
    assert (check["status"], check["reason"]) == (status, reason)
    if status != "pass":
        assert report["status"] != "pass"
    if reason == "command-authority-missing":
        assert "work.lifecycle.arbitrate needs work:lifecycle" in doctor.render_details(check)


def test_unreadable_catalog_leaves_authorization_unknown(mixed, monkeypatch):
    paths, records, stream = mixed
    _owner(monkeypatch, records, {stream: 3})

    def unavailable(*args):
        raise TimeoutError("private detail")

    monkeypatch.setattr(doctor.served, "required_authorities", unavailable)
    report = doctor.diagnose(paths, None, repo_id="repo")
    assert report["checks"]["command_authorization"]["status"] == "unknown"
    assert "private detail" not in json.dumps(report)


@pytest.mark.parametrize("identity, expected", [
    (SimpleNamespace(actor="a", authorities=frozenset({"work:read", "work:batch"})), ["work:batch", "work:read"]),
    (SimpleNamespace(actor="a", authorities=frozenset()), []),
    (SimpleNamespace(actor="a"), None),
    (SimpleNamespace(actor="a", authorities=frozenset({"work:read"}), delegation=object()), None),
])
def test_the_owner_reports_its_callers_authorities_or_nothing(conn, identity, expected):
    import jsonschema
    from sprintctl import db
    from sprintctl.vuoro_adapter import WORK_OPERATION_CONTRACTS
    from tests.test_work_application import _application

    app = _application(store=conn, backend=db)
    result = app._identity_current({}, SimpleNamespace(identity=identity))
    assert result.get("authorities") == expected
    [contract] = [c for c in WORK_OPERATION_CONTRACTS if c.name == "work.identity.current"]
    jsonschema.validate(result, contract.result_schema)


# --- local and served damage ---------------------------------------------------

@pytest.mark.parametrize("target, mode, wanted", [("file", 0o644, "600"), ("directory", 0o755, "700")])
@pytest.mark.parametrize("command", [
    ["authority", "reconcile"], ["authority", "status"], ["authority", "sync"],
    ["authority", "rollover", "--reason", "test"],
    ["item", "status", "--id", "42", "--status", "active"],
])
def test_a_loose_receipt_is_a_stated_condition(
    runner, tmp_path, monkeypatch, command, target, mode, wanted
):
    _configure_served_repo(tmp_path, monkeypatch)
    record = _transition(tmp_path, 42)
    paths = _rollout_paths(tmp_path)
    authority_config.mark_terminal_authority_decision(paths, event_id=record.event_id, outcome="accepted")
    path = paths.terminal_dir if target == "directory" else paths.terminal_dir / f"{record.event_id}.json"
    path.chmod(mode)
    result = runner.invoke(cli, command)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "unsafe permissions" in result.output
    assert f"chmod {wanted} {path}" in result.output
    assert stat.S_IMODE(path.stat().st_mode) == mode


@pytest.mark.parametrize("side, reason", [
    ("served", "served-record-invalid"), ("local", "local-record-invalid"),
])
def test_a_payload_that_does_not_match_its_digest_is_a_named_conflict(
    runner, tmp_path, monkeypatch, side, reason
):
    _configure_served_repo(tmp_path, monkeypatch)
    record = _transition(tmp_path, 42)
    remote = asdict(record)
    if side == "served":
        remote["payload_sha256"] = "0" * 64
    else:
        with sqlite3.connect(_rollout_paths(tmp_path).outbox_path) as conn:
            conn.execute("DROP TRIGGER outbox_record_is_immutable_update")
            conn.execute("UPDATE outbox_record SET payload_sha256=?", ("0" * 64,))
    _serve(monkeypatch, records=[remote], decisions=[_decision_result(record)],
           high_water={record.origin_stream_id: 1})
    result = runner.invoke(cli, ["authority", "reconcile", "--json"])
    assert result.exit_code == 0, result.output
    [conflict] = json.loads(result.output)["conflicts"]
    assert conflict["reason"] == reason
    assert "payload_sha256" in conflict["detail"]
    assert conflict["next_command"].startswith("sprintctl authority ")
    text = runner.invoke(cli, ["authority", "reconcile"])
    assert conflict["next_command"] in text.output
    refused = runner.invoke(cli, ["authority", "reconcile", "--apply"])
    assert refused.exit_code == 1 and "no local receipts were written" in refused.output


def test_the_doctor_names_a_served_record_that_fails_its_digest(mixed, monkeypatch):
    paths, records, stream = mixed
    _owner(monkeypatch, [{**asdict(records[0]), "payload_sha256": "0" * 64}, *records[1:]], {stream: 3})
    check = doctor.diagnose(paths, None, repo_id="repo")["checks"]["server_sequence"]
    assert (check["status"], check["reason"]) == ("fail", "server-record-integrity-invalid")


# --- rollover --------------------------------------------------------------------

@pytest.mark.parametrize("code", [errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS])
def test_rollover_works_without_hard_links(runner, monkeypatch, closed, code):  # noqa: F811
    apply = closed["apply"]

    def no_links(*args, **kwargs):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "link", no_links)
    result = apply()
    assert result.exit_code == 0, result.output
    assert _event_ids(closed["archive"]) == closed["ids"]
    assert _event_ids(closed["paths"].outbox_path) == []
    assert stat.S_IMODE(closed["archive"].stat().st_mode) == 0o600
    assert authority_config.interrupted_rollover_copies(closed["paths"]) == []


def test_an_interrupted_archive_without_hard_links_has_a_way_out(runner, monkeypatch, closed):  # noqa: F811
    apply = closed["apply"]
    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EPERM, "no")))
    with monkeypatch.context() as patch:
        def full(source, target):
            target.write(source.read(100))
            raise OSError(errno.ENOSPC, "No space left on device")
        patch.setattr(authority_config.shutil, "copyfileobj", full)
        assert "The live outbox was not changed" in apply().output
    assert _event_ids(closed["paths"].outbox_path) == closed["ids"]
    stopped = apply()
    assert stopped.exit_code == 1 and "differs from the live outbox" in stopped.output
    [command] = [line for line in stopped.output.splitlines() if line.strip().startswith("mv ")]
    subprocess.run(shlex.split(command), check=True)
    assert apply().exit_code == 0
    assert _event_ids(closed["archive"]) == closed["ids"]


KILLED_ROLLOVER = textwrap.dedent("""
    import os, signal, sys
    from pathlib import Path
    from sprintctl import authority_config as config, outbox
    root, stream, target = sys.argv[1:]
    def die(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGKILL)
    if target == "partial":
        def partial(source, destination):
            destination.write_bytes(source.read_bytes()[:100]); die()
        config._copy_database = partial
    elif target == "committed":
        original = config._is_interrupted_archive
        def after_commit(archive, other):
            return die() if isinstance(other, Path) else original(archive, other)
        config._is_interrupted_archive = after_commit
    else:
        config._publish_archive = die
    config.archive_terminal_authority_outbox(
        config.authority_command_paths(repo_root=Path(root)), origin_stream_id=stream, reason="test")
""")


@pytest.mark.parametrize("target", ["partial", "complete", "committed"])
def test_a_killed_rollover_copy_is_named_and_cleared(runner, tmp_path, monkeypatch, closed, target):  # noqa: F811
    paths, stream = closed["paths"], closed["archive"].name.split(".")[1]
    apply_flags = ["--apply", ACK, _digest(_rollover(runner))]
    killed = subprocess.run([sys.executable, "-c", KILLED_ROLLOVER, str(tmp_path), stream, target], cwd=ROOT)
    assert killed.returncode == -signal.SIGKILL
    [copy] = authority_config.interrupted_rollover_copies(paths)
    assert copy.redundant and copy.stream_id == stream
    assert stat.S_IMODE(copy.path.stat().st_mode) == 0o600
    check = doctor.rollover_leftovers(paths)
    assert (check["status"], check["reason"]) == ("fail", "interrupted-rollover-copy")
    assert check["copies"][0]["next_command"] == f"rm -- {copy.path}"
    result = _rollover(runner, *apply_flags)
    if target == "committed":
        # Nothing is left to roll over, so the message carries the way out.
        assert result.exit_code == 1
        assert f"rm -- {copy.path}" in result.output
        subprocess.run(shlex.split(check["copies"][0]["next_command"]), check=True)
    else:
        assert result.exit_code == 0, result.output
    assert doctor.rollover_leftovers(paths)["status"] == "pass"
    assert _event_ids(closed["archive"]) == closed["ids"]
    assert _event_ids(paths.outbox_path) == []


@pytest.mark.parametrize("own_stream", [True, False])
def test_a_copy_that_may_be_the_only_one_is_kept(runner, closed, own_stream):  # noqa: F811
    paths = closed["paths"]
    stream = closed["archive"].name.split(".")[1] if own_stream else str(uuid4())
    only = paths.state_dir / f".authority-command-outbox.{stream}.quarantined.db.abcd1234"
    lost = paths.state_dir / "lost.db"
    conn = outbox.open_outbox(lost)
    record = outbox.append_observation(conn, event_type="work.completed", actor="a", payload={})
    conn.close()
    authority_config._copy_database(lost, only)
    lost.unlink()
    [copy] = authority_config.interrupted_rollover_copies(paths)
    assert not copy.redundant
    assert closed["apply"]().exit_code == 0
    assert only.exists()
    [copy] = authority_config.interrupted_rollover_copies(paths)
    subprocess.run(shlex.split(copy.next_command), check=True)
    assert not only.exists()
    [kept] = paths.state_dir.glob("*.kept.db")
    assert _event_ids(kept) == [record.event_id]
    assert authority_config.interrupted_rollover_copies(paths) == []


# --- directories -------------------------------------------------------------------

def _native(module):
    def create(repo):
        with module._producer(authority_config.authority_command_paths(repo_root=repo).outbox_path):
            pass
    return create


@pytest.mark.parametrize("umask", [0o002, 0o022])
@pytest.mark.parametrize("create", [
    lambda repo: authority_config.set_authority_command_mode("shadow", repo_root=repo),
    lambda repo: authority_config.mark_terminal_authority_decision(
        authority_config.authority_command_paths(repo_root=repo), event_id=str(uuid4()), outcome="accepted"),
    lambda repo: outbox.open_outbox(
        authority_config.authority_command_paths(repo_root=repo).outbox_path).close(),
    lambda repo: projection_reads.set_projection_reads_enabled(True, repo_root=repo),
    _native(evidence_intake), _native(proposal_intake), _native(reserve_intake),
], ids=["mode", "receipt", "outbox", "projection-reads", "evidence", "proposal", "reserve"])
def test_every_authority_directory_is_exactly_0700_under_a_setgid_parent(tmp_path, create, umask):
    repo = tmp_path / "repo"
    repo.mkdir()
    repo.chmod(0o2770)
    if not repo.stat().st_mode & stat.S_ISGID:
        pytest.skip("filesystem does not keep the setgid bit on directories")
    previous = os.umask(umask)
    try:
        create(repo)
    finally:
        os.umask(previous)
    made = [path for path in repo.rglob("*") if path.is_dir()]
    assert made and all(stat.S_IMODE(path.stat().st_mode) == 0o700 for path in made), [
        (str(path), oct(path.stat().st_mode)) for path in made]


# --- sequence allocation and enqueue ---------------------------------------------------

PRODUCER = textwrap.dedent("""
    import os, signal, sqlite3, sys, time
    from pathlib import Path
    from sprintctl import outbox
    path, name, count, die = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4] == "die"
    conn = outbox.open_outbox(Path(path))
    if die:
        # Runs inside the append transaction: the record holds its sequence, the
        # stream row has not been advanced, and nothing is committed.
        def stop():
            print("allocated", flush=True)
            time.sleep(60)
        conn.create_function("stop_here", 0, stop)
        conn.execute("CREATE TEMP TRIGGER t AFTER INSERT ON main.outbox_record BEGIN SELECT stop_here(); END")
    print("ready", flush=True)
    for index in range(count):
        outbox.append_observation(conn, event_type="work.completed", actor=name, payload={"n": index})
""")


def test_a_producer_killed_between_allocation_and_commit_leaves_no_gap(tmp_path):
    path = tmp_path / "outbox.db"
    with outbox.open_outbox(path) as seed:
        outbox.append_observation(seed, event_type="work.completed", actor="seed", payload={})
    seed.close()

    def start(name, count, mode):
        return subprocess.Popen([sys.executable, "-c", PRODUCER, str(path), name, str(count), mode],
                                cwd=ROOT, stdout=subprocess.PIPE, text=True)

    victim = start("victim", 1, "die")
    others = []
    try:
        assert victim.stdout.readline() == "ready\n"
        assert victim.stdout.readline() == "allocated\n"
        others = [start(name, 15, "live") for name in ("a", "b")]
        probe = sqlite3.connect(path, timeout=0)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            probe.execute("BEGIN IMMEDIATE")
        probe.close()
        victim.kill()
        assert victim.wait(timeout=30) == -signal.SIGKILL
        assert [other.wait(timeout=60) for other in others] == [0, 0]
    finally:
        for process in (victim, *others):
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
    snapshot = doctor.local_snapshot(path)
    assert (snapshot["status"], snapshot["record_count"], snapshot["next_origin_seq"]) == ("pass", 31, 32)
    conn = outbox.open_outbox(path)
    records = outbox.list_records(conn)
    conn.close()
    assert [r.origin_seq for r in records] == list(range(1, 32))
    assert {r.actor for r in records} == {"seed", "a", "b"}
