"""Unit tests for sprintctl.served, the SPRINTCTL_BACKEND=served invocation facade.

``vuoro_client`` is not installed in this environment (it is an optional
extra, pinned by commit SHA to an in-tree package -- see pyproject.toml).
These tests inject a fake ``vuoro_client`` module into ``sys.modules``
before calling into ``sprintctl.served``, which lazily does
``from vuoro_client import ...`` inside each coroutine; Python's import
machinery consults ``sys.modules`` first, so the fake is picked up without
needing the real package. This also means these tests exercise the exact
shape served.py sends over the wire without any network or service process.
"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

import pytest

from sprintctl import served
from sprintctl.backend import ServedProfile
from sprintctl.served_routes import routes_for
from sprintctl.vuoro_credentials import resolve_file_credential


@pytest.fixture(autouse=True)
def _isolated_runtime_session_environment(monkeypatch):
    # Wire-shape tests set session attribution explicitly when they exercise it.
    # A coordinator's real session must not change an otherwise identical test.
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("SPRINTCTL_RUNTIME_SESSION_ID", raising=False)


def _profile(**overrides) -> ServedProfile:
    defaults = dict(
        name="workstation-vuoro-shared",
        endpoint="https://vuoro-shared.example/",
        credential_ref="file:~/.config/vuoro/credentials/workstation",
        expected_environment="vuoro-shared",
        source_path=Path("/tmp/profile.json"),
    )
    defaults.update(overrides)
    return ServedProfile(**defaults)


class _FakeAsyncVuoroClient:
    """Records every construction and invocation; never touches the network."""

    instances: list["_FakeAsyncVuoroClient"] = []

    def __init__(self, profile, credential_resolver):
        self.profile = profile
        self.credential_resolver = credential_resolver
        self.invocations: list[tuple[str, dict, dict]] = []
        self.catalog_calls = 0
        self.handshakes = 0
        self.closed = False
        type(self).instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        self.closed = True
        return None

    async def handshake(self):
        assert not self.invocations, "handshake must precede invocation"
        self.handshakes += 1
        return {}

    async def invoke(self, operation_name, arguments, **kwargs):
        assert self.handshakes == 1, "invocation requires a prior handshake"
        self.invocations.append((operation_name, dict(arguments), dict(kwargs)))
        return {"operation": operation_name, "arguments": arguments}

    async def catalog(self):
        self.catalog_calls += 1
        return {
            "operations": [
                {"name": "work.read.sprints"},
                {"name": "work.read.item"},
            ]
        }


class _FakeProfile:
    def __init__(self, name, endpoint, credential_ref, expected_environment=None):
        self.name = name
        self.endpoint = endpoint
        self.credential_ref = credential_ref
        self.expected_environment = expected_environment


@pytest.fixture
def fake_vuoro_client(monkeypatch):
    # Request-shape baselines must not inherit the executing harness's session.
    # Attribution tests set their own explicit session after this fixture.
    monkeypatch.delenv("SPRINTCTL_RUNTIME_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    _FakeAsyncVuoroClient.instances = []
    module = types.ModuleType("vuoro_client")
    module.AsyncVuoroClient = _FakeAsyncVuoroClient
    module.Profile = _FakeProfile
    monkeypatch.setitem(sys.modules, "vuoro_client", module)
    return _FakeAsyncVuoroClient


def test_read_sprints_shapes_arguments(fake_vuoro_client):
    profile = _profile()
    result = served.read_sprints(
        profile,
        repo_id="repo-x",
        include_backlog=True,
        include_archive=False,
        active_only=False,
    )
    assert result == {
        "operation": "work.read.sprints",
        "arguments": {
            "include_backlog": True,
            "include_archive": False,
            "active_only": False,
        },
    }


def test_identity_current_invokes_authenticated_operation(fake_vuoro_client):
    result = served.identity_current(_profile(), repo_id="repo-x")

    assert result == {
        "operation": "work.identity.current",
        "arguments": {},
    }


def test_sprint_create_sends_only_authoritative_sprint_fields(fake_vuoro_client):
    result = served.sprint_create(
        _profile(),
        repo_id="repo-x",
        name="Dispatch",
        goal="Enable supervised dispatch",
        start_date=None,
        end_date=None,
        status="active",
        kind="active_sprint",
    )
    assert result["operation"] == "work.sprint.create"
    assert result["arguments"] == {
        "name": "Dispatch",
        "goal": "Enable supervised dispatch",
        "start_date": None,
        "end_date": None,
        "status": "active",
        "kind": "active_sprint",
    }
    _operation, _arguments, kwargs = fake_vuoro_client.instances[-1].invocations[0]
    assert kwargs == {"repo_id": "repo-x"}


def test_read_item_sends_only_item_id(fake_vuoro_client):
    profile = _profile()
    result = served.read_item(profile, repo_id="repo-x", item_id=42)
    assert result["operation"] == "work.read.item"
    assert result["arguments"] == {"item_id": 42}


def test_read_context_sends_only_optional_sprint_id(fake_vuoro_client):
    result = served.read_context(_profile(), repo_id="repo-x", sprint_id=7)
    assert result["operation"] == "work.read.context"
    assert result["arguments"] == {"sprint_id": 7}
    _operation, _arguments, kwargs = fake_vuoro_client.instances[-1].invocations[0]
    assert kwargs == {"repo_id": "repo-x"}


def test_read_next_work_and_project_next_work_send_sprint_id(fake_vuoro_client):
    profile = _profile()
    single = served.read_next_work(profile, repo_id="repo-x", sprint_id=7)
    assert single["operation"] == "work.read.next-work"
    assert single["arguments"] == {"sprint_id": 7}

    project = served.project_next_work(profile)
    assert project["operation"] == "work.project.next-work"
    assert project["arguments"] == {"sprint_id": None}


def test_project_context_and_sprints_send_no_client_project_authority(fake_vuoro_client):
    profile = _profile()
    context = served.project_context(profile, sprint_id=7)
    assert context["operation"] == "work.project.context"
    assert context["arguments"] == {"sprint_id": 7}
    _operation, _arguments, kwargs = fake_vuoro_client.instances[-1].invocations[0]
    assert kwargs == {}

    sprints = served.project_sprints(profile, include_backlog=True)
    assert sprints["operation"] == "work.project.sprints"
    assert sprints["arguments"] == {
        "include_backlog": True,
        "include_archive": False,
        "active_only": False,
    }


def test_read_next_work_explain_sends_only_optional_sprint_id(fake_vuoro_client):
    result = served.read_next_work_explain(_profile(), repo_id="repo-x", sprint_id=7)
    assert result["operation"] == "work.read.next-work-explain"
    assert result["arguments"] == {"sprint_id": 7}
    _operation, _arguments, kwargs = fake_vuoro_client.instances[-1].invocations[0]
    assert kwargs == {"repo_id": "repo-x"}


def test_read_events_sends_sprint_id_filter_and_pagination(fake_vuoro_client):
    profile = _profile()
    result = served.read_events(
        profile,
        repo_id="repo-x",
        sprint_id=9,
        work_item_id=3,
        after_offset=1,
        limit=10,
    )
    assert result["operation"] == "work.read.events"
    assert result["arguments"] == {
        "sprint_id": 9,
        "work_item_id": 3,
        "after_offset": 1,
        "limit": 10,
    }
    client = fake_vuoro_client.instances[-1]
    _operation, _arguments, kwargs = client.invocations[0]
    assert kwargs == {"repo_id": "repo-x"}


def test_read_events_defaults_omit_work_item_filter_and_pagination(fake_vuoro_client):
    profile = _profile()
    result = served.read_events(profile, repo_id="repo-x", sprint_id=9)
    assert result["arguments"] == {
        "sprint_id": 9,
        "work_item_id": None,
        "after_offset": 0,
        "limit": None,
    }


def test_event_add_and_item_create_never_send_a_client_actor(fake_vuoro_client):
    profile = _profile()
    event = served.event_add(
        profile, repo_id="repo-x", sprint_id=9, event_type="decision",
        work_item_id=3, source_type="daemon", payload={"summary": "s"},
    )
    assert event["operation"] == "work.event.add"
    assert event["arguments"] == {
        "sprint_id": 9, "event_type": "decision", "work_item_id": 3,
        "source_type": "daemon", "payload": {"summary": "s"},
    }
    created = served.item_create(
        profile, repo_id="repo-x", sprint_id=9, track_name="served", title="T",
    )
    assert created["operation"] == "work.item.create"
    assert "actor" not in created["arguments"]
    sprint = served.read_sprint(profile, repo_id="repo-x")
    assert sprint["operation"] == "work.read.sprint"
    assert sprint["arguments"] == {"sprint_id": None}


def test_item_create_with_key_sends_it_in_arguments_and_envelope(fake_vuoro_client):
    result = served.item_create(
        _profile(), repo_id="repo-x", sprint_id=9, track_name="served",
        title="Task", idempotency_key="retry-task-9", require_review=True,
    )

    assert result["operation"] == "work.item.create-v1"
    assert result["arguments"]["require_review"] is True
    assert result["arguments"]["idempotency_key"] == "retry-task-9"
    client = _FakeAsyncVuoroClient.instances[-1]
    assert client.invocations[0][2] == {
        "repo_id": "repo-x", "idempotency_key": "retry-task-9",
    }



def test_item_edit_sends_required_revision_and_never_a_client_actor(fake_vuoro_client):
    result = served.item_edit(
        _profile(),
        repo_id="repo-x",
        item_id=7,
        description="Corrected scope",
        expected_revision="item:uuid@description:v2@sha256:" + "a" * 64,
    )
    assert result["operation"] == "work.item.edit"
    assert result["arguments"] == {
        "item_id": 7,
        "description": "Corrected scope",
        "expected_revision": "item:uuid@description:v2@sha256:" + "a" * 64,
    }
    assert "actor" not in result["arguments"]


def test_item_priority_sends_item_id_and_priority(fake_vuoro_client):
    result = served.item_priority(
        _profile(), repo_id="repo-x", item_id=7, priority=5,
    )
    assert result["operation"] == "work.item.priority"
    assert result["arguments"] == {"item_id": 7, "priority": 5}
    assert "actor" not in result["arguments"]


def test_item_priority_clear_sends_null_priority(fake_vuoro_client):
    result = served.item_priority(
        _profile(), repo_id="repo-x", item_id=7, priority=None,
    )
    assert result["operation"] == "work.item.priority"
    assert result["arguments"] == {"item_id": 7, "priority": None}


def test_read_sprint_detail_sends_only_optional_sprint_id(fake_vuoro_client):
    result = served.read_sprint_detail(_profile(), repo_id="repo-x", sprint_id=7)
    assert result["operation"] == "work.read.sprint-detail"
    assert result["arguments"] == {"sprint_id": 7}
    _operation, _arguments, kwargs = fake_vuoro_client.instances[-1].invocations[0]
    assert kwargs == {"repo_id": "repo-x"}


def test_reservation_operation_sends_credential_free_shape(fake_vuoro_client):
    profile = _profile()
    result = served.reservation_operation(
        profile,
        "work.reservation.reserve",
        {"item_id": 5, "actor": "worker", "session_id": "session-1", "role": "execution", "correlation_ref": None, "interrupt_existing": False},
        repo_id="repo-x",
    )
    assert result["operation"] == "work.reservation.reserve"
    args = result["arguments"]
    assert set(args) == {"item_id", "actor", "session_id", "role", "correlation_ref", "interrupt_existing"}
    assert args["item_id"] == 5
    assert args["actor"] == "worker"
    assert "claim_token" not in args


def test_reservation_operation_always_sends_an_idempotency_key(fake_vuoro_client):
    """Every work.reservation.* operation is ``idempotency: required`` on the
    adapter, and the authority rejects a keyless call only *after* the
    authority check -- so a missing key looked like a grant problem in the
    field. Default keys are unique per call (touch must advance activity every
    time); an explicit key is passed through for callers that retry."""
    profile = _profile()
    args = {"item_id": 5, "actor": "worker", "session_id": "session-1"}
    served.reservation_operation(profile, "work.reservation.reserve", dict(args), repo_id="repo-x")
    served.reservation_operation(profile, "work.reservation.touch", dict(args), repo_id="repo-x")
    served.reservation_operation(
        profile, "work.reservation.release", dict(args), repo_id="repo-x", idempotency_key="retry-7"
    )
    keys = [inv[2].get("idempotency_key") for client in fake_vuoro_client.instances for inv in client.invocations]
    assert len(keys) == 3 and all(keys), keys
    assert keys[0] != keys[1]
    assert keys[2] == "retry-7"


def test_item_note_sends_full_shape_and_never_an_actor_field(fake_vuoro_client):
    profile = _profile()
    result = served.item_note(
        profile,
        repo_id="repo-x",
        item_id=7,
        note_type="decision",
        summary="Chose served",
        detail="Extra context",
        tags=["a", "b"],
        evidence_item_id=None,
        evidence_event_id=None,
        git_branch=None,
        git_sha=None,
        git_worktree=None,
    )
    assert result["operation"] == "work.item.note"
    args = result["arguments"]
    assert set(args) == {
        "item_id",
        "note_type",
        "summary",
        "detail",
        "tags",
        "evidence_item_id",
        "evidence_event_id",
        "git_branch",
        "git_sha",
        "git_worktree",
    }
    assert "actor" not in args
    assert args["item_id"] == 7
    assert args["note_type"] == "decision"
    assert args["tags"] == ["a", "b"]


def test_item_note_omits_unset_s6_checkpoint_keys(fake_vuoro_client):
    """No S6 ledger-checkpoint value supplied -> arguments carry exactly the
    pre-0.7.1 key set, so a client ahead of an authority that predates #2450
    (agentops #2450) can still write notes (agentops #2508)."""
    profile = _profile()
    result = served.item_note(
        profile,
        repo_id="repo-x",
        item_id=7,
        note_type="update",
        summary="s",
    )
    args = result["arguments"]
    assert set(args) == {
        "item_id",
        "note_type",
        "summary",
        "detail",
        "tags",
        "evidence_item_id",
        "evidence_event_id",
        "git_branch",
        "git_sha",
        "git_worktree",
    }
    assert "release_digest" not in args
    assert "worktree_host" not in args
    assert "predecessor_session" not in args
    assert "acked_by" not in args


def test_item_note_sends_acked_by_when_set(fake_vuoro_client):
    """A lane.checkpoint note that sets ``acked_by`` still sends it -- an
    authority that predates #2450 then rejects the call loudly with a schema
    error, which is the correct outcome for that case (agentops #2508)."""
    profile = _profile()
    result = served.item_note(
        profile,
        repo_id="repo-x",
        item_id=7,
        note_type="lane.checkpoint",
        summary="s",
        acked_by="agent-1",
    )
    args = result["arguments"]
    assert args["acked_by"] == "agent-1"
    assert "release_digest" not in args
    assert "worktree_host" not in args
    assert "predecessor_session" not in args


def test_item_note_never_sends_an_idempotency_key_or_retries(fake_vuoro_client):
    profile = _profile()
    served.item_note(profile, repo_id="repo-x", item_id=1, note_type="decision", summary="s")
    client = fake_vuoro_client.instances[-1]
    assert len(client.invocations) == 1, "item note must invoke exactly once, no retry"
    _operation, _arguments, kwargs = client.invocations[0]
    assert kwargs == {"repo_id": "repo-x"}
    _operation, _arguments, kwargs = client.invocations[0]
    assert kwargs.get("idempotency_key") is None


def _sample_lifecycle_record(**overrides) -> dict:
    record = {
        "origin_stream_id": "11111111-1111-1111-1111-111111111111",
        "origin_seq": 1,
        "event_id": "22222222-2222-2222-2222-222222222222",
        "schema_version": 1,
        "record_class": "authority-command",
        "event_type": "item.transition",
        "actor": "worker",
        "runtime_session_id": None,
        "occurred_at": "2026-07-23T00:00:00Z",
        "basis_revision": "item:33333333-3333-3333-3333-333333333333@status:pending",
        "correlation_id": "22222222-2222-2222-2222-222222222222",
        "causation_id": None,
        "payload": {"to_status": "active"},
        "payload_sha256": "a" * 64,
        "created_at": "2026-07-23T00:00:00Z",
    }
    record.update(overrides)
    return record


def test_lifecycle_arbitrate_sends_the_record_and_matching_idempotency_and_basis(
    fake_vuoro_client,
):
    profile = _profile()
    record = _sample_lifecycle_record()
    result = served.lifecycle_arbitrate(profile, repo_id="repo-x", record=record)
    assert result["operation"] == "work.lifecycle.arbitrate"
    assert result["arguments"] == {"record": record}
    client = fake_vuoro_client.instances[-1]
    _operation, _arguments, kwargs = client.invocations[0]
    assert kwargs["idempotency_key"] == record["event_id"]
    assert kwargs["basis_revision"] == record["basis_revision"]


def test_read_reservation_sends_only_reservation_id(fake_vuoro_client):
    profile = _profile()
    result = served.reservation_operation(profile, "work.read.reservation", {"reservation_id": 9}, repo_id="repo-x")
    assert result["operation"] == "work.read.reservation"
    assert result["arguments"] == {"reservation_id": 9}
    client = fake_vuoro_client.instances[-1]
    _operation, _arguments, kwargs = client.invocations[0]
    assert kwargs == {"repo_id": "repo-x"}


def test_lifecycle_arbitrate_uses_a_fresh_client_per_call(fake_vuoro_client):
    profile = _profile()
    served.lifecycle_arbitrate(profile, repo_id="repo-x", record=_sample_lifecycle_record())
    served.lifecycle_arbitrate(profile, repo_id="repo-x", record=_sample_lifecycle_record())
    assert len(fake_vuoro_client.instances) == 2
    first, second = fake_vuoro_client.instances
    assert first is not second
    assert first.closed and second.closed
    assert first.handshakes == second.handshakes == 1


def test_credential_resolver_passed_to_client_is_resolve_file_credential(fake_vuoro_client):
    profile = _profile()
    served.read_item(profile, repo_id="repo-x", item_id=1)
    client = fake_vuoro_client.instances[-1]
    assert client.credential_resolver is resolve_file_credential


@pytest.mark.parametrize(
    "call",
    [
        lambda profile: served.read_sprints(profile, repo_id="repo-x"),
        lambda profile: served.read_item(profile, repo_id="repo-x", item_id=1),
        lambda profile: served.read_context(profile, repo_id="repo-x"),
        lambda profile: served.read_next_work(profile, repo_id="repo-x"),
        lambda profile: served.project_next_work(profile),
        lambda profile: served.project_context(profile),
        lambda profile: served.project_sprints(profile),
        lambda profile: served.reservation_operation(profile, "work.read.reservations", {"item_id": 1, "active_only": True}, repo_id="repo-x"),
        lambda profile: served.read_events(profile, repo_id="repo-x", sprint_id=1),
        lambda profile: served.read_sprint(profile, repo_id="repo-x"),
        lambda profile: served.event_add(profile, repo_id="repo-x", sprint_id=1, event_type="update"),
        lambda profile: served.item_create(profile, repo_id="repo-x", sprint_id=1, track_name="t", title="T"),
    ],
)
def test_each_operation_constructs_a_fresh_client_per_call(fake_vuoro_client, call):
    profile = _profile()
    call(profile)
    call(profile)
    assert len(fake_vuoro_client.instances) == 2
    first, second = fake_vuoro_client.instances
    assert first is not second
    assert first.closed and second.closed
    assert first.handshakes == second.handshakes == 1


def test_client_profile_carries_the_served_profile_fields(fake_vuoro_client):
    profile = _profile(
        name="n", endpoint="https://e/", credential_ref="file:/x", expected_environment="env"
    )
    served.read_item(profile, repo_id="repo-x", item_id=1)
    client = fake_vuoro_client.instances[-1]
    assert client.profile.name == "n"
    assert client.profile.endpoint == "https://e/"
    assert client.profile.credential_ref == "file:/x"
    assert client.profile.expected_environment == "env"


def test_catalog_operation_names_uses_a_fresh_client_and_returns_names(fake_vuoro_client):
    profile = _profile()
    names = served.catalog_operation_names(profile)
    assert names == {"work.read.sprints", "work.read.item"}
    client = fake_vuoro_client.instances[-1]
    assert client.catalog_calls == 1
    assert client.invocations == [], "catalog discovery must not invoke an operation"


def test_expected_operations_matches_all_served_cli_command_paths():
    expected = {
        route.operation
        for path in served._DOCTOR_PROBE_COMMAND_PATHS
        for route in routes_for(path)
    }
    assert served.EXPECTED_OPERATIONS == expected
    assert len(served.EXPECTED_OPERATIONS) == 40
    assert served.EXPECTED_OPERATIONS == {
        "work.identity.current",
        "work.read.sprints",
        "work.sprint.create",
        "work.sprint.kind",
        "work.read.context",
        "work.read.context-candidates",
        "work.read.handoff",
        "work.read.item",
        "work.read.items",
        "work.read.reservations",
        "work.read.reservation",
        "work.read.next-work",
        "work.read.next-work-explain",
            "work.project.next-work",
            "work.project.next-work-explain",
            "work.project.items",
            "work.project.context",
        "work.project.sprints",
        "work.lifecycle.arbitrate",
        "work.reservation.reserve",
        "work.reservation.touch",
        "work.reservation.reassign",
        "work.reservation.release",
        "work.item.note",
        "work.item.ref.add",
        "work.item.ref.remove",
        "work.item.dep.add",
        "work.item.dep.remove",
        "work.maintain.check",
        "work.batch.apply",
        "work.read.events",
        "work.event.add",
        "work.handoff.record",
        "work.item.create",
        "work.item.edit",
        "work.read.sprint",
        "work.read.sprint-detail",
        "work.decision.record",
        "work.read.item-decisions",
        "work.read.unbound",
    }


def test_expected_operations_would_fail_if_event_list_route_were_omitted_from_probe():
    """sprintctl#1247: the doctor probe's command-path allowlist must be
    updated in the same change that adds a new served route -- the #1195
    postmortem found this list silently drifted out of sync twice before
    (missing `claim.handoff`, then `pilot.cutover-evidence`). This test
    fails if `event.list` (and therefore `work.read.events`) is missing from
    `_DOCTOR_PROBE_COMMAND_PATHS`/`EXPECTED_OPERATIONS`, independent of the
    exact-set assertion above."""

    assert "event.list" in served._DOCTOR_PROBE_COMMAND_PATHS
    assert "work.read.events" in served.EXPECTED_OPERATIONS


def test_served_module_imports_without_vuoro_client_installed():
    """served.py must be importable without the 'served' extra: only calling
    a facade function should need vuoro_client. This test runs in a fresh
    subprocess with an unmodified sys.modules to prove it, independent of
    whatever the fake-client fixture above may have injected."""
    result = subprocess.run(
        [sys.executable, "-c", "import sprintctl.served; print('OK')"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout
    assert "vuoro_client" not in result.stderr


def test_served_and_its_optional_dependencies_never_import_postgres_modules():
    script = (
        "import sys\n"
        "import sprintctl.served\n"
        "import sprintctl.backend\n"
        "import sprintctl.vuoro_credentials\n"
        "import sprintctl.served_routes\n"
        "assert 'psycopg' not in sys.modules, sorted(sys.modules)\n"
        "assert 'sprintctl.pg' not in sys.modules, sorted(sys.modules)\n"
        "assert 'sprintctl.pg_migrations' not in sys.modules, sorted(sys.modules)\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout


def test_activity_bearing_operations_carry_the_caller_session(fake_vuoro_client, monkeypatch):
    """Served mutations must tell the authority which session made them.

    The server cannot observe a client's session, so if the client omits it
    the implicit activity clock cannot move and agents are pushed back to
    explicit `reservation touch` -- the ceremony the reservation model set out
    to remove. This is attached centrally, so the assertion covers every
    activity-bearing facade rather than one call site.
    """
    monkeypatch.setenv("SPRINTCTL_RUNTIME_SESSION_ID", "session-42")
    profile = _profile()

    served.item_note(profile, repo_id="repo-x", item_id=5, note_type="progress", summary="did work")
    served.item_ref_add(profile, repo_id="repo-x", item_id=5, ref_type="doc", url="https://example/x")
    served.item_ref_remove(profile, repo_id="repo-x", item_id=5, ref_id=1)
    served.item_dep_add(profile, repo_id="repo-x", item_id=5, blocked_item_id=6)
    served.item_dep_remove(profile, repo_id="repo-x", item_id=5, dep_id=1)
    served.item_edit(profile, repo_id="repo-x", item_id=5, description="text", expected_revision="rev")
    served.event_add(profile, repo_id="repo-x", sprint_id=1, event_type="note", work_item_id=5)

    sent = [
        (operation, arguments)
        for instance in fake_vuoro_client.instances
        for operation, arguments, _kwargs in instance.invocations
    ]
    assert len(sent) == 7
    for operation, arguments in sent:
        assert arguments.get("session_id") == "session-42", operation


def test_reads_and_sessionless_clients_send_no_session(fake_vuoro_client, monkeypatch):
    """Attribution is scoped: it rides activity-bearing writes only."""
    monkeypatch.setenv("SPRINTCTL_RUNTIME_SESSION_ID", "session-42")
    profile = _profile()
    served.read_item(profile, repo_id="repo-x", item_id=5)
    _operation, arguments, _kwargs = fake_vuoro_client.instances[-1].invocations[0]
    assert "session_id" not in arguments

    monkeypatch.delenv("SPRINTCTL_RUNTIME_SESSION_ID")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    served.item_note(profile, repo_id="repo-x", item_id=5, note_type="progress", summary="s")
    _operation, arguments, _kwargs = fake_vuoro_client.instances[-1].invocations[0]
    assert "session_id" not in arguments


def test_item_note_attaches_codex_thread_when_explicit_session_is_absent(fake_vuoro_client, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thread-example")
    result = served.item_note(_profile(), repo_id="repo-x", item_id=7,
                              note_type="update", summary="s")
    assert result["arguments"]["session_id"] == "codex-thread-example"
    assert "actor" not in result["arguments"]
