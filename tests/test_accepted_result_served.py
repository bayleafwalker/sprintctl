"""``result packet export`` in served mode, through the real facade and application.

``tests/pg/test_accepted_result.py`` runs the same contract on PostgreSQL.
"""
from __future__ import annotations

import json

import pytest

import sprintctl.cli as cli_module
from sprintctl import accepted_result, backend, db, served
from sprintctl.application import ApplicationRejection
from sprintctl.cli import cli
from tests.test_served_decisions import Env, _application, _context
from tests.test_served_routes import _configure_served_repo

EVIDENCE = "ab" * 32


class NotFound(Exception):
    code = "release-not-found"


class Denied(Exception):
    code = "access-denied"


class ServedExportContract:
    @pytest.fixture
    def export(self, env, runner, tmp_path, monkeypatch):
        """Export one item, answering each served call from ``env``; ``fail`` maps an operation to an error."""
        # No client runs here, so its minimum Python does not apply (the PostgreSQL job uses 3.11).
        monkeypatch.setattr(backend, "SERVED_MIN_PYTHON", (3, 11))
        _configure_served_repo(tmp_path, monkeypatch)
        monkeypatch.setattr(cli_module, "_get_store", lambda _obj: pytest.fail("a served export opened a store"))
        output = tmp_path / "packet.json"

        def go(item, *, fail=None):
            calls = []

            async def invoke(_profile, operation, arguments, *, repo_id, **_kwargs):
                calls.append((operation, arguments))
                assert repo_id == "served-guard-test"
                if operation in (fail or {}):
                    raise fail[operation]
                return json.loads(json.dumps(env.app.invoke(operation, arguments, _context("alice")), default=str))

            monkeypatch.setattr(served, "_invoke_operation", invoke)
            result = runner.invoke(cli, ["result", "packet", "export", "--item-id", str(item), "--output", str(output)])
            packet = json.loads(output.read_text()) if output.exists() else None
            return result, packet, calls

        return go

    @pytest.fixture
    def accepted(self, env):
        item, blocker = env.new_item(), env.new_item()
        first = env.backend.reserve(env.store, item, session_id="0199aaaa-session-first", actor="a", role="execution")
        env.backend.release_reservation(env.store, first["id"], actor="a")
        env.backend.reserve(env.store, item, session_id="0199bbbb-session-second", actor="b", role="execution")
        env.backend.add_dep(env.store, blocker, item)
        env.backend.add_ref(env.store, item, "pr", "https://example.invalid/1", "")
        env.decide(blocker)
        env.decide(item)
        return item, blocker

    def test_it_holds_the_same_records_and_joins_as_the_store(self, env, export, accepted):
        item, blocker = accepted
        result, packet, calls = export(item)
        assert result.exit_code == 0, result.output
        rows, carried, source = accepted_result.read_store(env.backend, env.store, item)
        direct = accepted_result.create("served-guard-test", rows, carried, source)
        for part in ("subject", "records", "links"):
            assert packet[part] == direct[part], part
        assert packet["source"]["kind"] == "served-reads"
        assert packet["source"]["reads"] == "separate-calls"
        assert packet["source"]["status_revision"] == source["status_revision"]
        assert packet["source"]["item_revision"] == source["item_revision"]
        kinds = [row["type"] for row in packet["records"]]
        assert kinds.count("reservation") == 2  # the released one too
        assert {"decision", "dependency", "event", "item", "reference", "release"} <= set(kinds)
        (dependency,) = [row["content"] for row in packet["records"] if row["type"] == "dependency"]
        assert (dependency["item_id"], dependency["blocker_status"], dependency["blocker_resolution"]) == (
            blocker, "done", "accepted")
        assert "session-first" not in json.dumps(packet) and packet["closure"]["missing"] == 0
        digests = {row["content"]["release_digest"] for row in packet["records"] if row["type"] == "release"}
        assert calls == [
            ("work.read.item", {"item_id": item}), ("work.read.item-decisions", {"item_id": item}),
            ("work.read.reservations", {"item_id": item, "active_only": False}),
            *[("work.read.release", {"release_digest": digest}) for digest in sorted(digests)],
        ]
        assert accepted_result.inspect(packet)["integrity"]["problems"] == []

    def test_a_release_the_owner_does_not_have_is_missing(self, export, accepted):
        result, packet, _ = export(accepted[0], fail={"work.read.release": NotFound()})
        assert result.exit_code == 0, result.output
        missing = {row["type"]: row["reason"] for row in packet["links"] if row["state"] == "missing"}
        assert missing == {"decision-release": "named-record-absent", "attempt-release": "named-record-absent"}

    @pytest.mark.parametrize("operation", [
        "work.read.item", "work.read.item-decisions", "work.read.reservations", "work.read.release"])
    @pytest.mark.parametrize("error,shown", [
        (RuntimeError("connection to https://user:hunter2@host failed"), "(RuntimeError)"),
        (RuntimeError("hunter2: connection refused"), "connection refused; check that the server runs (RuntimeError)"),
        (Denied("hunter2"), "(Denied)"),
        (ApplicationRejection("access-denied", "not allowed here"), "not allowed here")])
    def test_any_other_failure_writes_no_packet_and_repeats_no_text(self, export, accepted, operation, error, shown):
        result, packet, _ = export(accepted[0], fail={operation: error})
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit) and packet is None
        assert shown in result.output and "hunter2" not in result.output

    def test_only_a_release_may_be_absent(self, export, accepted):
        result, packet, _ = export(accepted[0], fail={"work.read.item": NotFound()})
        assert result.exit_code == 1 and packet is None

    def test_an_older_server_does_not_say_what_blocks_from_other_repositories(self, env):
        item = {"item": {"id": 1}, "events": [], "refs": [], "deps": {"blocked_by": []}}
        read = lambda **deps: accepted_result.read_served(  # noqa: E731
            lambda: {**item, "deps": {**item["deps"], **deps}}, lambda: {"decisions": []}, lambda: {"reservations": []}, None)
        assert read()[2]["blockers_elsewhere"] is None
        release = {"release": {"release_digest": "a" * 64}, "commits": [{"id": 1}]}
        rows, *_ = accepted_result.read_served(
            lambda: item, lambda: {"decisions": [{"release_digest": "a" * 64}]}, lambda: {"reservations": []}, lambda _: release)
        assert [kind for kind, _ in rows] == ["item", "release", "release_commit", "decision"]
        assert read(remote_blocked_by=[{}, {}])[2]["blockers_elsewhere"] == 2


class TestSqlite(ServedExportContract):
    @pytest.fixture
    def env(self, conn):
        def new_item(status="active"):
            sprint = db.create_sprint(conn, "S", status="active")
            item = db.create_work_item(conn, sprint, db.get_or_create_track(conn, sprint, "main"), "Ship")
            db.set_work_item_status(conn, item, status)
            return item
        return Env(app=_application(store=conn, backend=db), backend=db, store=conn, new_item=new_item, legacy_item=None)
