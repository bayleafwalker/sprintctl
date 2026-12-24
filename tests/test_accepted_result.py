"""Result packets: joins come from records, and losing one is visible."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json

import pytest

from sprintctl import accepted_result as packets
from sprintctl import db, effect_attempt_pg, effect_intent, effect_verification, pg, releases
from sprintctl.cli import cli
from sprintctl.result_packet import PacketError, canonical

AT = "2026-10-18T12:00:00Z"
UUID = "11111111-2222-4333-8444-555555555555"
SOURCE = {"kind": "everything", "reads": "one-snapshot", "observed_at": None, "item_revision": None, "status_revision": None}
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
    with pytest.raises(PacketError, match="supplied twice"):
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
    with pytest.raises(PacketError, match=f"^{kind}:.*session handle.*{field}"):
        build(rows)


def test_a_session_field_inside_evidence_is_refused():
    rows = chain()
    next(row for name, row in rows if name == "evidence")["provenance"] = {"session_id": HANDLE}
    with pytest.raises(PacketError, match="session handle.*provenance.session_id"):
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


@pytest.mark.parametrize("kind,claim", [("evidence", "supplied-only"), ("report", "supplied-only")])
def test_supplied_only_needs_a_supplied_record_of_an_effect_class(kind, claim):
    packet = store_packet()
    packet["source"]["carried"][kind] = claim
    with pytest.raises(PacketError, match=kind):
        packets.inspect(reseal(packet))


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
    assert f"Source item {accepted_item} arrived without its result packet: JSON input exceeds 2 MiB" in run(
        runner, "import", "--file", path)
