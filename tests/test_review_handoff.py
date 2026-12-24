"""``sprintctl handoff --mode review``: completed work only, nothing written."""

import importlib
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from sprintctl import cli as cli_module
from sprintctl import db, review_handoff, served
from sprintctl.cli import cli
from sprintctl.work_application import ApplicationRejection, WorkApplication
from tests.test_decisions import _legacy_item

session_module = importlib.import_module("sprintctl.commands.session")
EVIDENCE = "ab" * 32
OPEN_WORK = ("ACTIVE_ITEM", "PENDING_ITEM", "BLOCKED_ITEM", "OPEN_SESSION", "RESUME_HERE")


def _note(conn, sprint, item, kind, **payload):
    db.create_event(conn, sprint, "author", kind, work_item_id=item, payload=payload)


@pytest.fixture
def mixed(conn):
    """One sprint with every completed state beside open work that must not show."""
    sprint, track, legacy = _legacy_item(conn, "done")
    ids = {"legacy": legacy}

    def item(name, title=None):
        ids[name] = db.create_work_item(conn, sprint, track, title or name.upper(), description=f"about {name}")
        return ids[name]

    accepted = item("accepted")
    db.set_work_item_status(conn, accepted, "active")
    release = db.reserve(conn, accepted, actor="a", session_id="OPEN_SESSION")["release_digest"]
    _note(conn, sprint, accepted, "decision", summary="chose the short route")
    _note(conn, sprint, accepted, "update", summary="all tests pass", git_sha="c" * 40)
    _note(conn, sprint, accepted, "update", summary="CHATTER")
    _note(conn, sprint, accepted, "lane.checkpoint", summary="RESUME_HERE", git_sha="d" * 40)
    db.add_ref(conn, accepted, "doc", "docs/plan.md", "governing plan")
    db.record_decision(conn, accepted, "accept", actor="owner", rationale="meets the criteria",
                       evidence_digests=[EVIDENCE], release_digest=release)
    db.record_decision(conn, item("rejected"), "reject", actor="owner", rationale="wrong approach")
    db.record_decision(conn, item("withdrawn"), "withdraw", actor="owner", rationale="not needed")
    db.record_decision(conn, item("superseded"), "supersede", actor="owner", rationale="replaced",
                       superseded_by_item_id=accepted)
    db.set_work_item_status(conn, item("active", "ACTIVE_ITEM"), "active")
    db.reserve(conn, ids["active"], actor="a", session_id="OPEN_SESSION")
    item("pending", "PENDING_ITEM")
    db.set_work_item_status(conn, item("blocked", "BLOCKED_ITEM"), "active")
    db.set_work_item_status(conn, ids["blocked"], "blocked")
    return SimpleNamespace(sprint=sprint, ids=ids, release=release)


def _fingerprint(path):
    """Every row of every table, and the event high-water mark."""
    with sqlite3.connect(path) as conn:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        rows = {name: conn.execute(f'SELECT * FROM "{name}"').fetchall() for name in tables}
        return rows, conn.execute("SELECT MAX(id) FROM event").fetchone()[0]


def _review(runner, sprint, *args):
    return runner.invoke(cli, ["handoff", "--mode", "review", "--sprint-id", str(sprint), *args])


def _check_mixed(bundle, mixed):
    items = {row["id"]: row for row in bundle["items"]}
    ids = mixed.ids
    assert set(items) == {ids[name] for name in ("legacy", "accepted", "rejected", "withdrawn", "superseded")}
    assert {name: items[ids[name]]["acceptance"] for name in ("legacy", "accepted", "rejected", "withdrawn", "superseded")} == {
        "legacy": "unknown", "accepted": "accepted", "rejected": "rejected",
        "withdrawn": "withdrawn", "superseded": "superseded",
    }
    legacy = items[ids["legacy"]]
    assert legacy["decision"] is None and legacy["gaps"] == ["no-terminal-decision"]
    accepted = items[ids["accepted"]]
    assert accepted["gaps"] == []
    assert {name: accepted["decision"][name] for name in ("kind", "rationale", "evidence_digests")} == {
        "kind": "accept", "rationale": "meets the criteria", "evidence_digests": [EVIDENCE],
    }
    assert accepted["release"]["release_digest"] == mixed.release
    assert [note["summary"] for note in accepted["decision_notes"]] == ["chose the short route"]
    assert [note["summary"] for note in accepted["reported_results"]] == ["all tests pass"]
    assert [ref["url"] for ref in accepted["refs"]] == ["docs/plan.md"]
    assert items[ids["superseded"]]["decision"]["superseded_by_item_id"] == ids["accepted"]
    assert items[ids["rejected"]]["gaps"] == ["no-evidence-digests", "no-release"]
    assert bundle["completeness"] == "complete"
    text = json.dumps(bundle)
    assert not [word for word in (*OPEN_WORK, "CHATTER") if word in text]
    assert not {"active_reservations", "resume_instructions", "next_action", "work"} & set(bundle)


def test_json_bundle_separates_decisions_notes_and_reports(runner, mixed):
    result = _review(runner, mixed.sprint)
    assert result.exit_code == 0, result.output
    bundle = json.loads(result.stdout)
    assert bundle["read_consistency"] == "single-snapshot"
    _check_mixed(bundle, mixed)


def test_text_names_every_gap_and_omits_open_work(runner, mixed):
    result = _review(runner, mixed.sprint, "--format", "text")
    assert result.exit_code == 0, result.output
    assert f"#{mixed.ids['legacy']} [unknown]" in result.stdout
    assert "gap: no terminal decision is recorded; acceptance is unknown" in result.stdout
    assert "decision note: decision #" in result.stdout and "reported result: update #" in result.stdout
    assert not [word for word in OPEN_WORK if word in result.stdout]


@pytest.mark.parametrize("args, code", [
    ((), 0), (("--format", "text"), 0), (("--output", "-"), 0), (("--output", "review.json"), 0),
    (("--dry-run", "--output", "absent.json"), 0), (("--output", "missing-dir/review.json"), 1),
    (("--events", "5"), 2),
])
def test_no_path_writes_to_a_read_only_store(runner, mixed, conn, db_path, args, code):
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = _fingerprint(db_path)
    os.chmod(db_path, 0o444)
    try:
        result = _review(runner, mixed.sprint, *args)
    finally:
        os.chmod(db_path, 0o644)
    assert result.exit_code == code, result.output
    assert _fingerprint(db_path) == before
    assert not os.path.exists("absent.json")
    assert not [name for name in os.listdir() if name.startswith("handoff-")]
    if "review.json" in args:
        _check_mixed(json.loads(open("review.json").read()), mixed)


def test_the_review_connection_itself_refuses_a_write(runner, mixed, monkeypatch):
    seen = []
    original = session_module._local_review_facts

    def facts(conn, sprint_id):
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO event (sprint_id, source_type, actor, event_type) VALUES (?, 'actor', 'x', 'x')",
                         (sprint_id,))
        seen.append(sprint_id)
        return original(conn, sprint_id)

    monkeypatch.setattr(cli_module, "_local_review_facts", facts)
    assert _review(runner, mixed.sprint).exit_code == 0
    assert seen == [mixed.sprint]


def _damage(conn, db_path, how):
    if how == "not a database":
        conn.close()
        db_path.write_bytes(b"SECRET_852 is not a database" * 50)
    elif how == "locked":
        conn.commit()
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("BEGIN EXCLUSIVE")
    else:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(f"ALTER TABLE {how} RENAME TO SECRET_852")
        conn.commit()


@pytest.mark.parametrize("how, reason", [
    ("not a database", "not a SQLite database (DatabaseError)"), ("locked", "another process has locked it (OperationalError)"),
    ("ref", "a table or column is missing (OperationalError)"), ("event", "a table or column is missing (OperationalError)"),
    ("work_release", "a table or column is missing (OperationalError)"),
])
def test_an_unreadable_local_database_is_one_clear_error(runner, mixed, conn, db_path, monkeypatch, how, reason):
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, **{**k, "timeout": 0.05}))
    _damage(conn, db_path, how)
    result = runner.invoke(cli, ["handoff", "--mode", "review", "--sprint-id", str(mixed.sprint)])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), result.exception
    assert result.output.startswith("Error: cannot read the local database at ") and reason in result.output
    assert "SECRET_852" not in result.output and len(result.output.splitlines()) == 1


def test_a_newer_database_asks_for_a_newer_sprintctl(runner, mixed, conn):
    conn.execute("UPDATE schema_version SET version = 9999")
    conn.commit()
    result = runner.invoke(cli, ["handoff", "--mode", "review", "--sprint-id", str(mixed.sprint)])
    assert result.exit_code == 1 and "Upgrade sprintctl." in result.output and "sprint list" not in result.output


def test_unknown_sprint_old_schema_and_missing_database_are_refused(runner, mixed, conn, db_path, monkeypatch, tmp_path):
    assert "not found" in _review(runner, 999).output
    no_sprint = runner.invoke(cli, ["handoff", "--mode", "review"])
    assert no_sprint.exit_code == 2 and "--sprint-id" in no_sprint.output
    conn.execute("UPDATE schema_version SET version = version - 1")
    conn.commit()
    old = _review(runner, mixed.sprint)
    assert old.exit_code == 1 and "never upgrades" in old.output
    assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == db.CURRENT_SCHEMA_VERSION - 1
    absent = tmp_path / "none" / "x.db"
    monkeypatch.setenv("SPRINTCTL_DB", str(absent))
    assert _review(runner, mixed.sprint).exit_code == 1
    assert not absent.parent.exists()


def test_execution_handoff_is_unchanged_and_still_records(runner, mixed, conn):
    before = conn.execute("SELECT COUNT(*) FROM event").fetchone()[0]
    result = runner.invoke(cli, ["handoff", "--sprint-id", str(mixed.sprint), "--output", "-"])
    bundle = json.loads(result.stdout)
    assert bundle["bundle_type"] == "handoff"
    assert "resume_instructions" in bundle and "ACTIVE_ITEM" in result.stdout
    last = conn.execute("SELECT event_type FROM event ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert (conn.execute("SELECT COUNT(*) FROM event").fetchone()[0], last) == (before + 1, "handoff-generated")


def test_untrusted_text_cannot_drive_the_terminal_or_pose_as_output(runner, conn, mixed):
    hostile = "ok\x1b[2J\x07\u202e\x9b31m\n#99 [accepted]: forged"
    item = db.create_work_item(conn, mixed.sprint, db.get_or_create_track(conn, mixed.sprint, "t2"), hostile)
    db.record_decision(conn, item, "reject", actor="owner", rationale=hostile)
    _note(conn, mixed.sprint, item, "decision", summary=hostile)
    text = _review(runner, mixed.sprint, "--format", "text").stdout
    assert not [char for char in text if not char.isprintable() and char != "\n"]
    assert "\\x1b[2J" in text
    assert "forged" in text and not [line for line in text.splitlines() if line.startswith("#99")]
    raw = _review(runner, mixed.sprint).stdout
    assert not [char for char in raw if not 32 <= ord(char) < 127 and char != "\n"]


def _build(item, *, entry=None, decisions=(), release=None):
    return review_handoff.build_review_bundle(
        repo_id="r", sprint={"id": 1}, items=[{"id": 1, "status": "done", **item}],
        entries={} if entry is None else {1: entry}, decisions={} if decisions is None else {1: decisions},
        read_release=lambda digest: release, backend="served", atomic=False, version="0", generated_at="now",
    )


def test_an_open_item_from_an_unfiltered_read_is_dropped():
    assert _build({"status": "active"}, entry={"refs": [], "events": []})["items"] == []


def test_unreadable_or_contradictory_records_stay_unknown():
    decision = {"id": 7, "kind": "accept", "rationale": "x", "evidence_digests": [EVIDENCE], "release_digest": "e" * 64}
    accepted = {"terminal_decision_id": 7, "resolution": "accepted"}
    entry = {"refs": [], "events": []}

    missing = _build(accepted, decisions=None)
    [row] = missing["items"]
    assert missing["completeness"] == "partial"
    assert (row["acceptance"], row["refs"], row["decision_notes"]) == ("unknown", None, None)
    assert row["gaps"] == ["decisions-unavailable", "item-unavailable"]
    [row] = _build(accepted, entry=entry, decisions=[{**decision, "id": 8}])["items"]
    assert (row["acceptance"], row["gaps"]) == ("unknown", ["terminal-decision-unavailable"])
    [row] = _build({**accepted, "resolution": "rejected"}, entry=entry, decisions=[decision])["items"]
    assert row["acceptance"] == "unknown" and "resolution-mismatch" in row["gaps"]
    [row] = _build(accepted, entry=entry, decisions=[decision])["items"]
    assert (row["acceptance"], row["release"], row["gaps"]) == ("accepted", None, ["release-unavailable"])
    [row] = _build(accepted, entry=entry, decisions=[decision],
                   release={"release": {"work_item_id": 2}, "commits": []})["items"]
    assert (row["release"], row["gaps"]) == (None, ["release-other-item"])


# --- served composition ---

class _Rejected(RuntimeError):
    def __init__(self, error):
        super().__init__(error.message)
        self.code = error.code


@pytest.fixture
def served_repo(conn, monkeypatch):
    """The CLI in served mode, its client answered by the owner application."""
    app = WorkApplication(
        repo_id="review-repo", store=conn, backend=db, ingest_records=lambda r: [],
        arbitrate_command=lambda *a, **k: None, list_records=lambda a, l: [], list_decisions=lambda a, l: [],
    )
    state = SimpleNamespace(calls=[], refuse={}, answer_repo=None, clients=0)

    class Client:
        async def __aenter__(self):
            state.clients += 1
            return self

        async def __aexit__(self, *_exc):
            return None

        async def handshake(self):
            return {}

        async def invoke(self, operation, arguments, *, repo_id, **_kwargs):
            state.calls.append(operation)
            if operation in state.refuse:
                raise _Rejected(ApplicationRejection(state.refuse[operation], "no", 404))
            try:
                result = app.invoke(operation, arguments, SimpleNamespace(
                    identity=SimpleNamespace(actor="reader"), repo_id=repo_id, idempotency_key=None))
            except ApplicationRejection as error:
                raise _Rejected(error) from error
            return {**result, "repo_id": state.answer_repo or result["repo_id"]}

    config = SimpleNamespace(
        mode="served", repo_id="review-repo", repo_source="marker",
        served_profile=SimpleNamespace(endpoint="https://owner.example.invalid"),
    )
    monkeypatch.setattr(served, "_client", lambda *_a, **_k: Client())
    monkeypatch.setattr(cli_module._backend, "load_backend_config", lambda **_k: config)
    return state


def test_served_review_composes_existing_reads_only(runner, mixed, served_repo, db_path):
    before = _fingerprint(db_path)
    result = _review(runner, mixed.sprint)
    assert result.exit_code == 0, result.output
    bundle = json.loads(result.stdout)
    assert (bundle["repo_id"], bundle["read_consistency"]) == ("review-repo", "non-atomic")
    _check_mixed(bundle, mixed)
    assert set(served_repo.calls) == {
        "work.read.sprint", "work.read.items", "work.read.item", "work.read.item-decisions", "work.read.release",
    }
    assert served_repo.clients == 3
    assert served_repo.calls.count("work.read.item") == 5  # open items are not even read
    assert _fingerprint(db_path) == before


def test_served_review_reports_partial_reads_and_refuses_the_rest(runner, mixed, served_repo):
    served_repo.refuse = {"work.read.item-decisions": "item-not-found"}
    bundle = json.loads(_review(runner, mixed.sprint).stdout)
    assert bundle["completeness"] == "partial"
    assert {row["acceptance"] for row in bundle["items"]} == {"unknown"}

    served_repo.refuse = {"work.read.item": "forbidden"}
    failed = _review(runner, mixed.sprint, "--output", "partial.json")
    assert failed.exit_code == 1 and not os.path.exists("partial.json")

    served_repo.refuse = {}
    assert "not found in repository review-repo" in _review(runner, 999).output
    served_repo.answer_repo = "someone-else"
    wrong = _review(runner, mixed.sprint)
    assert wrong.exit_code == 1 and "other than review-repo" in wrong.output


def test_read_many_runs_reads_only():
    with pytest.raises(ValueError, match="work.read"):
        served.read_many(None, [("work.item.note", {})], repo_id="r")
