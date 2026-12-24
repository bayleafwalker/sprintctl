"""Result packets: joins come from records, and losing one is visible."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import sqlite3

import pytest

from sprintctl import accepted_result as packets
from sprintctl import db, effect_attempt_pg, effect_intent, effect_verification, pg, releases, work_archive
from sprintctl.cli import cli
from sprintctl.result_packet import PacketError, canonical
from tests.conftest import seed_legacy_claim

AT = "2026-10-18T12:00:00Z"
UUID = "11111111-2222-4333-8444-555555555555"
SOURCE = {"kind": "everything", "reads": "one-snapshot", "observed_at": None, "item_revision": None, "status_revision": None,
          "blockers_elsewhere": 0}
COMPLETE = dict.fromkeys(packets._TYPES, "complete")
STORE = {**SOURCE, "kind": "store"}
RUN = "run_" + "0" * 26


@pytest.fixture(autouse=True)
def a_source_that_carries_every_class(monkeypatch):
    """No real source holds every class, so the full synthetic chain needs its own."""
    if hasattr(packets, "SOURCES"):
        monkeypatch.setitem(packets.SOURCES, "everything", COMPLETE)


def chain():
    """One item whose every record class is held and whose every join resolves, except the run row."""
    text = hashlib.sha256(b"Do it").hexdigest()
    revision = f"item:{UUID}@description:v0@sha256:{text}@revise:0"
    contract = {"verification_profile": "human-authorized", "review_protocol": releases.BROWSER_REVIEW_PROTOCOL,
                "effect_verification_required": True}
    release = releases.release_digest(UUID, revision, contract, [])
    report = {"outcome": "succeeded", "summary": "done", "payload": {"k": 1}, "checks": []}
    payload_digest = pg.outcome_payload_digest(**report)
    intent = {"intent_id": "intent_" + "0" * 26, "revision": 1, "state": "applied", "release_digest": release, "item_id": 7,
              "run_id": RUN, "proposer_principal": "worker:0", "repository": "example/repo", "base_commit": "a" * 40,
              "title": "t", "rationale": "r", "unified_diff": "diff", "created_at": AT, "rejection": None,
              "application": {"applier_principal": "applier:0", "commit_sha": "b" * 40, "pr_url": "", "applied_at": AT}}
    intent["canonical_intent_digest"] = effect_intent.canonical_intent_digest(intent)
    detail = {"schema": effect_verification.SCHEMA, "intent_id": intent["intent_id"], "intent_revision": 1,
              "canonical_intent_digest": intent["canonical_intent_digest"], "release_digest": release,
              "artifact": {"domain": effect_verification.ARTIFACT_DOMAIN,
                           "digest": effect_verification.artifact_digest("diff")},
              "checks": [{"name": "ci", "revision": "sha256:" + "c" * 64, "status": "passed"}]}
    first = {"run_id": RUN, "item_id": "e0", "kind": "log", "ref": "r", "digest": "sha256:" + "d" * 64, "collector": "c",
             "validity": {}, "claims": [], "provenance": {}, "chain_seq": 0, "chain_prev_digest": None}
    second = {**first, "item_id": "e1", "kind": effect_verification.KIND,
              "digest": effect_verification.receipt_digest(detail),
              "chain_seq": 1, "chain_prev_digest": pg.evidence_entry_digest(first)}
    binding = {"run_id": RUN, "item_id": "e1", "evidence_digest": second["digest"],
               "entry_digest": pg.evidence_entry_digest(second), "verifier_principal": "verifier:0", "receipt": detail}
    intent["acceptance"] = {"acceptor_principal": "owner:0", "verification": binding}
    attempt_id = "attempt_" + "0" * 26
    authorization = {"attempt_id": attempt_id, "work_item_id": 7, "intent_id": intent["intent_id"],
                     "canonical_intent_digest": intent["canonical_intent_digest"], "release_digest": release}
    authorized = effect_attempt_pg.digest(effect_attempt_pg.AUTHORIZATION_SCHEMA, authorization)
    events, previous = [], None
    for sequence, kind in enumerate(("attempt_authorization_accepted", "invocation_authorization_redeemed",
                                     "application_report_received")):
        body = {"repo_id": "demo", "attempt_id": attempt_id, "event_seq": sequence, "event_kind": kind,
                "authorization_digest": authorized, "previous_event_digest": previous, "payload": {}, "created_at": AT}
        previous = effect_attempt_pg.digest(effect_attempt_pg.EVENT_SCHEMA, body)
        events.append({**body, "event_digest": previous})
    item = {"id": 7, "title": "Task", "description": "Do it", "status": "done", "resolution": "accepted", "priority": 1,
            "terminal_decision_id": 5, "aggregate_uuid": UUID, "created_at": AT, "updated_at": AT}
    return [
        ("item", item),
        ("release", {"id": 1, "work_item_id": 7, "item_revision": revision, "revise_count": 0, "release_digest": release,
                     "acceptance_contract": contract, "context_refs": [], "created_at": AT, "actor": "worker"}),
        ("reservation", {"id": 3, "work_item_id": 7, "actor": "worker", "role": "execution", "state": "released",
                         "release_digest": release, "interruption_reason": None, "created_at": AT, "released_at": AT,
                         "session_id": "private-session"}),
        ("release_commit", {"id": 1, "release_digest": release, "commit_sha": "b" * 40, "observed_at": AT}),
        ("report", {"report_id": "outcome_1", "work_item_id": 7, "principal_id": "worker:0", **report,
                    "payload_digest": payload_digest, "disposition": "settled", "reason_code": None,
                    "verification_profile": "human-authorized", "decision_id": 5, "created_at": AT}),
        ("review_receipt", {"item_id": 7, "report_id": "outcome_1", "payload_digest": payload_digest,
                            "release_digest": release, "decision_id": 5, "reviewer_principal_id": "owner:0"}),
        ("decision", {"id": 5, "kind": "accept", "work_item_id": 7, "release_digest": release,
                      "evidence_digests": [payload_digest], "rationale": "ok", "actor": "owner",
                      "superseded_by_item_id": None, "legacy_source": None, "created_at": AT}),
        ("event", {"id": 10, "work_item_id": 7, "source_type": "system", "actor": "owner", "event_type": "item-decided",
                   "payload": json.dumps({"kind": "accept", "decision_id": 5, "release_digest": release,
                                          "idempotency_key": "private-key"}), "created_at": AT}),
        ("event", {"id": 9, "work_item_id": 7, "source_type": "system", "actor": "worker",
                   "event_type": "reservation.reserved", "payload": {"reservation_id": 3}, "created_at": AT}),
        ("effect_intent", intent), ("protected_receipt", {**binding, "intent_id": intent["intent_id"]}),
        ("evidence", first), ("evidence", second),
        ("effect_attempt", {"authorization": authorization, "authorization_digest": authorized, "state": "redeemed"}),
        *(("attempt_event", row) for row in events),
        ("dependency", {"id": 6, "item_id": 2, "blocked_item_id": 7, "blocker_title": "First", "blocker_status": "done",
                        "blocker_resolution": "accepted", "created_at": AT}),
        ("reference", {"id": 4, "work_item_id": 7, "ref_type": "pr", "url": "https://example.invalid/1", "label": "",
                       "created_at": AT}),
    ]


def build(rows):
    return packets.create("demo", rows, COMPLETE, SOURCE, packaged_at=AT)


def reseal(packet):
    """What a forger without the original digest can do: recompute every derived field."""
    for row in packet["records"]:
        row["key"] = packets._key(row["type"], row["content"])
        row["content_sha256"] = packets._digest(row["content"])
    packet["source"]["records_sha256"] = packets.record_set_digest(packet["records"])
    packet.update(packets._derive(packet["records"], packet["source"]["carried"]))
    packet["packet_sha256"] = packets._digest({k: v for k, v in packet.items() if k != "packet_sha256"})
    return packet


def test_every_join_resolves_and_private_handles_are_not_projected():
    packet = build(chain())
    report = packets.inspect(packet, expected_sha256=packet["packet_sha256"])
    assert report["integrity"]["problems"] == [] and report["integrity"]["external_expectation"] == "matches"
    assert not packets.failed(report)
    # The run row is not one of the packet's classes; it is named and says so.
    assert {row["to"] for row in packet["links"] if row["state"] != "present"} == {f"run:{RUN}"}
    assert packet["closure"]["state"] == "unknown" and packet["closure"]["missing"] == 0
    assert {row["state"] for row in packet["coverage"].values()} == {"present"}
    assert report["accepted_request"] == "unchanged" and report["authorizes_action"] is False
    encoded = json.dumps(packet)
    assert "private-session" not in encoded and "private-key" not in encoded


# Record classes that another held record names, so their loss shows without the original digest.
NAMED = ("release", "reservation", "report", "review_receipt", "decision", "effect_intent", "protected_receipt",
         "evidence", "effect_attempt", "attempt_event")


@pytest.mark.parametrize("kind", [kind for kind in packets._TYPES if kind != "item"])
def test_dropping_any_record_class_is_detected(kind):
    whole = build(chain())
    partial = build([row for row in chain() if row[0] != kind])
    assert partial["source"]["records_sha256"] != whole["source"]["records_sha256"]
    assert packets.failed(packets.inspect(partial, expected_sha256=whole["packet_sha256"]))
    if kind in NAMED:
        assert partial["closure"]["state"] == "open"
        assert any(row["reason"] == "named-record-absent" and (row["to"] or "").startswith((f"{kind}:", "sha256:"))
                   for row in partial["links"])
    else:
        # Nothing names it: only the independent digest, or an emptied role, can show the loss.
        assert partial["closure"]["missing"] == 0
    assert packets.inspect(partial)["integrity"]["self_consistent"]


def link_types():
    return sorted({row["type"] for row in build(chain())["links"] if row["state"] == "present"})


# How a forger would redirect each join: the record holding the field and the path to it.
FIELD = {
    "attempt-history": ("effect_attempt", "authorization", "attempt_id"),
    "attempt-release": ("reservation", "release_digest"),
    "commit-release": ("release_commit", "release_digest"),
    "decision-evidence": ("decision", "evidence_digests"),
    "decision-item": ("decision", "work_item_id"),
    "decision-release": ("decision", "release_digest"),
    "decision-review-receipt": ("review_receipt", "decision_id"),
    "dependency-item": ("dependency", "blocked_item_id"),
    "effect-attempt-intent": ("effect_attempt", "authorization", "intent_id"),
    "effect-attempt-item": ("effect_attempt", "authorization", "work_item_id"),
    "effect-attempt-release": ("effect_attempt", "authorization", "release_digest"),
    "effect-event-attempt": ("attempt_event", "attempt_id"),
    "effect-event-previous": ("attempt_event", "event_seq"),
    "event-attempt": ("event", "payload", "reservation_id"),
    "event-decision": ("event", "payload", "decision_id"),
    "event-item": ("event", "work_item_id"),
    "evidence-previous": ("evidence", "chain_seq"),
    "intent-item": ("effect_intent", "item_id"),
    "intent-receipt": ("effect_intent", "acceptance", "verification", "item_id"),
    "intent-release": ("effect_intent", "release_digest"),
    "item-terminal-decision": ("item", "terminal_decision_id"),
    "receipt-decision": ("review_receipt", "decision_id"),
    "receipt-evidence": ("protected_receipt", "item_id"),
    "receipt-intent": ("protected_receipt", "intent_id"),
    "receipt-release": ("review_receipt", "release_digest"),
    "receipt-report": ("review_receipt", "report_id"),
    "reference-item": ("reference", "work_item_id"),
    "release-item": ("release", "work_item_id"),
    "report-decision": ("report", "decision_id"),
    "report-item": ("report", "work_item_id"),
    "reservation-item": ("reservation", "work_item_id"),
}


def test_the_tamper_table_covers_every_join():
    assert sorted(FIELD) == link_types()


@pytest.mark.parametrize("name", sorted(FIELD))
def test_redirecting_any_join_is_detected_even_when_resealed(name):
    packet = build(chain())
    expected = packet["packet_sha256"]
    kind, *path, field = FIELD[name]
    record = [row for row in packet["records"] if row["type"] == kind
              and (len(path) != 1 or field in row["content"][path[0]])][-1]
    target = record["content"]
    for step in path:
        target = target[step]
    old = target[field]
    target[field] = ["f" * 64] if isinstance(old, list) else old + 90 if isinstance(old, int) else (
        "f" * 64 if len(old) == 64 else old + "x")
    try:  # edited in place: refused outright when the record's own identity moved
        assert packets.failed(packets.inspect(deepcopy(packet)))
    except PacketError as exc:
        assert "identity" in str(exc)
    report = packets.inspect(reseal(packet))
    assert report["integrity"]["self_consistent"] is False or report["closure"]["state"] == "open", name
    assert packets.failed(packets.inspect(packet, expected_sha256=expected))


@pytest.mark.parametrize("kind,field,value", [
    ("release", "acceptance_contract", {"review_required": False}),
    ("report", "summary", "changed"),
    ("effect_intent", "unified_diff", "changed diff"),
    ("review_receipt", "payload_digest", "e" * 64),
    ("evidence", "digest", "sha256:" + "e" * 64),
    ("attempt_event", "payload", {"changed": True}),
    ("item", "resolution", "rejected"),
])
def test_changed_content_fails_its_owner_digest_even_when_resealed(kind, field, value):
    packet = build(chain())
    next(row for row in packet["records"] if row["type"] == kind)["content"][field] = value
    report = packets.inspect(reseal(packet))
    assert report["integrity"]["problems"] and packets.failed(report)


@pytest.mark.parametrize("name", ["links", "coverage", "closure"])
def test_a_forged_join_or_coverage_claim_is_detected(name):
    """The records lost their Release; the packet claims the joins of the whole one."""
    packet = build([row for row in chain() if row[0] != "release"])
    packet[name] = build(chain())[name]
    packet["packet_sha256"] = packets._digest({k: v for k, v in packet.items() if k != "packet_sha256"})
    assert packets.inspect(packet)["integrity"]["problems"] == [f"recorded {name} differ from the records"]


def test_joins_to_records_outside_the_packet_are_listed_as_unknown():
    whole = {(row["type"], row["to"]): row["state"] for row in build(chain())["links"]}
    assert whole["intent-run", f"run:{RUN}"] == whole["evidence-run", f"run:{RUN}"] == "unknown"
    without_effect = [row for row in chain() if row[0] not in ("effect_intent", "protected_receipt")]
    states = {row["type"]: (row["to"], row["state"]) for row in build(without_effect)["links"]}
    assert states["release-effect-intent"] == (None, "unknown")
    rows = [row for row in chain() if row[0] in ("item", "decision")]
    rows[0][1]["resolution"] = "superseded"
    rows[1][1].update(kind="supersede", superseded_by_item_id=8)
    states = {row["type"]: (row["to"], row["state"]) for row in build(rows)["links"]}
    assert states["decision-superseding-item"] == ("item:8", "unknown")


def test_missing_and_unknown_stay_distinct_and_no_join_is_invented():
    rows = [row for row in chain() if row[0] in ("item", "decision")]
    rows[1][1].update(release_digest=None, evidence_digests=[])
    packet = packets.create("demo", rows, packets._STORE_CARRIED, STORE)
    states = {row["type"]: (row["to"], row["state"], row["reason"]) for row in packet["links"]}
    assert states["decision-release"] == (None, "missing", "decision-binds-no-release")
    assert states["decision-evidence"] == (None, "missing", "decision-names-no-evidence")
    assert packet["coverage"]["receipt"]["state"] == "unknown"
    assert packet["coverage"]["reference"]["state"] == "missing"
    rows[1][1]["evidence_digests"] = ["9" * 64]
    packet = packets.create("demo", rows, packets._STORE_CARRIED, STORE)
    (evidence,) = [row for row in packet["links"] if row["type"] == "decision-evidence"]
    assert (evidence["state"], evidence["reason"]) == ("unknown", "no-held-record-has-this-digest")
    assert "actor" not in evidence and "NOT" not in packets.render(packets.inspect(packet))


def test_a_changed_artifact_or_request_does_not_inherit_acceptance():
    packet = build(chain())
    accepted = next(row for row in packet["records"] if row["type"] == "decision")["content"]["evidence_digests"]
    assert not packets.failed(packets.inspect(packet, artifact_sha256="sha256:" + accepted[0]))
    changed = packets.inspect(packet, artifact_sha256="sha256:" + "0" * 64)
    assert packets.failed(changed) and "inherits no acceptance" in packets.render(changed)
    rows = chain()
    rows[0][1]["description"] = "Do something else"
    assert packets.inspect(build(rows))["accepted_request"] == "changed-since-acceptance"


@pytest.mark.parametrize("change,message", [
    (lambda p: p.update(serializer_version=2), "unsupported packet version"),
    (lambda p: p["limitations"].pop(), "unsupported packet limitations"),
    (lambda p: p["records"][0].update(evidence_class="human-review-receipt"), "evidence class"),
    (lambda p: p["records"].append(p["records"][0]), "duplicate identity"),
    (lambda p: p["records"][0]["content"].update(target="production"), "unsupported fields"),
    (lambda p: p["records"].clear(), "exactly one work item"),
    (lambda p: p.update(schema="other/v1"), "unsupported packet version"),
    (lambda p: p.update(serializer_version=True), "unsupported packet version"),
    (lambda p: p.update(packaged_at="yesterday"), "packaged_at"),
    (lambda p: p.update(packet_sha256="abc"), "SHA256"),
    (lambda p: p["subject"].update(note=1), "packet fields"),
    (lambda p: p["source"].update(note=1), "packet fields"),
    (lambda p: p["source"]["carried"].update(note=1), "packet fields"),
    (lambda p: p["source"].update(blockers_elsewhere=True), "other repositories"),
    (lambda p: p["source"].update(blockers_elsewhere=-1), "other repositories"),
    (lambda p: p.update(records={}), "must be an array"),
    (lambda p: p["records"][0].update(note=1), "packet fields"),
    (lambda p: p["records"][0].update(type=["item"]), "unsupported packet record"),
    (lambda p: p["records"][0].update(type="run"), "unsupported packet record"),
    (lambda p: p["records"][0].update(content=[]), "unsupported packet record"),
    (lambda p: next(r for r in p["records"] if r["type"] == "item")["content"].pop("id"), "no identity"),
    (lambda p: next(r for r in p["records"] if r["type"] == "dependency")["content"].pop("created_at"), "incomplete"),
    (lambda p: p["records"][0].update(removed="x"), "list of removed content"),
    (lambda p: p["records"][0].update(removed=7), "list of removed content"),
    (lambda p: p["records"][0].update(removed=[1]), "list of removed content"),
    (lambda p: p["records"][0].update(removed=["b", "a"]), "list of removed content"),
])
def test_malformed_packets_are_refused(change, message):
    packet = build(chain())
    change(packet)
    with pytest.raises(PacketError, match=message):
        packets.inspect(packet)


def test_credentials_and_conflicting_duplicates_are_refused():
    rows = chain()
    rows[0][1]["description"] = "token ghp_" + "a" * 36
    with pytest.raises(PacketError, match="credential-shaped"):
        build(rows)
    rows = chain()
    with pytest.raises(PacketError, match="supplied before with different content"):
        build([*rows, ("item", {**rows[0][1], "title": "Other"})])


# -- SQLite: export, a second store, and the retained packet ---------------------

@pytest.fixture
def sprint(active_sprint):
    return active_sprint["id"]


@pytest.fixture
def accepted_item(conn, sprint):
    track = db.get_or_create_track(conn, sprint, "main")
    item = db.create_work_item(conn, sprint, track, "Ship it", description="Exact request")
    db.reserve(conn, item, session_id="s1", actor="worker", role="execution")
    db.set_work_item_status(conn, item, "active", actor="worker",
                            expected_revision=db.item_status_revision(db.get_work_item(conn, item)))
    db.create_event(conn, sprint, actor="worker", event_type="finding", work_item_id=item,
                    payload={"summary": "Checked"})
    db.record_decision(conn, item, "accept", actor="owner", rationale="ok", evidence_digests=["a" * 64])
    return item


def run(runner, *args, code=0):
    result = runner.invoke(cli, [str(arg) for arg in args])
    assert result.exit_code == code, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result.output


def test_cli_exports_inspects_and_detects_a_changed_digest(runner, accepted_item, tmp_path):
    path = tmp_path / "packet.json"
    digest = run(runner, "result", "packet", "export", "--item-id", accepted_item, "--output", path).split()[-1]
    text = run(runner, "result", "packet", "inspect", path, "--expected-sha256", digest)
    assert "Joins: unknown" in text and "0 missing" in text
    run(runner, "result", "packet", "inspect", path, "--require-closed", code=1)
    packet = json.loads(path.read_text())
    next(r for r in packet["records"] if r["type"] == "decision")["content"]["evidence_digests"] = ["b" * 64]
    path.write_bytes(canonical(packet))
    assert "does not have the recorded digest" in run(runner, "result", "packet", "inspect", path, code=1)
    path.write_bytes(canonical(reseal(packet)))
    assert "mismatch" in run(runner, "result", "packet", "inspect", path, "--expected-sha256", digest, code=1)


def test_sprint_import_retains_the_result_in_a_second_store(
    runner, accepted_item, sprint, tmp_path, monkeypatch
):
    exported, original, retained = tmp_path / "sprint.json", tmp_path / "a.json", tmp_path / "b.json"
    run(runner, "result", "packet", "export", "--item-id", accepted_item, "--output", original)
    run(runner, "export", "--sprint-id", sprint, "--output", exported)
    monkeypatch.setenv("SPRINTCTL_DB", str(tmp_path / "second.db"))
    run(runner, "import", "--file", exported)
    item = json.loads(run(runner, "item", "list", "--sprint-id", 1, "--json"))
    copied = (item["items"] if isinstance(item, dict) else item)[0]["id"]
    run(runner, "result", "packet", "export", "--item-id", copied, "--imported", "--output", retained)
    before, after = (json.loads(path.read_text()) for path in (original, retained))
    for part in ("subject", "records", "links", "coverage", "closure"):
        assert after[part] == before[part]
    assert after["source"]["records_sha256"] == before["source"]["records_sha256"]
    # The copy itself claims no Decision: the source's acceptance is history, not authority.
    own = tmp_path / "own.json"
    run(runner, "result", "packet", "export", "--item-id", copied, "--output", own)
    assert json.loads(own.read_text())["coverage"]["decision"]["state"] == "missing"
    # A second copy still holds the first store's packet.
    again = tmp_path / "again.json"
    run(runner, "export", "--sprint-id", 1, "--output", again)
    monkeypatch.setenv("SPRINTCTL_DB", str(tmp_path / "third.db"))
    run(runner, "import", "--file", again)
    third = tmp_path / "c.json"
    run(runner, "result", "packet", "export", "--item-id", 1, "--imported", "--output", third)
    assert json.loads(third.read_text())["packet_sha256"] == after["packet_sha256"]


@pytest.mark.parametrize("damage", ["digest", "record", "subject"])
def test_sprint_import_writes_nothing_when_a_packet_does_not_verify(
    runner, accepted_item, sprint, tmp_path, monkeypatch, damage
):
    exported = tmp_path / "sprint.json"
    run(runner, "export", "--sprint-id", sprint, "--output", exported)
    envelope = json.loads(exported.read_text())
    packet = envelope["result_packets"][str(accepted_item)]
    if damage == "digest":
        packet["packet_sha256"] = "sha256:" + "0" * 64
    elif damage == "record":
        packet["records"] = [row for row in packet["records"] if row["type"] != "release"]
    else:
        envelope["items"][0]["aggregate_uuid"] = UUID
    exported.write_text(json.dumps(envelope))
    second = tmp_path / "second.db"
    monkeypatch.setenv("SPRINTCTL_DB", str(second))
    assert "Import aborted" in run(runner, "import", "--file", exported, code=1)
    target = db.get_connection(second)
    assert target.execute("SELECT count(*) FROM sprint").fetchone()[0] == 0
    target.close()


def test_an_import_from_an_older_release_still_works(runner, accepted_item, sprint, tmp_path, monkeypatch):
    exported = tmp_path / "sprint.json"
    run(runner, "export", "--sprint-id", sprint, "--output", exported)
    envelope = json.loads(exported.read_text())
    del envelope["result_packets"]
    exported.write_text(json.dumps(envelope))
    monkeypatch.setenv("SPRINTCTL_DB", str(tmp_path / "second.db"))
    run(runner, "import", "--file", exported)
    assert "retains no imported result packet" in run(
        runner, "result", "packet", "export", "--item-id", 1, "--imported", "--output", tmp_path / "x.json", code=1)


# -- session handles --------------------------------------------------------------

HANDLE, SECOND = "0199aaaa-session-first", "0199bbbb-session-second"


@pytest.fixture
def interrupted_item(conn, sprint):
    """Reserved, taken over, reassigned and decided, with a note that quotes a handle."""
    track = db.get_or_create_track(conn, sprint, "main")
    item = db.create_work_item(conn, sprint, track, "Ship it", description="Exact request")
    db.reserve(conn, item, session_id=HANDLE, actor="a", role="execution")
    taken = db.reserve(conn, item, session_id=SECOND, actor="b (night)", role="execution", interrupt_existing=True,
                       correlation_ref=f"thread {SECOND}")
    db.reassign_reservation(conn, taken["id"], actor="c", session_id="0199cccc-session-third")
    db.create_event(conn, sprint, actor="b", event_type="finding", work_item_id=item,
                    payload={"summary": f"continued from {HANDLE}", "detail": {"runtime_session_id": HANDLE}})
    db.set_work_item_status(conn, item, "active", actor="b",
                            expected_revision=db.item_status_revision(db.get_work_item(conn, item)))
    db.record_decision(conn, item, "accept", actor="owner", rationale=f"checked in {SECOND}", evidence_digests=["a" * 64])
    return item


def test_no_session_handle_is_exported_and_each_removal_is_named(runner, interrupted_item, tmp_path):
    path = tmp_path / "packet.json"
    run(runner, "result", "packet", "export", "--item-id", interrupted_item, "--output", path)
    text = path.read_text()
    for handle in (HANDLE, SECOND, "0199cccc-session-third"):
        assert handle not in text
    packet = json.loads(text)
    rows = {}
    for row in packet["records"]:
        rows.setdefault(row["content"].get("event_type", row["type"]), []).append(row)
    interrupted = next(row for row in rows["reservation"] if row["content"]["state"] == "interrupted")
    assert interrupted["content"]["interruption_reason"] == "interrupted by b [session handle removed]"
    assert interrupted["removed"] == ["interruption_reason", "session_id"]
    assert rows["reservation.reassigned"][0]["removed"] == ["payload.previous_session_id"]
    assert rows["reservation.reassigned"][0]["content"]["payload"]["previous_actor"] == "b (night)"
    assert "payload.correlation_ref" in rows["reservation.reserved"][1]["removed"]
    assert rows["finding"][0]["removed"] == ["payload.detail.runtime_session_id", "payload.summary"]
    assert rows["finding"][0]["content"]["payload"]["summary"] == "continued from [session handle removed]"
    assert rows["decision"][0]["removed"] == ["rationale"]
    assert rows["item"][0]["removed"] == []
    shown = run(runner, "result", "packet", "inspect", path)
    assert "Removed from the source records:" in shown and "decision:1: rationale" in shown


@pytest.mark.parametrize("change", [
    lambda row: row["removed"].clear(), lambda row: row["removed"].append("title"),
    lambda row: row.update(removed="payload.session_id"),
])
def test_a_changed_removal_notice_is_detected(change):
    packet = build(chain())
    expected = packet["packet_sha256"]
    change(next(row for row in packet["records"] if row["removed"]))
    try:
        assert packets.failed(packets.inspect(packet, expected_sha256=expected))
        packet["packet_sha256"] = packets._digest({k: v for k, v in packet.items() if k != "packet_sha256"})
        assert packets.failed(packets.inspect(packet))
    except PacketError as exc:
        assert "removed" in str(exc)


@pytest.mark.parametrize("kind,field", [("report", "summary"), ("release", "context_refs"), ("item", "description")])
def test_a_handle_inside_content_an_owner_digest_covers_is_refused(kind, field):
    rows = chain()
    next(row for name, row in rows if name == "reservation")["session_id"] = HANDLE
    row = next(row for name, row in rows if name == kind)
    row[field] = [f"see {HANDLE}"] if field == "context_refs" else f"see {HANDLE}"
    with pytest.raises(PacketError, match=f"^{kind} record 1 .*session handle.*{field}"):
        build(rows)


def test_a_session_field_inside_evidence_is_refused():
    rows = chain()
    next(row for name, row in rows if name == "evidence")["provenance"] = {"session_id": HANDLE}
    with pytest.raises(PacketError, match=r"session handle.*provenance \(session_id\)"):
        build(rows)


def test_a_foreign_packet_that_still_holds_a_session_field_is_refused():
    packet = build(chain())
    next(row for row in packet["records"] if row["type"] == "event")["content"]["payload"]["session_id"] = HANDLE
    with pytest.raises(PacketError, match="session handle"):
        packets.inspect(reseal(packet))


@pytest.mark.parametrize("name", [
    "session_id", "runtime_session_id", "session", "predecessor_session", "idempotency_key", "correlation_ref",
    "correlation_id", "instance_id", "hostname", "worktree_host", "git_worktree", "pid", "claim_token"])
def test_every_private_event_field_is_removed_at_any_depth(name):
    rows = chain()
    event = next(row for kind, row in rows if kind == "event")
    event["payload"] = {"notes": [{name: "s1", "kept": 1}], name: None, "kept": 2}
    record = next(row for row in build(rows)["records"] if row["key"] == "event:10")
    assert record["content"]["payload"] == {"notes": [{"kept": 1}], "kept": 2}
    assert record["removed"] == sorted([f"payload.{name}", f"payload.notes[0].{name}"])


def test_a_short_session_name_does_not_rewrite_ordinary_words():
    rows = chain()
    next(row for name, row in rows if name == "reservation")["session_id"] = "main"
    next(row for name, row in rows if name == "decision")["rationale"] = "the main path works"
    (decision,) = [row for row in build(rows)["records"] if row["type"] == "decision"]
    assert decision["content"]["rationale"] == "the main path works" and decision["removed"] == []


# -- misleading but resealed ------------------------------------------------------

def store_packet(rows=None):
    kept = [row for row in chain() if row[0] in packets.SOURCES["store"] and packets._STORE_CARRIED[row[0]] == "complete"]
    return packets.create("demo", kept if rows is None else rows, packets._STORE_CARRIED, STORE, packaged_at=AT)


def test_only_the_terminal_accept_decision_covers_an_artifact():
    packet = store_packet()
    digest = "sha256:" + next(row for row in packet["records"] if row["type"] == "decision")["content"]["evidence_digests"][0]
    assert not packets.failed(packets.inspect(packet, artifact_sha256=digest))
    rejected = deepcopy(packet)
    decision = next(row for row in rejected["records"] if row["type"] == "decision")
    extra = deepcopy(decision)
    decision["content"].update(kind="reject", evidence_digests=[])
    extra["content"]["id"] = 6
    rejected["records"].append(extra)
    for row in rejected["records"]:
        if row["type"] == "item":
            row["content"]["resolution"] = "rejected"
        if row["content"].get("event_type") == "item-decided":
            row["content"]["payload"]["kind"] = "reject"
    for row in rejected["records"]:
        row["key"] = packets._key(row["type"], row["content"])
    rejected["records"].sort(key=lambda row: row["key"])
    rejected = reseal(rejected)
    report = packets.inspect(rejected, artifact_sha256=digest)
    assert report["integrity"]["self_consistent"]
    assert report["artifact"]["named_by_accept_decisions"] == [] and packets.failed(report)
    assert report["accepted_request"] == "unknown"


def test_an_open_item_with_a_terminal_decision_is_inconsistent():
    packet = store_packet()
    next(row for row in packet["records"] if row["type"] == "item")["content"]["status"] = "active"
    report = packets.inspect(reseal(packet))
    assert any("not done" in problem for problem in report["integrity"]["problems"])


def test_a_dropped_class_cannot_be_relabelled_as_not_carried():
    packet = store_packet([row for row in chain() if row[0] in ("item", "release", "reservation", "event")])
    assert packet["closure"]["state"] == "open"
    packet["source"]["carried"]["decision"] = "not-carried"
    with pytest.raises(PacketError, match="decision.*store source"):
        packets.inspect(reseal(packet))


@pytest.mark.parametrize("kind,claim", [
    ("evidence", "supplied-only"), ("report", "supplied-only"), ("evidence", "complete"), ("evidence", ["x"])])
def test_supplied_only_needs_a_supplied_record_of_an_effect_class(kind, claim):
    packet = store_packet()
    packet["source"]["carried"][kind] = claim
    with pytest.raises(PacketError, match=f"{kind} records {'do not match' if claim == 'supplied-only' and kind == 'evidence' else 'are not-carried'}"):
        packets.inspect(reseal(packet))


def test_a_served_record_may_lack_a_field_but_a_blocker_may_not():
    packet = store_packet()
    del content(packet, "item")["updated_at"]
    assert packets.inspect(reseal(packet))["integrity"]["problems"] == []


def test_records_of_a_class_the_source_does_not_carry_are_refused():
    report = next(row for row in chain() if row[0] == "report")
    with pytest.raises(PacketError, match="report"):
        store_packet([*(row for row in chain() if row[0] in ("item", "release", "decision")), report])


@pytest.mark.parametrize("field,value", [("kind", "invented"), ("kind", ["store"]), ("reads", "separate-calls")])
def test_an_unknown_source_is_refused(field, value):
    packet = store_packet()
    packet["source"][field] = value
    with pytest.raises(PacketError, match="source"):
        packets.inspect(reseal(packet))


def test_records_out_of_canonical_order_are_refused():
    packet = store_packet()
    packet["records"].reverse()
    with pytest.raises(PacketError, match="order"):
        packets.inspect(reseal(packet))


def test_a_class_the_source_does_not_carry_is_unknown_never_missing():
    packet = store_packet()
    states = {row["type"]: (row["state"], row["reason"]) for row in packet["links"]}
    assert states["decision-review-receipt"] == ("unknown", "class-not-carried")
    assert packet["coverage"]["artifact"]["classes_not_carried"] == ["report", "effect_intent"]


@pytest.mark.parametrize("kind,field,value", [
    ("item", "description", 7), ("release", "item_revision", None), ("dependency", "blocker_status", ...),
    ("decision", "evidence_digests", None), ("event", "payload", []), ("reservation", "role", ...),
])
def test_a_malformed_record_is_a_clean_refusal(kind, field, value, runner, tmp_path):
    packet = store_packet()
    content = next(row for row in packet["records"] if row["type"] == kind)["content"]
    if value is ...:
        del content[field]
    else:
        content[field] = value
    for row in packet["records"]:
        row["content_sha256"] = packets._digest(row["content"])
    path = tmp_path / "packet.json"
    path.write_bytes(canonical(packet))
    for output in ("text", "json"):
        result = runner.invoke(cli, ["result", "packet", "inspect", str(path), "--format", output])
        assert result.exit_code == 1 and result.output.startswith("Error: ") and isinstance(result.exception, SystemExit)


@pytest.mark.parametrize("raw", ["[]", "7", "null", '"x"', '{"history": 7}', '{"history": []}', '{"history": null}'])
def test_an_archive_that_is_not_an_archive_is_a_clean_refusal(raw, runner, conn, tmp_path):
    source, output = tmp_path / "archive.json", tmp_path / "out.json"
    source.write_text(raw)
    result = runner.invoke(cli, ["result", "packet", "export", "--item-id", "1", "--archive", str(source), "--output", str(output)])
    assert result.exit_code == 1 and result.output.startswith("Error: ") and isinstance(result.exception, SystemExit)
    assert not output.exists()


# -- sprint import ------------------------------------------------------------------

TABLES = ("sprint", "track", "work_item", "event", "ref", "reservation", "claim_history")


@pytest.fixture
def envelope(runner, accepted_item, conn, sprint, tmp_path, monkeypatch):
    db.add_ref(conn, accepted_item, "pr", "https://example.invalid/1", "")
    path = tmp_path / "sprint.json"
    run(runner, "export", "--sprint-id", sprint, "--output", path)
    monkeypatch.setenv("SPRINTCTL_DB", str(tmp_path / "second.db"))
    return json.loads(path.read_text())


def refused(runner, tmp_path, envelope):
    """Import must exit 1 with a message, no traceback and no row in any table."""
    path = tmp_path / "changed.json"
    path.write_text(json.dumps(envelope))
    result = runner.invoke(cli, ["import", "--file", str(path)])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), result.output
    assert "Import aborted" in result.output
    target = db.get_connection(tmp_path / "second.db")
    assert [target.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in TABLES] == [0] * len(TABLES)
    target.close()
    return result.output


def imported_event(envelope, payload):
    template = envelope["events"][-1]
    return {**template, "id": 999, "event_type": packets.IMPORTED_EVENT_TYPE, "payload": json.dumps(payload)}


def test_a_packet_hidden_among_the_events_is_verified_too(runner, envelope, tmp_path):
    (packet,) = envelope["result_packets"].values()
    payload = {"packet_sha256": packet["packet_sha256"], "packet": packet}
    bad = deepcopy(payload)
    next(r for r in bad["packet"]["records"] if r["type"] == "decision")["content"]["rationale"] = "forged"
    for wrong in (bad, {"packet_sha256": packet["packet_sha256"]}, {"packet": packet}, {},
                  {**payload, "packet_sha256": "sha256:" + "0" * 64}, {**payload, "note": "extra"}):
        assert "result packet" in refused(runner, tmp_path, {**envelope, "events": [*envelope["events"], imported_event(envelope, wrong)]})
    good = tmp_path / "good.json"
    good.write_text(json.dumps({**envelope, "events": [*envelope["events"], imported_event(envelope, payload)]}))
    run(runner, "import", "--file", good)


@pytest.mark.parametrize("change", [
    lambda payload: payload.pop("packet"), lambda payload: payload["packet"]["records"].pop(),
    lambda payload: payload.update(packet=[]), lambda payload: payload.update(packet_sha256="sha256:" + "0" * 64),
    lambda payload: payload["packet"]["records"][0]["content"].update(actor="forged"),
])
def test_a_retained_packet_that_does_not_verify_is_not_returned(change, runner, envelope, tmp_path):
    path, output = tmp_path / "ok.json", tmp_path / "out.json"
    path.write_text(json.dumps(envelope))
    run(runner, "import", "--file", path)
    target = db.get_connection(tmp_path / "second.db")
    for trigger in target.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='event'").fetchall():
        target.execute(f"DROP TRIGGER {trigger[0]}")
    ident, payload = target.execute("SELECT id, payload FROM event WHERE event_type=?", (packets.IMPORTED_EVENT_TYPE,)).fetchone()
    payload = json.loads(payload)
    change(payload)
    target.execute("UPDATE event SET payload=? WHERE id=?", (json.dumps(payload), ident))
    target.commit()
    target.close()
    result = runner.invoke(cli, ["result", "packet", "export", "--item-id", "1", "--imported", "--output", str(output)])
    assert result.exit_code == 1 and result.output.startswith("Error: ") and isinstance(result.exception, SystemExit)
    assert not output.exists()


@pytest.mark.parametrize("change", [
    lambda e: e["items"][0].update(id="1"), lambda e: e["tracks"][0].update(id="1"), lambda e: e["items"].append(dict(e["items"][0])),
    lambda e: e["items"][0].pop("title"), lambda e: e["items"][0].pop("track_id"), lambda e: e["items"][0].update(track_id=[]), lambda e: e["events"][0].pop("actor"),
    lambda e: e["refs"].update(x=[]), lambda e: next(iter(e["refs"].values()))[0].update(ref_type="nonsense"),
    lambda e: e["reservations"][0].pop("actor"), lambda e: e["reservations"][0].update(state="nonsense"),
    lambda e: e["sprint"].pop("name"), lambda e: e.pop("sprint"), lambda e: e.update(items=7),
    lambda e: e.update(result_packets=[]), lambda e: e.update(result_packets=None), lambda e: e.update(result_packets={"1": None}),
    lambda e: e.update(result_packets={}), lambda e: e.update(result_packets={"9": next(iter(e["result_packets"].values()))}),
    lambda e: e.update(result_packet_omissions=[]), lambda e: e.update(result_packet_omissions={"1": 7}),
])
def test_an_import_that_cannot_finish_writes_nothing(change, runner, envelope, tmp_path):
    change(envelope)
    refused(runner, tmp_path, envelope)


def test_an_interrupted_import_writes_nothing(runner, envelope, tmp_path, monkeypatch):
    def stop(*_args, **_kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(db, "add_ref", stop)
    path = tmp_path / "ok.json"
    path.write_text(json.dumps(envelope))
    runner.invoke(cli, ["import", "--file", str(path)])
    target = db.get_connection(tmp_path / "second.db")
    assert [target.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in TABLES] == [0] * len(TABLES)
    target.close()


def test_a_packet_that_cannot_be_exported_is_recorded_in_the_file(runner, accepted_item, conn, sprint, tmp_path, monkeypatch):
    for _ in range(3):
        db.create_event(conn, sprint, actor="worker", event_type="finding", work_item_id=accepted_item,
                        payload={"summary": "x" * 800_000})
    path = tmp_path / "sprint.json"
    assert "no result packet exported" in run(runner, "export", "--sprint-id", sprint, "--output", path)
    envelope = json.loads(path.read_text())
    assert envelope["result_packets"] == {}
    assert envelope["result_packet_omissions"] == {str(accepted_item): "JSON input exceeds 2 MiB"}
    monkeypatch.setenv("SPRINTCTL_DB", str(tmp_path / "second.db"))
    assert f"Source item {accepted_item} arrived without its result packet" in run(
        runner, "import", "--file", path)


# -- one spelling per instant, and which handles are looked for ----------------------

def record(packet, key):
    return next(row for row in packet["records"] if row["key"] == key)


@pytest.mark.parametrize("value,expected", [
    ("2026-10-18T12:00:00+00:00", AT), ("2026-10-18T14:00:00+02:00", AT), ("2026-10-18T12:00:00", AT), (AT, AT),
    (datetime(2026, 10, 18, 12, tzinfo=timezone.utc), AT), (datetime(2026, 10, 18, 12), AT), ("soon", "soon"), (None, None),
])
def test_an_instant_has_one_spelling(value, expected):
    assert packets._instant(value) == expected


def test_only_time_fields_are_respelled_and_an_event_chain_keeps_its_bytes():
    rows = chain()
    rows[0][1].update(title="2026-10-18T12:00:00+00:00", created_at="2026-10-18T12:00:00+00:00")
    packet = build(rows)
    assert record(packet, "item:7")["content"]["title"] == "2026-10-18T12:00:00+00:00"
    assert record(packet, "item:7")["content"]["created_at"] == AT and packet["packaged_at"] == AT
    event = next(row for kind, row in rows if kind == "attempt_event")
    event["created_at"] = "2026-10-18T12:00:00+00:00"
    held = record(build(rows), f"attempt_event:{event['attempt_id']}/0")
    assert held["content"]["created_at"] == "2026-10-18T12:00:00+00:00"


@pytest.mark.parametrize("handle,found", [
    ("a1b2c3d4e5f6a7b8", True), ("a1b2c3d4e5f6a7b", False), ("abcdefghijklmnopqrst", False)])
def test_free_text_is_searched_only_for_specific_handles(handle, found):
    rows = chain()
    next(row for kind, row in rows if kind == "event")["payload"] = {
        "notes": [{"deep": [{"session_id": handle}]}, f"see {handle}/x"]}
    held = record(build(rows), "event:10")
    assert held["content"]["payload"]["notes"][1] == (f"see {packets.REMOVED}/x" if found else f"see {handle}/x")


def test_the_longest_handle_is_removed_first():
    rows = chain()
    next(row for kind, row in rows if kind == "event")["payload"] = {
        "session_id": HANDLE, "previous_session_id": f"{HANDLE}-resumed", "note": f"{HANDLE}-resumed then {HANDLE}"}
    assert record(build(rows), "event:10")["content"]["payload"] == {
        "note": f"{packets.REMOVED} then {packets.REMOVED}"}


def test_an_empty_session_field_in_digested_content_is_kept_and_an_event_may_have_no_payload():
    rows = chain()
    next(row for kind, row in rows if kind == "evidence")["provenance"] = {"session_id": None, "hostname": None}
    next(row for kind, row in rows if kind == "event" and row["id"] == 9)["payload"] = None
    packet = build(rows)
    assert record(packet, f"evidence:{RUN}/e0")["content"]["provenance"] == {"session_id": None, "hostname": None}
    assert record(packet, "event:9")["content"]["payload"] == {}
    packets.inspect(packet)


def test_a_short_session_field_in_digested_content_refuses_the_export():
    rows = chain()
    next(row for kind, row in rows if kind == "evidence")["provenance"] = {"session_id": "s1"}
    with pytest.raises(PacketError, match=r"provenance \(session_id\)"):
        build(rows)


def test_a_dropped_column_is_listed_only_when_it_held_something():
    rows = chain()
    reservation = next(row for kind, row in rows if kind == "reservation")
    reservation.update(correlation_ref="thread-1", interruption_reason="interrupted by b (s1)")
    held = record(build(rows), "reservation:3")
    assert held["removed"] == ["correlation_ref", "interruption_reason", "session_id"]
    reservation.update(correlation_ref=None, session_id=None, interruption_reason="no activity")
    held = record(build(rows), "reservation:3")
    assert held["removed"] == [] and held["content"]["interruption_reason"] == "no activity"


# -- each join, its absence, and the conditions around it ----------------------------

def edit(name, /, **changes):
    rows = chain()
    for kind, row in rows:
        if kind == name:
            row.update(changes)
    return rows


def states(rows, name):
    return [(row["to"], row["state"], row["reason"]) for row in build(rows)["links"] if row["type"] == name]


def test_links_are_sorted_and_counted():
    packet = build([row for row in chain() if row[0] != "release"])
    order = [(row["type"], row["from"], str(row["to"])) for row in packet["links"]]
    assert order == sorted(order)
    counted = [sum(row["state"] == state for row in packet["links"]) for state in ("present", "missing", "unknown")]
    assert [packet["closure"][name] for name in ("present", "missing", "unknown")] == counted and all(counted)
    closed = packets.create("demo", [row for row in chain() if row[0] in ("release", "reservation")] + [
        ("item", {**chain()[0][1], "status": "active", "resolution": None, "terminal_decision_id": None})],
        packets._STORE_CARRIED, STORE)
    assert closed["closure"]["state"] == "closed"
    assert not [row for row in closed["links"] if row["type"] == "item-terminal-decision"]
    assert packets.inspect(closed)["integrity"]["problems"] == []


def test_an_event_joins_only_what_its_type_says():
    for changes in (
        {"event_type": "finding", "payload": {"decision_id": 5, "reservation_id": 3}},
        {"event_type": "item-decided", "payload": {"reservation_id": 3}},
        {"event_type": "reservation.reserved", "payload": {"decision_id": 5}},
    ):
        rows = [row for row in edit("event", **changes) if row[0] != "event" or row[1]["id"] == 10]
        assert states(rows, "event-decision") == states(rows, "event-attempt") == []


def test_only_a_settled_report_needs_a_decision():
    assert states(edit("report", disposition="rejected", decision_id=None), "report-decision") == []
    assert states(edit("report", decision_id=None), "report-decision") == [(None, "missing", "not-declared")]


def test_a_decision_joins_evidence_by_kind_and_review_protocol():
    entry = next(row for kind, row in chain() if kind == "evidence")
    digest = entry["digest"].removeprefix("sha256:")
    assert states(edit("decision", evidence_digests=[digest]), "decision-evidence") == [
        (f"evidence:{RUN}/e0", "present", None)]
    assert states(edit("decision", evidence_digests=["9" * 64]), "decision-evidence") == [
        ("sha256:" + "9" * 64, "missing", "named-record-absent")]
    plain = edit("release", acceptance_contract={})
    assert states([row for row in plain if row[0] != "review_receipt"], "decision-review-receipt") == []
    assert states([row for row in plain if row[0] != "effect_intent"], "release-effect-intent") == []
    revisions = edit("release", acceptance_contract={"effect_check_revisions": {}})
    assert states([row for row in revisions if row[0] != "effect_intent"], "release-effect-intent") == [
        (None, "unknown", "required-effect-record-not-supplied")]
    rejected = edit("decision", kind="reject")
    for name in ("decision-evidence", "decision-release", "decision-review-receipt"):
        assert states(rejected, name) == []


def test_an_intent_joins_a_receipt_only_once_accepted():
    assert states(edit("effect_intent", state="proposed"), "intent-receipt") == []
    unbound = edit("effect_intent", state="accepted", acceptance=None)
    assert states(unbound, "intent-receipt") == [(None, "missing", "required-receipt-not-bound")]
    next(row for kind, row in unbound if kind == "release")["acceptance_contract"] = {}
    assert states(unbound, "intent-receipt") == []


def test_a_lost_link_of_a_chain_is_named():
    lost = [row for row in chain() if row[0] != "evidence" or row[1]["chain_seq"]]
    assert states(lost, "evidence-previous") == [(f"evidence:{RUN}#0", "missing", "named-record-absent")]
    attempt = "attempt_" + "0" * 26
    supplied = {**COMPLETE, "attempt_event": "supplied-only"}
    lost = [row for row in chain() if row[0] != "attempt_event" or row[1]["event_seq"] != 1]
    found = [row for row in packets._derive(build(lost)["records"], supplied)["links"] if row["state"] == "missing"]
    assert {(row["type"], row["to"]) for row in found} == {
        ("attempt-history", f"attempt_event:{attempt}/1"), ("effect-event-previous", f"attempt_event:{attempt}/1")}
    assert states(edit("effect_attempt", state="accepted"), "attempt-history") == [
        (f"attempt_event:{attempt}/0", "present", None)]


# -- every owner digest and binding, each broken alone and resealed --------------------

def content(packet, kind, index=0):
    return [row["content"] for row in packet["records"] if row["type"] == kind][index]


def rebind(packet, change):
    """Change the protected receipt and carry its own digests along, as a careful forger would."""
    protected, intent, entry = content(packet, "protected_receipt"), content(packet, "effect_intent"), content(packet, "evidence", 1)
    change(protected["receipt"])
    protected["evidence_digest"] = entry["digest"] = effect_verification.receipt_digest(protected["receipt"])
    protected["entry_digest"] = pg.evidence_entry_digest(entry)
    intent["acceptance"]["verification"] = {name: value for name, value in protected.items() if name != "intent_id"}


def reauthorize(packet, **changes):
    attempt = content(packet, "effect_attempt")
    attempt["authorization"].update(changes)
    attempt["authorization_digest"] = effect_attempt_pg.digest(effect_attempt_pg.AUTHORIZATION_SCHEMA, attempt["authorization"])
    previous = None
    for index in range(3):
        event = content(packet, "attempt_event", index)
        event.update(authorization_digest=attempt["authorization_digest"], previous_event_digest=previous)
        redigest(event)
        previous = event["event_digest"]


def redigest(event):
    event["event_digest"] = effect_attempt_pg.digest(
        effect_attempt_pg.EVENT_SCHEMA, {name: value for name, value in event.items() if name != "event_digest"})


def rechain(packet, **changes):
    event = content(packet, "attempt_event", 2)
    event.update(changes)
    redigest(event)


OTHER = "e" * 64
BROKEN = {
    "report-not-named": (lambda p: content(p, "decision").update(evidence_digests=[OTHER]), "report", "does not name"),
    "event-kind": (lambda p: content(p, "event")["payload"].update(kind="reject"), "event", "differs from the Decision"),
    "event-release": (lambda p: content(p, "event")["payload"].update(release_digest=OTHER), "event", "differs from the Decision"),
    "receipt-report": (lambda p: content(p, "review_receipt").update(payload_digest=OTHER), "review_receipt", "report or Decision"),
    "receipt-decision": (lambda p: content(p, "review_receipt").update(release_digest=OTHER), "review_receipt", "report or Decision"),
    "intent": (lambda p: content(p, "effect_intent").update(title="other"), "effect_intent", "recorded intent digest"),
    "protected-digest": (lambda p: content(p, "protected_receipt")["receipt"].update(note=1), "protected_receipt", "recorded receipt digest"),
    "protected-artifact": (lambda p: rebind(p, lambda r: r["artifact"].update(digest="sha256:" + OTHER)), "protected_receipt", "does not verify"),
    "protected-no-artifact": (lambda p: rebind(p, lambda r: r.update(artifact=None)), "protected_receipt", "does not verify"),
    "protected-intent": (lambda p: rebind(p, lambda r: r.update(canonical_intent_digest=OTHER)), "protected_receipt", "does not verify"),
    "protected-release": (lambda p: rebind(p, lambda r: r.update(release_digest=OTHER)), "protected_receipt", "does not verify"),
    "protected-binding": (lambda p: content(p, "effect_intent")["acceptance"]["verification"].update(entry_digest=OTHER), "protected_receipt", "does not verify"),
    "protected-unbound": (lambda p: content(p, "effect_intent").update(acceptance=None), "protected_receipt", "does not verify"),
    "protected-unverified": (lambda p: content(p, "effect_intent").update(acceptance={}), "protected_receipt", "does not verify"),
    "entry-digest": (lambda p: content(p, "evidence", 1).update(digest="sha256:" + OTHER), "protected_receipt", "differs from its run evidence"),
    "entry-rebound": (lambda p: (content(p, "evidence", 1).update(digest="sha256:" + OTHER), content(p, "protected_receipt").update(
        entry_digest=pg.evidence_entry_digest(content(p, "evidence", 1)))), "protected_receipt", "differs from its run evidence"),
    "entry-content": (lambda p: content(p, "evidence", 1).update(chain_prev_digest="sha256:" + OTHER), "protected_receipt", "differs from its run evidence"),
    "evidence-chain": (lambda p: content(p, "evidence").update(digest="sha256:" + OTHER), "evidence", "does not follow"),
    "authorization": (lambda p: content(p, "effect_attempt")["authorization"].update(note=1), "effect_attempt", "recorded authorization digest"),
    "attempt-intent": (lambda p: reauthorize(p, canonical_intent_digest=OTHER), "effect_attempt", "different intent"),
    "attempt-release": (lambda p: reauthorize(p, release_digest=OTHER), "effect_attempt", "different intent"),
    "history-content": (lambda p: content(p, "attempt_event", 2).update(payload={"x": 1}), "attempt_event", "event chain"),
    "history-order": (lambda p: rechain(p, previous_event_digest=OTHER), "attempt_event", "event chain"),
    "history-authorization": (lambda p: rechain(p, authorization_digest=OTHER), "attempt_event", "event chain"),
}


@pytest.mark.parametrize("name", BROKEN)
def test_each_owner_binding_is_checked_alone(name):
    change, kind, message = BROKEN[name]
    packet = build(chain())
    change(packet)
    problems = packets.inspect(reseal(packet))["integrity"]["problems"]
    assert any(problem.startswith(f"{kind}:") and message in problem for problem in problems), problems


def test_a_note_that_quotes_another_decision_kind_is_not_a_decision_record():
    packet = build(chain())
    content(packet, "event").update(event_type="finding", payload={"decision_id": 5, "kind": "reject"})
    assert packets.inspect(reseal(packet))["integrity"]["problems"] == []


# -- what inspect concludes and prints ------------------------------------------------

def test_the_terminal_decision_alone_decides_what_is_accepted():
    packet = store_packet()
    decision = content(packet, "decision")
    digest = "sha256:" + decision["evidence_digests"][0]
    beside = deepcopy(next(row for row in packet["records"] if row["type"] == "decision"))
    beside["content"].update(id=4, evidence_digests=[OTHER])
    packet["records"].insert([row["type"] for row in packet["records"]].index("decision"), {**beside, "key": "decision:4"})
    report = packets.inspect(reseal(packet), artifact_sha256="sha256:" + OTHER)
    assert report["artifact"]["named_by_accept_decisions"] == []
    assert packets.inspect(packet, artifact_sha256=digest)["artifact"]["named_by_accept_decisions"] == ["decision:5"]
    rejected = store_packet()
    content(rejected, "decision").update(kind="reject")
    content(rejected, "event")["payload"].update(kind="reject")
    content(rejected, "item").update(resolution="rejected")
    report = packets.inspect(reseal(rejected), artifact_sha256=digest)
    assert report["integrity"]["self_consistent"] and report["artifact"]["named_by_accept_decisions"] == []


def test_the_accepted_request_is_the_one_the_terminal_decision_binds():
    rows = chain()
    item, first = rows[0][1], rows[1][1]
    empty = hashlib.sha256(b"").hexdigest()
    revision = f"item:{UUID}@description:v1@sha256:{empty}@revise:1"
    later = {**first, "id": 2, "item_revision": revision,
             "release_digest": releases.release_digest(UUID, revision, first["acceptance_contract"], [])}
    item["description"] = None
    assert packets.inspect(build([*rows, ("release", later)]))["accepted_request"] == "changed-since-acceptance"
    for kind, row in rows:
        if kind in ("decision", "event") and "release_digest" in (row if kind == "decision" else str(row["payload"])):
            if kind == "decision":
                row["release_digest"] = later["release_digest"]
            else:
                row["payload"] = {"kind": "accept", "decision_id": 5, "release_digest": later["release_digest"]}
    assert packets.inspect(build([*rows, ("release", later)]))["accepted_request"] == "unchanged"


def test_a_changed_envelope_or_subject_is_detected():
    packet = store_packet()
    packet["packaged_at"] = "2026-10-19T12:00:00Z"
    report = packets.inspect(packet)
    assert report["integrity"]["problems"] == [] and not report["integrity"]["self_consistent"]
    for field, value in (("item_id", 8), ("aggregate_uuid", "other")):
        packet = store_packet()
        packet["subject"][field] = value
        assert packets.inspect(reseal(packet))["integrity"]["problems"] == ["the packet subject is not its work item"]
    with pytest.raises(PacketError, match="expected SHA256"):
        packets.inspect(store_packet(), expected_sha256="abc")


@pytest.mark.parametrize("payload,message", [
    ([], "exactly packet_sha256"), (["packet_sha256", "packet"], "exactly packet_sha256"), ({"packet_sha256": 1, "packet": 1, "note": 1}, "exactly packet_sha256"),
    ("[]", "exactly packet_sha256"), ("{", "invalid UTF-8 JSON"),
])
def test_a_retained_payload_of_another_shape_is_refused(payload, message):
    with pytest.raises(PacketError, match=message):
        packets.retained(payload)


def test_a_retained_packet_names_what_does_not_match():
    packet = store_packet()
    good = {"packet_sha256": packet["packet_sha256"], "packet": packet}
    assert packets.retained(good) == packets.retained(json.dumps(good)) == packet
    with pytest.raises(PacketError, match="verify: the recorded packet digest does not match$"):
        packets.retained({**good, "packet_sha256": "sha256:" + OTHER})
    changed = {**packet, "packaged_at": "2026-10-19T12:00:00Z"}
    computed = packets.inspect(changed)["integrity"]["computed_sha256"]
    with pytest.raises(PacketError, match="verify: the packet digest does not match$"):
        packets.retained({"packet_sha256": computed, "packet": changed})
    changed = store_packet()
    content(changed, "item")["title"] = "other"
    with pytest.raises(PacketError, match=r"verify: record \d+ \(item\): content does not have the recorded digest"):
        packets.retained({"packet_sha256": changed["packet_sha256"], "packet": changed})


def test_the_text_report_says_what_is_absent_and_escapes_what_it_quotes():
    rows = [row for row in chain() if row[0] in ("item", "release", "dependency", "decision")]
    rows[0][1].update(title="Tärkeä\x1b[2J", description="Do it", assignee=None)
    source = {**STORE, "blockers_elsewhere": 2}
    packet = packets.create("demo", rows, packets._STORE_CARRIED, source, packaged_at=AT)
    digest = "sha256:" + content(packet, "decision")["evidence_digests"][0]
    lines = packets.render(packets.inspect(packet, artifact_sha256=digest)).splitlines()
    release = content(packet, "release")["release_digest"]
    head = lines.index("Records:")
    assert lines[:head] == [
        "RESULT PACKET: demo#7", "Self-consistent: True", "Expected digest (caller-supplied): unavailable",
        f"Computed packet digest: {packet['packet_sha256']}", "Source: store, one-snapshot; authenticity unverified",
        f"Record set: {packet['source']['records_sha256']}", "Accepted request text: unchanged",
        f"Supplied artifact {digest}: named by decision:5", "Joins: unknown (5 present, 0 missing, 3 unknown)",
        f"  UNKNOWN decision-evidence: decision:5 -> {digest} (class-not-carried)",
        "  UNKNOWN decision-review-receipt: decision:5 -> review_receipt:5 (class-not-carried)",
        "  UNKNOWN release-effect-intent: decision:5 -> nothing declared (required-effect-record-not-supplied)",
        "Declared blockers: #2 done/accepted", "Blockers in other repositories: 2, not listed here", "Coverage:",
        "  request: present, 3 record(s)",
        "  attempt: missing, 0 record(s); not carried by this source: effect_attempt".replace("missing", "unknown"),
        "  artifact: unknown, 0 record(s); not carried by this source: report, effect_intent",
        "  receipt: unknown, 0 record(s); not carried by this source: review_receipt, protected_receipt",
        "  observation: unknown, 0 record(s); not carried by this source: evidence, attempt_event",
        "  decision: present, 1 record(s)", "  reference: missing, 0 record(s)",
    ]
    text = "\n".join(lines[head:])
    assert [line.split()[0] for line in lines[head + 1:head + 5]] == [
        "decision:5", "dependency:6", "item:7", f"release:{release}"]
    assert "excerpt" not in text and "\\u001b[2J" in text and "\x1b" not in text and "[owner-decision]" in text
    assert lines[-1] == "authorizes_action: false" and lines[-1 - len(packets.LIMITATIONS):-1] == packets.LIMITATIONS
    content(packet, "item")["title"] = "x" * 700
    packet["source"]["blockers_elsewhere"] = None
    text = packets.render(packets.inspect(reseal(packet)))
    assert "x" * 300 in text and "x" * 700 not in text and "... [excerpt; complete value in JSON]" in text
    assert "Blockers in other repositories: unknown" in text
    packet["subject"]["repo_id"] = "demo\n\x1b[2JSelf-consistent: True"
    text = packets.render(packets.inspect(reseal(packet)))
    assert text.startswith("RESULT PACKET: demo\\n\\u001b[2JSelf-consistent: True#7\n")
    open_blocker = edit("dependency", blocker_status="active", blocker_resolution=None)
    assert "Declared blockers: #2 active\n" in packets.render(packets.inspect(build(open_blocker)))
    none = packets.render(packets.inspect(store_packet([row for row in chain() if row[0] in ("item", "release", "decision")])))
    assert "Declared blockers: none recorded\n" in none and "other repositories" not in none


# -- sources: archive and effect files --------------------------------------------------

def archive():
    """The synthetic chain as a customer work archive, beside another item's rows."""
    rows = {}
    for kind, row in chain():
        rows.setdefault(kind, []).append(row)
    item = {**rows["item"][0], "sprint_id": 1, "track_id": 1}
    other = {**item, "id": 2, "title": "First", "aggregate_uuid": "2" + UUID[1:], "status": "pending", "resolution": None,
             "terminal_decision_id": None}
    contract = {}
    revision = f"item:{other['aggregate_uuid']}@description:v0@sha256:{'0' * 64}@revise:0"
    foreign = {**rows["release"][0], "id": 2, "work_item_id": 2, "item_revision": revision, "acceptance_contract": contract,
               "release_digest": releases.release_digest(other["aggregate_uuid"], revision, contract, [])}
    return {
        "schema_version": work_archive.SCHEMA_VERSION, "workspace_id": "ws", "repo_id": "demo", "observed_at": AT,
        "sprints": [{"id": 1}], "tracks": [{"id": 1, "sprint_id": 1}], "items": [other, item, {**other, "id": 3, "aggregate_uuid": "3" + UUID[1:]}],
        "dependencies": [{"id": 6, "item_id": 2, "blocked_item_id": 7, "created_at": AT}],
        "references": [*rows["reference"], {**rows["reference"][0], "id": 9, "work_item_id": 2}],
        "releases": [*rows["release"], foreign],
        "release_commits": [*rows["release_commit"],
                            {**rows["release_commit"][0], "id": 2, "release_digest": foreign["release_digest"]}],
        "decisions": [{**rows["decision"][0], "sprint_id": None}], "reports": rows["report"],
        "acceptance_receipts": rows["review_receipt"],
    }


@pytest.mark.parametrize("wrap", [lambda value: value, lambda value: {"history": {"source_archive": value}}])
def test_an_archive_gives_one_items_records_from_file(wrap, runner, conn, tmp_path):
    source, output = tmp_path / "archive.json", tmp_path / "out.json"
    source.write_text(json.dumps(wrap(archive())))
    run(runner, "result", "packet", "export", "--item-id", "demo#7", "--archive", source, "--output", output)
    packet = json.loads(output.read_text())
    assert [row["key"].split(":")[0] for row in packet["records"]] == [
        "decision", "dependency", "item", "reference", "release", "release_commit", "report", "review_receipt"]
    assert content(packet, "dependency") == {
        "id": 6, "item_id": 2, "blocked_item_id": 7, "blocker_title": "First", "blocker_status": "pending",
        "blocker_resolution": None, "created_at": AT}
    assert packet["subject"] == {"repo_id": "demo", "item_id": 7, "aggregate_uuid": UUID}
    assert packet["source"]["blockers_elsewhere"] == 0 and packet["closure"]["missing"] == 0
    assert packets.inspect(packet)["integrity"]["problems"] == []
    run(runner, "result", "packet", "export", "--item-id", "7", "--archive", source, "--output", tmp_path / "again.json")
    run(runner, "result", "packet", "export", "--item-id", "3", "--archive", source, "--output", tmp_path / "bare.json")
    assert [row["key"] for row in json.loads((tmp_path / "bare.json").read_text())["records"]] == ["item:3"]
    source.write_text(json.dumps(wrap({**archive(), work_archive.OMITTED: 1})))
    run(runner, "result", "packet", "export", "--item-id", "7", "--archive", source, "--output", tmp_path / "more.json")
    assert json.loads((tmp_path / "more.json").read_text())["source"]["blockers_elsewhere"] is None


@pytest.mark.parametrize("change,item,message", [
    (lambda a: a, "other#7", "different repository"), (lambda a: a, "8", "is not in the archive"),
    (lambda a: a.pop("repo_id"), "7", "is required"), (lambda a: a["reports"][0].update(summary="x"), "7", "digest"),
    (lambda a: a["decisions"][0].update(evidence_digests=7), "7", "Error"), (lambda a: a.update(items=[[]]), "7", "Error"),
    (lambda a: a["release_commits"][0].update(commit_sha=[]), "7", "Error"),
    (lambda a: a["releases"][0].pop("release_digest"), "7", "Error"),
    (lambda a: a["dependencies"][0].update(blocked_item_id=[]), "7", "Error"),
    (lambda a: a["acceptance_receipts"][0].pop("payload_digest"), "7", "Error"),
    (lambda a: a["items"][0].pop("title"), "7", "Error"),
])
def test_an_archive_that_does_not_fit_is_refused(change, item, message, runner, conn, tmp_path):
    source, output, value = tmp_path / "archive.json", tmp_path / "out.json", archive()
    change(value)
    source.write_text(json.dumps(value))
    result = runner.invoke(cli, ["result", "packet", "export", "--item-id", item, "--archive", str(source), "--output", str(output)])
    assert result.exit_code == 1 and result.output.startswith("Error: ") and message in result.output
    assert isinstance(result.exception, SystemExit) and not output.exists()


def effect_reads():
    rows = {}
    for kind, row in chain():
        rows.setdefault(kind, []).append(row)
    return {
        "intent": {"repo_id": "demo", "intent": rows["effect_intent"][0]},
        "attempt": {"repo_id": "demo", **rows["effect_attempt"][0], "events": rows["attempt_event"]},
        "evidence": {"repo_id": "demo", "run_id": RUN, "item": {k: v for k, v in rows["evidence"][1].items() if k != "run_id"}},
    }


def test_effect_reads_add_their_records_and_become_supplied_only(monkeypatch):
    # The owner response schemas are checked with real reads in tests/pg/test_accepted_result.py.
    monkeypatch.setattr("jsonschema.Draft202012Validator.validate", lambda *_: None)
    rows = [row for row in chain() if row[0] in ("item", "release", "decision")]
    packet = packets.create("demo", rows, packets._STORE_CARRIED, STORE, effects=effect_reads().values())
    kinds = [row["type"] for row in packet["records"]]
    assert {kind: kinds.count(kind) for kind in packets._EFFECT_TYPES} == {
        "effect_attempt": 1, "effect_intent": 1, "protected_receipt": 1, "evidence": 1, "attempt_event": 3}
    assert {packet["source"]["carried"][kind] for kind in packets._EFFECT_TYPES} == {"supplied-only"}
    assert packet["source"]["carried"]["report"] == "not-carried"
    assert packets.inspect(packet)["integrity"]["problems"] == []
    for read in ({**effect_reads()["intent"], "repo_id": "other"}, [], 7, {}, {"repo_id": "demo"}):
        with pytest.raises(PacketError):
            packets.create("demo", rows, packets._STORE_CARRIED, STORE, effects=[read])
    unbound = effect_reads()["intent"]
    unbound["intent"]["acceptance"] = None
    assert [kind for kind, _ in packets.read_effect(unbound, "demo")] == ["effect_intent"]
    assert packets.read_effect({"repo_id": "demo", "run_id": RUN, "item": None}, "demo") == []


@pytest.mark.parametrize("raw", ["[]", "7", "{}", '{"repo_id": "demo", "intent": {}}', '{"repo_id": "demo", "item": 7}'])
def test_an_effect_file_of_another_shape_is_a_clean_refusal(raw, runner, accepted_item, tmp_path):
    source, output = tmp_path / "effect.json", tmp_path / "out.json"
    source.write_text(raw)
    result = runner.invoke(cli, ["result", "packet", "export", "--item-id", str(accepted_item), "--effect", str(source),
                                 "--output", str(output)])
    assert result.exit_code == 1 and result.output.startswith("Error: ") and isinstance(result.exception, SystemExit)
    expected = "does not match the work." if "repo_id" in raw else "supported owner reads are"
    assert expected in result.output and not output.exists()


# -- the command line -------------------------------------------------------------------

def test_export_reads_one_snapshot_and_leaves_nothing_behind(runner, accepted_item, conn, tmp_path, monkeypatch):
    folder = tmp_path / "out"
    folder.mkdir()
    read, seen, left = packets.read_store, [], []

    def spy(backend, store, item):
        assert store.in_transaction
        result = read(backend, store, item)
        seen.append(store)
        return result

    create = packets.create
    monkeypatch.setattr(packets, "create", lambda *args, **values: (
        left.append(seen[-1].in_transaction), create(*args, **values))[1])
    monkeypatch.setattr(packets, "read_store", spy)
    args = ("result", "packet", "export", "--item-id", accepted_item, "--output", folder / "packet.json")
    run(runner, *args)
    assert left == [False]
    before = (folder / "packet.json").read_bytes()
    refused = run(runner, *args, code=1)
    assert "could not be written" in refused and str(folder) not in refused
    assert [path.name for path in folder.iterdir()] == ["packet.json"] and (folder / "packet.json").read_bytes() == before


def test_a_release_commit_travels_with_its_release(runner, accepted_item, conn, tmp_path):
    release = db.list_releases(conn, accepted_item)[0]["release_digest"]
    conn.execute("INSERT INTO release_commit (release_digest, commit_sha) VALUES (?, ?)", (release, "b" * 40))
    conn.commit()
    path = tmp_path / "packet.json"
    run(runner, "result", "packet", "export", "--item-id", accepted_item, "--output", path)
    packet = json.loads(path.read_text())
    assert content(packet, "release_commit")["commit_sha"] == "b" * 40
    assert packet["source"]["blockers_elsewhere"] == 0


@pytest.mark.parametrize("args,message", [
    (["--item-id", "1"], "--output"), (["--output", "x"], "--item-id"),
    (["--item-id", "1", "--output", "x", "--imported", "--archive", "FILE"], "takes no other source"),
    (["--item-id", "1", "--output", "x", "--imported", "--effect", "FILE"], "takes no other source"),
])
def test_export_usage_errors(args, message, runner, accepted_item, tmp_path):
    (tmp_path / "file.json").write_text("{}")
    args = [str(tmp_path / {"x": "out.json", "FILE": "file.json"}[arg]) if arg in ("x", "FILE") else arg for arg in args]
    result = runner.invoke(cli, ["result", "packet", "export", *args])
    assert result.exit_code == 2 and message in result.output and not (tmp_path / "out.json").exists()


@pytest.mark.parametrize("option", ["--archive", "--effect"])
def test_a_file_that_cannot_be_opened_is_not_named(option, runner, accepted_item, tmp_path):
    result = runner.invoke(cli, ["result", "packet", "export", "--item-id", str(accepted_item), option, "/hunter2/x",
                                 "--output", str(tmp_path / "x.json")])
    assert result.exit_code == 2 and "could not be opened" in result.output and "hunter2" not in result.output
    assert "hunter2" not in run(runner, "result", "packet", "inspect", "/hunter2/x", code=2)


def test_an_item_reference_selects_the_repository(runner, accepted_item, tmp_path):
    result = runner.invoke(cli, ["--repo-id", "hunter2", "result", "packet", "export", "--item-id", f"demo#{accepted_item}",
                                 "--output", str(tmp_path / "x.json")])
    assert result.exit_code == 1 and "name different repositories" in result.output and "hunter2" not in result.output


@pytest.mark.parametrize("scope,item,repo", [((), "{}", "demo"), (("--repo-id", "demo"), "{}", "demo"),
                                             (("--repo-id", "demo"), "demo#{}", "demo"), ((), "demo#{}", "demo")])
def test_an_export_names_the_selected_repository(scope, item, repo, runner, accepted_item, tmp_path, monkeypatch):
    (tmp_path / "demo").mkdir()
    monkeypatch.chdir(tmp_path / "demo")
    path = tmp_path / "x.json"
    run(runner, *scope, "result", "packet", "export", "--item-id", item.format(accepted_item), "--output", path)
    assert json.loads(path.read_text())["subject"]["repo_id"] == repo


def test_an_export_outside_any_repository_is_called_local(runner, accepted_item, tmp_path, monkeypatch):
    monkeypatch.chdir("/")
    run(runner, "result", "packet", "export", "--item-id", accepted_item, "--output", tmp_path / "x.json")
    assert json.loads((tmp_path / "x.json").read_text())["subject"]["repo_id"] == "local"


@pytest.mark.parametrize("item", ["postgresql://user:hunter2@host/db", "hunter2", "999"])
def test_an_item_that_is_not_there_is_refused_without_repeating_the_value(item, runner, accepted_item, tmp_path):
    result = runner.invoke(cli, ["result", "packet", "export", "--item-id", item, "--output", str(tmp_path / "x.json")])
    assert result.exit_code == 1 and result.output.startswith("Error: ") and isinstance(result.exception, SystemExit)
    assert "hunter2" not in result.output


def test_inspect_options_and_formats(runner, accepted_item, tmp_path):
    path, other = tmp_path / "packet.json", tmp_path / "other.json"
    run(runner, "result", "packet", "export", "--item-id", accepted_item, "--output", path)
    report = json.loads(run(runner, "result", "packet", "inspect", path, "--format", "json"))
    assert report["schema"] == "sprintctl-accepted-result-inspection/v1" and "artifact" not in report
    assert run(runner, "result", "packet", "inspect", path).startswith("RESULT PACKET")
    text = run(runner, "result", "packet", "inspect", path, "--artifact", path, code=1)
    assert f"Supplied artifact sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}: NOT named" in text
    closed = packets.create("demo", [("item", {**chain()[0][1], "status": "active", "resolution": None,
                                              "terminal_decision_id": None})], packets._STORE_CARRIED, STORE)
    other.write_bytes(canonical(closed))
    run(runner, "result", "packet", "inspect", other, "--require-closed")
    changed = {**closed, "packaged_at": AT}
    other.write_bytes(canonical(changed))
    assert "Self-consistent: False" in run(runner, "result", "packet", "inspect", other, code=1)
    for raw in ("[]", "{}", '{"schema": "other"}'):
        other.write_text(raw)
        for extra in ((), ("--artifact", path), ("--require-closed",)):
            refused = run(runner, "result", "packet", "inspect", other, *extra, code=1)
            assert refused.startswith("Error: ") and ("need a packet made by" in refused) is bool(extra)


# -- one all-or-nothing write -------------------------------------------------------------

def test_one_transaction_commits_or_rolls_back_as_a_whole(tmp_path):
    path = tmp_path / "one.db"
    conn, second = db.get_connection(path), db.get_connection(path)
    db.init_db(conn)
    second.execute("PRAGMA busy_timeout = 0")
    with pytest.raises(RuntimeError):
        with db.one_transaction(conn) as writer:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                second.execute("BEGIN IMMEDIATE")
            db.create_sprint(writer, "S")
            assert conn.in_transaction
            raise RuntimeError
    assert not conn.in_transaction and db.list_sprints(second) == []
    with db.one_transaction(conn) as writer:
        db.create_sprint(writer, "S")
        assert db.list_sprints(second) == []
    assert len(db.list_sprints(second)) == 1
    conn.execute("UPDATE sprint SET name = 'caller'")
    with pytest.raises(ValueError, match="idle"):
        with db.one_transaction(conn):
            pass
    assert conn.in_transaction


@pytest.mark.parametrize("raw", [b"\xff", b"{", b"", b"[" * 100_000, None])
def test_an_unreadable_import_file_is_refused_without_repeating_its_name(raw, runner, conn, tmp_path):
    path = tmp_path / "secret-name.json"
    if raw is not None:
        path.write_bytes(raw)
    result = runner.invoke(cli, ["import", "--file", str(path)])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
    assert "Failed to read the import file: " + ("No such file" if raw is None else "it is not UTF-8 JSON") in result.stderr and "secret-name" not in result.output


@pytest.mark.parametrize("raw", ["[]", "7", '{"sprint": 7}', "{}"])
def test_a_file_that_is_not_a_sprint_export_is_refused(raw, runner, conn, tmp_path):
    path = tmp_path / "x.json"
    path.write_text(raw)
    assert "not a sprint export" in run(runner, "import", "--file", path, code=1)


@pytest.mark.parametrize("change,message", [
    (lambda e: e["tracks"].clear(), "items record 1 names a track that is not in the file"), (lambda e: e.update(items=[7]), "list of records"),
    (lambda e: e.update(events=7), "list of records"), (lambda e: e["events"][0].update(id="1"), "integer id"),
    (lambda e: e["sprint"].pop("name"), "the sprint has no 'name' field"),
    (lambda e: e["events"][0].update(event_type="item-edited-imported"), "events record 1 has an unsupported value"),
    (lambda e: e["result_packets"].update({"9": {}}), "not in the file"),
    (lambda e: e["result_packet_omissions"].update({"9": "x"}), "not in the file"),
    (lambda e: e["result_packets"].clear(), "result packet is missing"),
])
def test_an_import_refusal_says_why(change, message, runner, envelope, tmp_path):
    change(envelope)
    output = refused(runner, tmp_path, envelope)
    assert message in output and output.count("no 'name' field") == output.count(" field")


def test_an_import_reports_what_it_kept(runner, envelope, tmp_path):
    path = tmp_path / "ok.json"
    path.write_text(json.dumps(envelope))
    text = run(runner, "import", "--file", path)
    assert f"({len(envelope['items'])} items, {len(envelope['events'])} events)" in text
    assert "Retained 1 reserved typed event(s)" in text and "without its result packet" not in text


def test_a_plain_import_reports_no_retained_history(runner, conn, sprint, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    track = db.get_or_create_track(conn, sprint, "main")
    item = db.create_work_item(conn, sprint, track, "Plain")
    first = db.reserve(conn, item, session_id="s1", actor="worker", role="execution")
    db.release_reservation(conn, first["id"], actor="worker")
    assert run(runner, "export", "--sprint-id", sprint) == f"Exported sprint #{sprint} to sprint-{sprint}.json\n"
    written = json.loads((tmp_path / f"sprint-{sprint}.json").read_text())
    assert len(written["reservations"]) == 1 and written["refs"] == {}
    written["events"], written["result_packets"] = [], {}
    # Rows of an item that is not in the file have no copy to belong to.
    written["refs"] = {"99": [{"ref_type": "pr", "url": "https://example.invalid/1"}]}
    written["reservations"].append({**written["reservations"][0], "work_item_id": 99})
    written["claim_history"] = [{"id": 1, "work_item_id": 99}]
    (tmp_path / "plain.json").write_text(json.dumps(written))
    assert "Retained" not in run(runner, "import", "--file", tmp_path / "plain.json")
    assert conn.execute("SELECT count(*) FROM claim_history").fetchone()[0] == 0
    assert run(runner, "export", "--sprint-id", 999, code=1) == "Sprint #999 not found.\n"


def test_the_sprint_export_names_its_repository(runner, conn, sprint, accepted_item, tmp_path, monkeypatch):
    monkeypatch.chdir("/")
    run(runner, "export", "--sprint-id", sprint, "--output", tmp_path / "x.json")
    packet = json.loads((tmp_path / "x.json").read_text())["result_packets"][str(accepted_item)]
    assert packet["subject"]["repo_id"] == "local"


def test_an_event_type_the_generic_writer_refuses_is_refused_before_the_write(runner, envelope, tmp_path):
    envelope["events"][0]["event_type"] = "work.parked"
    envelope["events"][0]["payload"] = "[]"
    assert "events record 1 has an unsupported value" in refused(runner, tmp_path, envelope)
    envelope["events"][0]["payload"] = "{}"
    assert "nothing was written" not in refused(runner, tmp_path, envelope)  # refused before the write began


def test_an_import_keeps_status_and_time(runner, conn, sprint, tmp_path):
    track = db.get_or_create_track(conn, sprint, "main")
    names = {db.create_work_item(conn, sprint, track, name): name for name in ("pending", "active", "done")}
    path = tmp_path / "x.json"
    run(runner, "export", "--sprint-id", sprint, "--output", path)
    written = json.loads(path.read_text())
    for row in written["items"]:
        row.update(status=names[row["id"]], updated_at="2025-01-02T03:04:05Z")
    path.write_text(json.dumps(written))
    run(runner, "import", "--file", path)
    copies = {row["title"]: row for row in db.list_work_items(conn, sprint_id=sprint + 1)}
    assert {name: row["status"] for name, row in copies.items()} == {name: name for name in names.values()}
    assert {name: (row["legacy"], row["updated_at"] == "2025-01-02T03:04:05Z") for name, row in copies.items()} == {
        "pending": (0, False), "active": (0, True), "done": (1, True)}


def test_a_claim_of_an_older_export_may_lack_a_column(runner, conn, sprint, tmp_path):
    track = db.get_or_create_track(conn, sprint, "main")
    seed_legacy_claim(conn, db.create_work_item(conn, sprint, track, "Plain"))
    path = tmp_path / "x.json"
    run(runner, "export", "--sprint-id", sprint, "--output", path)
    written = json.loads(path.read_text())
    del written["claim_history"][0]["claim_type"]
    path.write_text(json.dumps(written))
    run(runner, "import", "--file", path)
    assert [row["claim_type"] for row in conn.execute("SELECT claim_type FROM claim_history ORDER BY rowid")] == ["execute", None]


def test_an_edit_of_the_source_item_is_history_on_the_copy(runner, conn, sprint, tmp_path):
    item = db.create_work_item(conn, sprint, db.get_or_create_track(conn, sprint, "main"), "Plain")
    run(runner, "item", "edit", "--id", item, "--description", "Exact", "--actor", "a")
    path = tmp_path / "x.json"
    run(runner, "export", "--sprint-id", sprint, "--output", path)
    assert "Retained 1 reserved" in run(runner, "import", "--file", path)
    assert [row["event_type"] for row in db.list_events(conn, sprint + 1)].count("item-edited-imported") == 1


def test_an_import_does_not_repeat_the_database_error(runner, envelope, tmp_path):
    envelope["items"][0]["title"] = {"password": "hunter2"}
    output = refused(runner, tmp_path, envelope)
    assert "nothing was written: the local database refused items record 1 (" in output and "hunter2" not in output


# -- review of f9ccf04: private fields, refusal text, coverage ------------------------------

PLAIN = {
    **{name: name for name in ("idempotency_key", "correlation_ref", "correlation_id", "instance_id", "hostname",
                               "worktree", "worktree_host", "git_worktree", "pid", "claim_token")},
    **dict.fromkeys(["Claim_Token", "CLAIM-TOKEN", "claimToken", "claimtoken", "claim token"], "claim_token"),
    **dict.fromkeys(["hostName", "host_name", "HOSTNAME"], "hostname"), "worktreehost": "worktree_host",
    **dict.fromkeys(["sessionId", "sessionid", "sessionID", "session", "SESSION", "hunter2_session", "hunter2sessionid",
                     "ownerSession", "OWNERSession", "OWNERSESSIONID", "session_ids", "super_session_id", "my_sessionid",
                     "jobsessionid", "JOBSESSIONID", "jobsession_id", "usersession", "session_uuid"], "session_id"),
}
PRIVATE_NAMES = list(PLAIN)
NOT_PRIVATE = dict.fromkeys(["possession", "possession_id", "supersession_id", "supersessionId", "possessionid", "obsession_id", "item_possession_id",
                             "itemPossessionId", "repossession", "host"], 1)


@pytest.mark.parametrize("name", PRIVATE_NAMES)
@pytest.mark.parametrize("kind,field", [("evidence", "provenance"), ("report", "payload"), ("release", "acceptance_contract")])
def test_a_private_field_in_digested_content_is_refused(kind, field, name):
    rows = chain()
    next(row for found, row in rows if found == kind)[field] = {"steps": [{name: "hunter2"}]}
    with pytest.raises(PacketError, match=f"^{kind} record 1 .*{field} \\({PLAIN[name]}\\)$") as refusal:
        build(rows)
    assert "hunter2" not in str(refusal.value)


@pytest.mark.parametrize("name", PRIVATE_NAMES)
def test_a_foreign_packet_with_a_private_field_is_refused(name):
    packet = build(chain())
    content(packet, "evidence")["provenance"] = {name: "hunter2"}
    with pytest.raises(PacketError, match=r"^packet record \d+ \(evidence\) .*provenance") as refusal:
        packets.inspect(reseal(packet))
    assert "hunter2" not in str(refusal.value)


@pytest.mark.parametrize("name", PRIVATE_NAMES)
def test_an_event_loses_a_private_field(name):
    rows = chain()
    next(row for kind, row in rows if kind == "event")["payload"] = {name: "x", **NOT_PRIVATE}
    held = record(build(rows), "event:10")
    assert held["content"]["payload"] == NOT_PRIVATE and held["removed"] == [f"payload.{name}"]


def test_an_import_failure_repeats_no_exception_text():
    from sprintctl.commands import transfer
    with pytest.raises(transfer._Refused) as refusal, transfer._reading("items record 1"):
        int("hunter2")
    assert str(refusal.value) == "items record 1 has an unsupported value"


def test_an_event_loses_a_private_field_in_any_spelling():
    rows = chain()
    next(row for kind, row in rows if kind == "event")["payload"] = {"claimToken": "x", "CLAIM_TOKEN": "x", "kept": 1}
    held = record(build(rows), "event:10")
    assert held["content"]["payload"] == {"kept": 1} and held["removed"] == ["payload.CLAIM_TOKEN", "payload.claimToken"]


BAD = "hunter2\x1b[2J"


@pytest.mark.parametrize("change", [
    lambda p: content(p, "item").update({BAD: 1}), lambda p: p["records"][0].update(key=BAD),
    lambda p: content(p, "report").update(report_id=BAD, note=1), lambda p: content(p, "report").update(report_id=BAD, payload={"pid": 1}),
    lambda p: content(p, "report").update(report_id=BAD, payload={"nested": {BAD: {"hostname": "x"}}}),
    lambda p: content(p, "evidence")["provenance"].update({BAD: "ghp_" + "a" * 36}),
    lambda p: p["records"][0].update(removed=[BAD, BAD]), lambda p: p["records"].append({**p["records"][0], "key": BAD}),
    lambda p: p["source"].update(kind=BAD), lambda p: p["source"]["carried"].update(event=BAD), lambda p: p.update({BAD: 1}),
])
def test_an_inspect_refusal_repeats_nothing_from_the_packet(change, runner, tmp_path):
    packet, path = build(chain()), tmp_path / "packet.json"
    change(packet)
    path.write_bytes(canonical(packet))
    output = run(runner, "result", "packet", "inspect", path, code=1)
    assert output.startswith("Error: ") and "hunter2" not in output and "\x1b" not in output


def test_a_retained_packet_refusal_repeats_no_record_key():
    packet = build(chain())
    content(packet, "report")["report_id"] = BAD
    for row in packet["records"]:
        row["key"] = packets._key(row["type"], row["content"])
    packet["records"].sort(key=lambda row: row["key"])
    with pytest.raises(PacketError, match=r"record \d+ \(report\): content") as refusal:
        packets.retained({"packet_sha256": packet["packet_sha256"], "packet": packet})
    assert "hunter2" not in str(refusal.value)


@pytest.mark.parametrize("change,message", [
    (lambda e: next(iter(e["refs"].values()))[0].update(ref_type=BAD), "refs record 1 of entry 1 has an unsupported ref_type"),
    (lambda e: next(iter(e["refs"].values())).append(BAD), "refs record 2 of entry 1 has an unsupported value"),
    (lambda e: e.update(refs={**e["refs"], BAD: []}), "refs entry 2 is not filed under an item id"),
    (lambda e: e.update(refs=[BAD]), "refs must be an object"),
    (lambda e: next(iter(e["refs"].values()))[0].update(url=5), "refs record 1 of entry 1 has an unsupported value"),
    (lambda e: e.update(refs={"\u00b2": []}), "refs entry 1 is not filed under an item id"),
    (lambda e: e.update(refs={"1": {BAD: 1}}), "refs entry 1 must be a list"),
    (lambda e: e["items"][0].update(title=BAD, track_id=99), "items record 1 names a track"),
    (lambda e: e["items"][0].update(status=BAD), "items record 1"),
    (lambda e: e["sprint"].update(status=BAD), "refused the sprint"),
    (lambda e: e["tracks"][0].update(name=[BAD]), "tracks record 1"),
    (lambda e: e["events"][1].update(event_type="work-decision", payload=json.dumps({BAD: 1})), "events record 2"),
    (lambda e: e["events"][1].update(event_type=[BAD]), "events record 2"),
    (lambda e: e["events"][1].update(actor=[BAD]), "events record 2"),
    (lambda e: e["reservations"][0].update(state=BAD), "reservations record 1"),
    (lambda e: e.update(claim_history=[{"work_item_id": [BAD]}]), "claim_history record 1"),
    (lambda e: e.update(result_packets={BAD: {}}), "not in the file"),
])
def test_an_import_refusal_names_the_position_and_repeats_nothing(change, message, runner, envelope, tmp_path):
    change(envelope)
    output = refused(runner, tmp_path, envelope)
    assert message in output and "hunter2" not in output and "\x1b" not in output and "constraint" not in output


@pytest.mark.parametrize("change,message", [
    (lambda e: e["events"][0].update(work_item_id=1, actor=2 ** 70), "events record 1"),
    (lambda e: e["items"][0].update(assignee=2 ** 70), "items record 1"),
    (lambda e: e["sprint"].update(goal=2 ** 70), "the sprint"),
    (lambda e: e["tracks"][0].update(description=2 ** 70), "tracks record 1"),
    (lambda e: next(iter(e["refs"].values()))[0].update(label=2 ** 70), "refs record 1 of entry 1"),
    (lambda e: e["reservations"][0].update(correlation_ref=2 ** 70), "reservations record 1"),
    (lambda e: e.update(claim_history=[{"work_item_id": e["items"][0]["id"], "agent": 2 ** 70}]), "claim_history record 1"),
    (lambda e: e["events"][0].update(payload="[" * 200_000), "events record 1"),
    (lambda e: e["events"][0].update(payload='{"a":' * 200_000), "events record 1"),
])
def test_a_huge_integer_or_deep_nesting_is_a_clean_import_refusal(change, message, runner, envelope, tmp_path):
    change(envelope)
    assert message in refused(runner, tmp_path, envelope)


@pytest.mark.parametrize("key,value", [
    ("sprint", '{"name":' + "[" * 100_000 + "]" * 100_000 + "}"), ("items", "[" * 5_000 + "]" * 5_000)])
def test_a_deeply_nested_import_file_is_a_clean_refusal(key, value, runner, conn, tmp_path):
    path = tmp_path / "deep.json"
    path.write_text('{"sprint": {"name": "S"}, "' + key + '": ' + value + "}")
    result = runner.invoke(cli, ["import", "--file", str(path)])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)


def test_a_packet_of_a_copied_item_lists_the_packet_it_leaves_out(runner, envelope, tmp_path):
    path, own = tmp_path / "ok.json", tmp_path / "own.json"
    path.write_text(json.dumps(envelope))
    run(runner, "import", "--file", path)
    run(runner, "result", "packet", "export", "--item-id", 1, "--output", own)
    packet = json.loads(own.read_text())
    (held,) = [row for row in packet["records"] if row["content"].get("event_type") == packets.IMPORTED_EVENT_TYPE]
    (source,) = envelope["result_packets"].values()
    assert held["content"]["payload"] == {"packet_sha256": source["packet_sha256"]} and held["removed"] == ["payload.packet"]
    assert packet["source"]["carried"]["event"] == "complete" and packets.inspect(packet)["integrity"]["problems"] == []


def test_what_each_source_carries_is_fixed():
    everything = set(packets._TYPES)
    effects = {"effect_attempt", "effect_intent", "protected_receipt", "evidence", "attempt_event"}
    absent = {name: {kind for kind, claim in carried.items() if claim == "not-carried"} for name, carried in packets.SOURCES.items()
              if name != "everything"}  # a source of these tests only
    assert absent == {"store": effects | {"report", "review_receipt"}, "served-reads": effects | {"report", "review_receipt"},
                      "work-archive": effects | {"reservation", "event"}}
    assert {kind for kind, claim in packets.SOURCES["served-reads"].items() if claim == "referenced-only"} == {"release", "release_commit"}
    assert all(set(carried) == everything for carried in packets.SOURCES.values())


def test_a_class_an_archive_does_not_carry_is_unknown(runner, conn, tmp_path):
    source, output = tmp_path / "archive.json", tmp_path / "out.json"
    source.write_text(json.dumps(archive()))
    run(runner, "result", "packet", "export", "--item-id", "7", "--archive", source, "--output", output)
    packet = json.loads(output.read_text())
    assert (packet["coverage"]["attempt"], packet["coverage"]["observation"]) == (
        {"state": "unknown", "records": 0, "classes_not_carried": ["reservation", "effect_attempt"]},
        {"state": "unknown", "records": 0, "classes_not_carried": ["event", "evidence", "attempt_event"]})


SECRET = "ghp_" + "a" * 36


@pytest.mark.parametrize("change", [
    lambda p: p["source"].update(item_revision=SECRET), lambda p: p["source"].update(status_revision=SECRET),
    lambda p: p["source"].update(observed_at=SECRET), lambda p: p["subject"].update(repo_id=SECRET),
    lambda p: p["records"][0].update(removed=[SECRET]), lambda p: p["links"][0].update(to=SECRET),
    lambda p: p["coverage"].update(note=SECRET), lambda p: p["closure"].update(note=SECRET),
])
def test_a_credential_anywhere_in_a_packet_is_refused(change):
    packet = build(chain())
    change(packet)
    packet["packet_sha256"] = packets._digest({k: v for k, v in packet.items() if k != "packet_sha256"})
    with pytest.raises(PacketError, match="credential-shaped") as refusal:
        packets.inspect(packet)
    assert SECRET not in str(refusal.value)


def test_an_imported_export_says_when_older_packets_are_left_out(runner, envelope, tmp_path):
    (packet,) = envelope["result_packets"].values()
    event = {**imported_event(envelope, {"packet_sha256": packet["packet_sha256"], "packet": packet}),
             "work_item_id": envelope["items"][0]["id"]}
    path = tmp_path / "ok.json"
    for events, note in (([], ""), ([event], "retains 2 imported result packets; this is the newest")):
        path.write_text(json.dumps({**envelope, "events": [*envelope["events"], *events]}))
        run(runner, "import", "--file", path)
        item = 2 if events else 1
        result = runner.invoke(cli, ["result", "packet", "export", "--item-id", str(item), "--imported",
                                     "--output", str(tmp_path / f"{item}.json")])
        assert result.exit_code == 0 and result.stdout.strip() == packet["packet_sha256"]
        assert (note in result.stderr) if note else result.stderr == ""


def test_a_refusal_counts_records_from_one():
    rows = chain()
    decision = next(row for kind, row in rows if kind == "decision")
    with pytest.raises(PacketError, match="^decision record 2 was supplied before"):
        build([*rows, ("decision", {**decision, "rationale": "another"})])
    packet = build(chain())
    packet["records"][0].update(removed=["b", "a"])
    with pytest.raises(PacketError, match=r"^packet record 1 \("):
        packets.inspect(packet)


def test_a_retained_packet_names_an_owner_digest_problem_by_position():
    packet = build(chain())
    content(packet, "report")["payload"] = {"changed": True}
    reseal(packet)
    problems = packets.inspect(packet)["integrity"]["problems"]
    assert any(line.startswith("report:") for line in problems)
    with pytest.raises(PacketError, match=r"record \d+ \(report\): ") as refusal:
        packets.retained({"packet_sha256": packet["packet_sha256"], "packet": packet})
    assert "report:" not in str(refusal.value)


def test_an_imported_export_writes_the_newest_packet(runner, envelope, tmp_path):
    (packet,) = envelope["result_packets"].values()
    older = {**deepcopy(packet), "packaged_at": "2020-01-01T00:00:00Z"}
    older["packet_sha256"] = packets._digest({k: v for k, v in older.items() if k != "packet_sha256"})
    event = {**imported_event(envelope, {"packet_sha256": older["packet_sha256"], "packet": older}),
             "work_item_id": envelope["items"][0]["id"]}
    path = tmp_path / "ok.json"
    path.write_text(json.dumps({**envelope, "events": [*envelope["events"], event]}))
    run(runner, "import", "--file", path)
    result = runner.invoke(cli, ["result", "packet", "export", "--item-id", "1", "--imported",
                                 "--output", str(tmp_path / "newest.json")])
    assert result.stdout.strip() == packet["packet_sha256"] != older["packet_sha256"]
