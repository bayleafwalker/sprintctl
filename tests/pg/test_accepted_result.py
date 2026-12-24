"""Result packets across stores: SQLite to PostgreSQL, and real protected effect records."""
from __future__ import annotations

import io
import json
import uuid

import pytest

from sprintctl import accepted_result, db, effect_attempt as contract, pg
from tests.pg._shared import PG_MARKS
from tests.pg.test_effect_attempt import APPLIER, _app, attempts_store, current, opened  # noqa: F401
from tests.pg.test_effect_intent import _app as _owner_app, _get
from tests.pg.test_project_deps import migrated, project  # noqa: F401
from tests.pg.test_protected_artifact_acceptance import CHECKER, accept, receipt, setup
from tests.pg.test_served_decisions import env  # noqa: F401
from tests.test_accepted_result_served import ServedExportContract

pytestmark = PG_MARKS


def _packet(repo, backend, store, item):
    return accepted_result.create(repo, *accepted_result.read_store(backend, store, item))


@pytest.fixture
def source(tmp_path, store):
    """An accepted item in SQLite, with ids far from the shared store's sequences."""
    conn = db.get_connection(tmp_path / "source.db")
    db.init_db(conn)
    base = 1_500_000_000 + int(uuid.uuid4().hex[:6], 16) * 8
    for table in ("sprint", "track", "work_item", "event", "reservation", "work_release", "work_decision", "ref",
                  "release_commit"):
        conn.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
        conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", (table, base))
    conn.commit()
    sprint = db.create_sprint(conn, name="S", goal="", status="active")
    item = db.create_work_item(conn, sprint, db.get_or_create_track(conn, sprint, "main"), "Ship", description="Exact")
    db.add_ref(conn, item, "pr", "https://example.invalid/1", "")
    db.reserve(conn, item, session_id="s1", actor="worker", role="execution")
    db.set_work_item_status(conn, item, "active", actor="worker",
                            expected_revision=db.item_status_revision(db.get_work_item(conn, item)))
    db.create_event(conn, sprint, actor="worker", event_type="finding", work_item_id=item, payload={"summary": "Checked"})
    db.record_decision(conn, item, "accept", actor="owner", rationale="ok", evidence_digests=["a" * 64])
    conn.execute("INSERT INTO release_commit (release_digest, commit_sha) SELECT release_digest, ? FROM work_release", ("b" * 40,))
    conn.commit()
    yield conn, item
    conn.close()


def _move(conn, store):
    out = io.StringIO()
    pg.export_ndjson(conn, store.repo_id, out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_a_sqlite_result_keeps_its_records_joins_and_classes_in_postgresql(source, store):
    conn, item = source
    before = _packet(store.repo_id, db, conn, item)
    pg.import_ndjson(store, _move(conn, store), trusted_state_transfer=True)
    after = _packet(store.repo_id, pg, store, item)
    store.conn.rollback()
    for part in ("subject", "source", "records", "links", "coverage", "closure"):
        assert after[part] == before[part], part
    assert after["closure"]["missing"] == 0
    assert {row["type"] for row in after["links"]} >= {
        "item-terminal-decision", "decision-release", "decision-evidence", "attempt-release", "event-decision",
        "event-attempt", "release-item", "commit-release",
    }
    with pytest.raises(accepted_result.PacketError, match="was not found"):
        _packet(store.repo_id, pg, store, 1)


@pytest.mark.parametrize("table,shows", [
    ("event", False), ("ref", False), ("reservation", True),
])
def test_a_record_class_lost_in_transfer_is_detected(source, store, table, shows):
    conn, item = source
    before = _packet(store.repo_id, db, conn, item)
    pg.import_ndjson(store, [row for row in _move(conn, store) if row["table"] != table], trusted_state_transfer=True)
    after = _packet(store.repo_id, pg, store, item)
    store.conn.rollback()
    assert after["source"]["records_sha256"] != before["source"]["records_sha256"]
    assert (after["closure"]["missing"] > 0) is shows


def test_real_protected_effect_records_join_the_item_they_name(attempts_store):  # noqa: F811
    store = attempts_store
    item, intent, _args, _result, consume = opened(store)
    _app(store).invoke(contract.OPERATION_REDEEM, consume, APPLIER)
    reads = [{"repo_id": store.repo_id, "intent": _get(store, intent["intent_id"])}, current(store, consume)]
    base = accepted_result.read_store(pg, store, item)
    packet = accepted_result.create(store.repo_id, *base, effects=reads)
    store.conn.rollback()
    report = accepted_result.inspect(packet)
    assert report["integrity"]["problems"] == []
    states = {(row["type"], row["state"]) for row in packet["links"]}
    assert states >= {("intent-item", "present"), ("intent-release", "present"), ("effect-attempt-intent", "present"),
                      ("effect-event-previous", "present"), ("intent-run", "unknown")}
    assert packet["closure"]["missing"] == 0
    # Losing one history event, or its content, is visible in what remains.
    lost = {**reads[1], "events": reads[1]["events"][:1]}
    partial = accepted_result.create(store.repo_id, *base, effects=[reads[0], lost])
    assert [row["type"] for row in partial["links"] if row["state"] == "missing"] == ["attempt-history"]
    with pytest.raises(accepted_result.PacketError, match="different repository"):
        accepted_result.create("other", *base, effects=reads)


def test_a_real_protected_receipt_joins_its_intent_and_run_evidence(store):
    item, reservation, intent = setup(store)
    ref, _, body = receipt(store, intent, pg.get_release(store, reservation["release_digest"]))
    accept(_owner_app(store), intent, ref)
    entry = _owner_app(store).invoke("work.evidence.entry-v1", {"run_id": ref["run_id"], "chain_seq": 0}, CHECKER)
    base = accepted_result.read_store(pg, store, item)
    supplied = [{"repo_id": store.repo_id, "intent": _get(store, intent["intent_id"])}, entry]
    packet = accepted_result.create(store.repo_id, *base, effects=supplied)
    store.conn.rollback()
    assert accepted_result.inspect(packet)["integrity"]["problems"] == []
    held = {row["type"]: row["content"] for row in packet["records"]}
    assert held["protected_receipt"]["receipt"] == body and held["evidence"]["item_id"] == ref["item_id"]
    states = {(row["type"], row["state"]) for row in packet["links"]}
    assert states >= {("intent-receipt", "present"), ("receipt-intent", "present"), ("receipt-evidence", "present")}
    past = _owner_app(store).invoke("work.evidence.entry-v1", {"run_id": ref["run_id"], "chain_seq": 1}, CHECKER)
    assert accepted_result.read_effect(past, store.repo_id) == []


class TestServedExport(ServedExportContract):
    pass


def test_a_takeover_leaves_no_session_handle_in_a_postgresql_packet(store):
    sprint = pg.create_sprint(store, "S", status="active")
    item = pg.create_work_item(store, sprint, pg.get_or_create_track(store, sprint, "main"), "Ship")
    pg.reserve(store, item, session_id="s1", actor="a", role="execution")
    taken = pg.reserve(store, item, session_id="0199bbbb-session-second", actor="b", role="execution",
                       interrupt_existing=True)
    pg.reassign_reservation(store, taken["id"], actor="c", session_id="0199cccc-session-third")
    packet = _packet(store.repo_id, pg, store, item)
    assert "-session-" not in json.dumps(packet) and "(s1)" not in json.dumps(packet)
    removed = {(row["type"], name) for row in packet["records"] for name in row["removed"]}
    assert removed == {("reservation", "interruption_reason"), ("reservation", "session_id"),
                       ("event", "payload.session_id"), ("event", "payload.previous_session_id"),
                       ("event", "payload.correlation_ref")}


def test_blockers_in_other_repositories_are_counted_and_not_named(project):  # noqa: F811
    project.add()
    repo, item = project.blocked
    packet = _packet(repo, pg, project.stores[repo], item)
    assert packet["source"]["blockers_elsewhere"] == 1
    assert project.blocker[0] not in json.dumps(packet) and "Release the harness" not in json.dumps(packet)
    shown = accepted_result.render(accepted_result.inspect(packet))
    assert "Blockers in other repositories: 1, not listed here" in shown
    served = project.read("work.read.item", repo, {"item_id": item})
    assert len(served["deps"]["remote_blocked_by"]) == 1
    repo, item = project.blocker
    assert _packet(repo, pg, project.stores[repo], item)["source"]["blockers_elsewhere"] == 0
