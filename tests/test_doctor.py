import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sprintctl import db, doctor
from sprintctl.cli import cli


FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_current_fixture_is_deterministic_and_healthy():
    facts = _fixture("doctor-current.json")

    first = doctor.evaluate_facts(facts)
    second = doctor.evaluate_facts(facts)

    assert first == second
    assert doctor.dumps(first) == doctor.dumps(second)
    assert first["status"] == "ok"
    assert first["findings"] == []


def test_stale_fixture_detects_uuid_json_extra_and_schema_mismatches():
    report = doctor.evaluate_facts(_fixture("doctor-stale.json"))

    assert report["status"] == "error"
    findings = {finding["code"]: finding for finding in report["findings"]}
    assert set(findings) == {
        "executable-source-version-mismatch",
        "package-source-version-mismatch",
        "source-capability-mismatch",
        "schema-version-mismatch",
    }
    assert "portable-aggregate-uuid-json/v1" in findings["source-capability-mismatch"]["message"]
    assert "pipx upgrade sprintctl" in findings["executable-source-version-mismatch"]["guidance"]


def test_local_schema_probe_accepts_freshly_initialized_database(tmp_path):
    from sprintctl import db

    path = tmp_path / "fresh.db"
    conn = db.get_connection(path)
    try:
        db.init_db(conn)
    finally:
        conn.close()

    result = doctor._probe_local_schema({"SPRINTCTL_DB": str(path)})

    assert result["status"] == "current"
    assert result["compatible"] is True
    assert result["actual_version"] == doctor.SQLITE_SCHEMA_VERSION


def test_local_schema_probe_is_read_only_and_reports_mismatch(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version VALUES (9)")

    result = doctor._probe_local_schema({"SPRINTCTL_DB": str(path)})

    assert result == {
        "backend": "local",
        "expected_version": doctor.SQLITE_SCHEMA_VERSION,
        "actual_version": 9,
        "compatible": False,
        "status": "mismatch",
        "error": None,
        # A database predating migration 21 has no recovery_record table; the
        # probe reports absent provenance rather than failing.
        "recovered_from": None,
    }
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == 9
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [
            ("schema_version",)
        ]


def test_doctor_does_not_label_retired_remote_target_as_reachable():
    facts = _fixture("doctor-current.json")
    facts["backend"] = {
        **facts["backend"],
        "environment_mode": "remote",
        "valid": False,
        "resolved_mode": None,
        "error": "Error: SPRINTCTL_BACKEND=remote is retired and will not open a direct PostgreSQL client.",
    }

    report = doctor.evaluate_facts(facts)

    findings = {finding["code"]: finding for finding in report["findings"]}
    assert findings["legacy-direct-remote-retired"]["severity"] == "error"
    assert "direct PostgreSQL client" in findings["legacy-direct-remote-retired"]["message"]
    assert "backend-reachable-but-empty" not in findings
    assert "backend-superseded" not in findings


def test_doctor_json_reports_config_without_exposing_remote_url(tmp_path, monkeypatch, runner):
    marker_dir = tmp_path / ".sprintctl"
    marker_dir.mkdir()
    (marker_dir / "backend.json").write_text(
        json.dumps({"backend": "remote", "repo_id": tmp_path.name}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SPRINTCTL_BACKEND", "remote")
    monkeypatch.setenv("SPRINTCTL_URL", "postgresql://secret:password@example.invalid/db")
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: None)

    result = runner.invoke(cli, ["doctor", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["backend"]["url_configured"] is True
    assert "secret" not in result.output
    assert "password" not in result.output
    assert {finding["code"] for finding in payload["findings"]} == {
        "legacy-direct-remote-retired",
    }


def test_doctor_invalid_backend_does_not_create_database(tmp_path, monkeypatch, runner):
    db_path = tmp_path / "state" / "sprintctl.db"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SPRINTCTL_BACKEND", "invalid")
    monkeypatch.setenv("SPRINTCTL_DB", str(db_path))

    result = runner.invoke(cli, ["doctor", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["status"] == "error"
    assert "backend-config-invalid" in {finding["code"] for finding in payload["findings"]}
    assert not db_path.exists()


def test_doctor_labels_markerless_remote_backend_as_retired(tmp_path):
    report = doctor.collect_report(
        cwd=tmp_path,
        environ={
            "SPRINTCTL_BACKEND": "remote",
            "SPRINTCTL_URL": "postgresql://example.invalid/sprintctl",
            "SPRINTCTL_REPO_ID": "sprintctl",
        },
    )

    findings = {finding["code"]: finding for finding in report["findings"]}
    assert "legacy-direct-remote-retired" in findings
    assert "backend-config-invalid" not in findings
    assert "SPRINTCTL_VUORO_PROFILE" in findings["legacy-direct-remote-retired"]["guidance"][0]
    # The refused configuration's repository name was never checked, so it is not repeated.
    assert report["backend"]["repo_id"] is None
    assert report["backend"]["repo_source"] is None


def test_doctor_human_output_names_provenance_and_guidance(monkeypatch, runner):
    report = doctor.evaluate_facts(_fixture("doctor-stale.json"))
    monkeypatch.setattr(doctor, "collect_report", lambda: report)

    result = runner.invoke(cli, ["doctor"])

    assert result.exit_code == 1
    assert "sprintctl doctor: error" in result.output
    assert "executable: 0.1.0 (/tools/sprintctl)" in result.output
    assert "package: code=0.1.0 metadata=0.1.0" in result.output
    assert "source-capability-mismatch" in result.output
    assert "fix: pipx upgrade sprintctl" in result.output


# --- served-mode probe -------------------------------------------------


def _write_served_profile(path: Path, *, credential_ref: str) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": "vuoro-client-profile/v1",
                "id": "workstation-vuoro-shared",
                "target": {
                    "environment_id": "vuoro-shared",
                    "endpoint": "https://vuoro-shared.example/",
                },
                "credential_ref": credential_ref,
            }
        ),
        encoding="utf-8",
    )
    return path


def test_probe_served_backend_reports_unavailable_without_a_profile():
    result = doctor._probe_served_backend({}, None)

    assert result["backend"] == "served"
    assert result["status"] == "unavailable"
    assert result["error"] == "served profile did not parse"
    assert result["credential_resolved"] is None


def test_probe_served_backend_reports_unavailable_when_vuoro_client_is_missing(
    tmp_path, monkeypatch
):
    from sprintctl.backend import ServedProfile

    profile = ServedProfile(
        name="workstation-vuoro-shared",
        endpoint="https://vuoro-shared.example/",
        credential_ref="file:/does/not/matter",
        expected_environment="vuoro-shared",
        source_path=tmp_path / "profile.json",
    )
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: None)

    result = doctor._probe_served_backend({}, profile)

    assert result["status"] == "unavailable"
    assert result["error"] == "vuoro-client is not installed"
    # This genuinely reflects this sandbox: vuoro-client is not installed here.
    assert doctor.importlib.util.find_spec("vuoro_client") is None


def test_probe_served_backend_reports_credential_resolution_failure(tmp_path, monkeypatch):
    from sprintctl.backend import ServedProfile
    from sprintctl.vuoro_credentials import CredentialResolutionError

    profile = ServedProfile(
        name="workstation-vuoro-shared",
        endpoint="https://vuoro-shared.example/",
        credential_ref="file:/does/not/exist",
        expected_environment="vuoro-shared",
        source_path=tmp_path / "profile.json",
    )
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: object())

    result = doctor._probe_served_backend({}, profile)

    assert result["credential_resolved"] is False
    assert result["status"] == "unavailable"
    assert "credential" in result["error"].lower()


def test_probe_served_backend_reports_current_when_catalog_matches(tmp_path, monkeypatch):
    from sprintctl.backend import ServedProfile

    cred_path = tmp_path / "cred"
    cred_path.write_text("token-value\n", encoding="utf-8")
    cred_path.chmod(0o600)
    profile = ServedProfile(
        name="workstation-vuoro-shared",
        endpoint="https://vuoro-shared.example/",
        credential_ref=f"file:{cred_path}",
        expected_environment="vuoro-shared",
        source_path=tmp_path / "profile.json",
    )
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(
        doctor._served,
        "catalog_operation_names",
        lambda served_profile: set(doctor._SERVED_EXPECTED_OPERATIONS),
    )

    result = doctor._probe_served_backend({}, profile)

    assert result["credential_resolved"] is True
    assert result["compatible"] is True
    assert result["status"] == "current"
    assert result["error"] is None
    assert result["actual_version"] == sorted(doctor._SERVED_EXPECTED_OPERATIONS)


def test_probe_served_backend_reports_mismatch_for_missing_operations(tmp_path, monkeypatch):
    from sprintctl.backend import ServedProfile

    cred_path = tmp_path / "cred"
    cred_path.write_text("token-value\n", encoding="utf-8")
    cred_path.chmod(0o600)
    profile = ServedProfile(
        name="workstation-vuoro-shared",
        endpoint="https://vuoro-shared.example/",
        credential_ref=f"file:{cred_path}",
        expected_environment="vuoro-shared",
        source_path=tmp_path / "profile.json",
    )
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(
        doctor._served,
        "catalog_operation_names",
        lambda served_profile: {"work.read.sprints"},
    )

    result = doctor._probe_served_backend({}, profile)

    assert result["compatible"] is False
    assert result["status"] == "mismatch"
    assert "work.reservation.reserve" in result["error"]


def test_probe_served_backend_reports_catalog_transport_failure(tmp_path, monkeypatch):
    from sprintctl.backend import ServedProfile

    cred_path = tmp_path / "cred"
    cred_path.write_text("token-value\n", encoding="utf-8")
    cred_path.chmod(0o600)
    profile = ServedProfile(
        name="workstation-vuoro-shared",
        endpoint="https://vuoro-shared.example/",
        credential_ref=f"file:{cred_path}",
        expected_environment="vuoro-shared",
        source_path=tmp_path / "profile.json",
    )
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: object())

    def _boom(served_profile):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(doctor._served, "catalog_operation_names", _boom)

    result = doctor._probe_served_backend({}, profile)

    assert result["credential_resolved"] is True
    assert result["status"] == "unavailable"
    assert result["error"] == "connection refused; check that the server runs (RuntimeError)"


@pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason=(
        "served mode requires Python 3.12+; this test exercises behavior only "
        "reachable past that version gate"
    ),
)
def test_doctor_json_reports_served_mode_end_to_end(tmp_path, monkeypatch, runner):
    (tmp_path / ".git").mkdir()
    marker_dir = tmp_path / ".sprintctl"
    marker_dir.mkdir()
    (marker_dir / "backend.json").write_text(
        json.dumps({"backend": "served", "repo_id": tmp_path.name}),
        encoding="utf-8",
    )
    cred_path = tmp_path / "cred"
    cred_path.write_text("token-value\n", encoding="utf-8")
    cred_path.chmod(0o600)
    profile_path = _write_served_profile(
        tmp_path / "profile.json", credential_ref=f"file:{cred_path}"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SPRINTCTL_URL", raising=False)
    monkeypatch.setenv("SPRINTCTL_BACKEND", "served")
    monkeypatch.setenv("SPRINTCTL_VUORO_PROFILE", str(profile_path))
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(
        doctor._served,
        "catalog_operation_names",
        lambda served_profile: set(doctor._SERVED_EXPECTED_OPERATIONS),
    )

    # The doctor now probes authenticated identity as well as the catalog.
    # Keep this unit fixture off the network, just like its catalog fixture.
    monkeypatch.setattr(
        doctor._served, "identity_current",
        lambda profile, *, repo_id: {"actor": "doctor-fixture", "repo_id": repo_id},
    )

    result = runner.invoke(cli, ["doctor", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["backend"]["resolved_mode"] == "served"
    assert payload["schema"]["backend"] == "served"
    assert payload["schema"]["status"] == "current"
    assert payload["schema"]["authenticated_actor"] == "doctor-fixture"
    assert payload["extras"]["served"]["enabled"] is True
    assert payload["status"] == "ok"


def test_doctor_served_mode_missing_extra_is_a_finding(tmp_path, monkeypatch, runner):
    (tmp_path / ".git").mkdir()
    profile_path = _write_served_profile(
        tmp_path / "profile.json", credential_ref="file:~/.config/vuoro/credentials/x"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SPRINTCTL_URL", raising=False)
    monkeypatch.setenv("SPRINTCTL_BACKEND", "served")
    monkeypatch.setenv("SPRINTCTL_VUORO_PROFILE", str(profile_path))
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: None)

    result = runner.invoke(cli, ["doctor", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["extras"]["served"]["enabled"] is False
    codes = {finding["code"] for finding in payload["findings"]}
    assert "served-extra-missing" in codes
    assert "sprintctl[served]" in " ".join(
        guidance
        for finding in payload["findings"]
        for guidance in finding["guidance"]
    )


def test_doctor_human_output_reports_served_extra(monkeypatch, runner):
    facts = _fixture("doctor-current.json")
    facts["backend"]["environment_mode"] = "served"
    facts["backend"]["resolved_mode"] = "served"
    facts["extras"]["served"] = {"enabled": False, "requirement": "vuoro-client"}
    facts["schema"] = {
        "backend": "served",
        "expected_version": ["work.reservation.reserve"],
        "actual_version": None,
        "compatible": None,
        "status": "unavailable",
        "error": "vuoro-client is not installed",
    }
    report = doctor.evaluate_facts(facts)
    monkeypatch.setattr(doctor, "collect_report", lambda: report)

    result = runner.invoke(cli, ["doctor"])

    assert "extras: remote=" in result.output
    assert "served=missing" in result.output
    assert "served-extra-missing" in result.output


def test_local_schema_probe_reports_recovery_provenance(tmp_path):
    """A recovered database is a new authority instance.

    An operator diagnosing one needs to know that before trusting anything
    else it reports, so the probe surfaces the most recent recovery.
    """
    path = tmp_path / "recovered.db"
    conn = db.get_connection(path)
    try:
        db.init_db(conn)
        db.write_recovery_snapshot(
            conn,
            {},
            provenance={
                "recovered_at": "2026-08-15T00:00:00Z",
                "source_repo_id": "sprintctl-remote",
            },
        )
    finally:
        conn.close()

    result = doctor._probe_local_schema({"SPRINTCTL_DB": str(path)})

    assert result["status"] == "current"
    assert result["recovered_from"] == {
        "recovered_at": "2026-08-15T00:00:00Z",
        "source_repo_id": "sprintctl-remote",
        "reservations_interrupted": 0,
    }


def test_recovery_provenance_reaches_the_text_report_not_only_json():
    """An operator reading plain `doctor` output must see the recovery.

    A recovered database is a new authority instance; if that fact is
    --json-only, the operator most likely to need it is the one least likely
    to see it.
    """
    report = {
        "status": "ok",
        "provenance": {
            "executable": {"version": "0.2.24", "path": "/usr/bin/sprintctl"},
            "package": {"code_version": "0.2.24", "metadata_version": "0.2.24"},
            "source": {"present": False, "version": None},
        },
        "backend": {
            "environment_mode": "local", "resolved_mode": "local", "repo_id": "sprintctl",
            "repo_source": "marker", "marker": None, "url_configured": False,
        },
        "extras": {"remote": {"enabled": True}, "served": {"enabled": True}},
        "schema": {
            "backend": "local", "expected_version": 22, "actual_version": 22, "status": "current",
            "recovered_from": {
                "recovered_at": "2026-08-15T00:00:00Z",
                "source_repo_id": "sprintctl-remote",
                "reservations_interrupted": 3,
            },
        },
        "findings": [],
    }

    text = doctor.render_text(report)

    assert "recovered: from=sprintctl-remote at=2026-08-15T00:00:00Z" in text
    assert "reservations_interrupted=3" in text

    report["schema"]["recovered_from"] = None
    assert "recovered:" not in doctor.render_text(report)


def _current_served_profile(tmp_path, monkeypatch):
    from sprintctl.backend import ServedProfile

    cred_path = tmp_path / "cred"
    cred_path.write_text("token-value\n", encoding="utf-8")
    cred_path.chmod(0o600)
    profile = ServedProfile(
        name="workstation-vuoro-shared",
        endpoint="https://vuoro-shared.example/",
        credential_ref=f"file:{cred_path}",
        expected_environment="vuoro-shared",
        source_path=tmp_path / "profile.json",
    )
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(
        doctor._served,
        "catalog_operation_names",
        lambda served_profile: set(doctor._SERVED_EXPECTED_OPERATIONS),
    )
    return profile


def test_probe_served_backend_reports_the_authenticated_actor(tmp_path, monkeypatch):
    """agentops #2422: doctor names the actor the server binds reservations to."""
    profile = _current_served_profile(tmp_path, monkeypatch)
    calls = []

    def _identity(served_profile, *, repo_id):
        calls.append(repo_id)
        return {"repo_id": repo_id, "actor": "workstation-vuoro"}

    monkeypatch.setattr(doctor._served, "identity_current", _identity)

    result = doctor._probe_served_backend({}, profile, repo_id="agentops")

    assert calls == ["agentops"]
    assert result["status"] == "current"
    assert result["authenticated_actor"] == "workstation-vuoro"
    assert result["identity_error"] is None
    text = doctor.render_text(
        {
            "status": "ok",
            "provenance": {
                "executable": {"version": "0.3.6", "path": "/bin/sprintctl"},
                "package": {"code_version": "0.3.6", "metadata_version": "0.3.6"},
                "source": {"present": False},
            },
            "extras": {"remote": {"enabled": False}, "served": {"enabled": True}},
            "backend": {
                "environment_mode": "served", "resolved_mode": "served", "repo_id": "agentops",
                "repo_source": "marker", "marker": None, "url_configured": False,
            },
            "schema": result,
            "findings": [],
        }
    )
    assert "identity: actor=workstation-vuoro" in text


def test_probe_served_backend_identity_failure_does_not_change_status(tmp_path, monkeypatch):
    profile = _current_served_profile(tmp_path, monkeypatch)

    def _reject(served_profile, *, repo_id):
        raise _Rejected("repo-not-authorized", 403)

    monkeypatch.setattr(doctor._served, "identity_current", _reject)

    result = doctor._probe_served_backend({}, profile, repo_id="agentops")

    assert result["status"] == "current"
    assert result["error"] is None
    assert result["authenticated_actor"] is None
    assert result["identity_error"] == "the server answered HTTP 403"


def test_probe_served_backend_skips_identity_without_a_repository(tmp_path, monkeypatch):
    profile = _current_served_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(
        doctor._served, "identity_current",
        lambda *_a, **_k: pytest.fail("identity must not be invoked without a repo"),
    )

    result = doctor._probe_served_backend({}, profile)

    assert result["authenticated_actor"] is None
    assert result["identity_error"] == "repository is unresolved"


class _Rejected(RuntimeError):
    """The shape of vuoro_client's InvocationRejectedError."""

    def __init__(self, code, status_code):
        super().__init__(f"{code}: refused")
        self.code, self.status_code = code, status_code


class _HttpRefusal(RuntimeError):
    """The shape of an httpx.HTTPStatusError from a refused handshake or catalog read."""

    def __init__(self, status_code, body):
        super().__init__(f"Client error {status_code}")

        def read_json():
            if body is None:
                raise ValueError("not JSON")
            if isinstance(body, Exception):
                raise body
            return body

        self.response = type("Response", (), {"status_code": status_code, "json": staticmethod(read_json)})()


_REVOKED_BODY = {"error": {"code": "identity-revoked", "message": "expired or revoked"}}


@pytest.mark.parametrize("stage", ["catalog_operation_names", "identity_current"])
@pytest.mark.parametrize("error, code, expected_exit", [
    (TimeoutError("late"), "served-unreachable", 3),
    (ConnectionRefusedError("refused"), "served-unreachable", 3),
    (_HttpRefusal(503, None), "served-unreachable", 3),
    (_Rejected("identity-required", 401), "served-not-authenticated", 4),
    (_HttpRefusal(401, None), "served-not-authenticated", 4),
    (_HttpRefusal(401, {"detail": "no"}), "served-not-authenticated", 4),
    (_Rejected("identity-revoked", 401), "served-credential-revoked", 5),
    (_HttpRefusal(401, _REVOKED_BODY), "served-credential-revoked", 5),
    (_Rejected("repo-unauthorized", 403), "served-repository-unauthorized", 6),
    (_Rejected("authority-required", 403), "served-check-failed", 1),
    (_HttpRefusal(500, None), "served-check-failed", 1),
    (_HttpRefusal(500, _REVOKED_BODY), "served-check-failed", 1),
    (_HttpRefusal(401, RecursionError("nested")), "served-not-authenticated", 4),
    (RuntimeError("something new"), "served-check-failed", 1),
])
def test_doctor_gives_each_served_failure_its_own_finding_and_exit(
    tmp_path, monkeypatch, runner, stage, error, code, expected_exit
):
    profile = _current_served_profile(tmp_path, monkeypatch)

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(doctor._served, "identity_current", lambda *_a, **_k: {"actor": "a", "repo_id": "agentops"})
    monkeypatch.setattr(doctor._served, stage, fail)
    schema = doctor._probe_served_backend({}, profile, repo_id="agentops")
    facts = _fixture("doctor-current.json")
    facts["schema"] = schema
    report = doctor.evaluate_facts(facts)

    assert [f["code"] for f in report["findings"]] == [code]
    assert report["findings"][0]["message"]
    assert schema["authenticated_actor"] is None
    monkeypatch.setattr(doctor, "collect_report", lambda: report)
    result = runner.invoke(cli, ["doctor"])
    assert result.exit_code == expected_exit
    assert code in result.output


def test_doctor_reports_an_incomplete_catalog_and_still_proves_the_identity(tmp_path, monkeypatch):
    profile = _current_served_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(
        doctor._served, "catalog_operation_names",
        lambda _: set(doctor._SERVED_EXPECTED_OPERATIONS) - {"work.item.create"},
    )
    monkeypatch.setattr(doctor._served, "identity_current", lambda *_a, **_k: {"actor": "owner", "repo_id": "agentops"})
    facts = _fixture("doctor-current.json")
    facts["schema"] = doctor._probe_served_backend({}, profile, repo_id="agentops")
    report = doctor.evaluate_facts(facts)
    assert [f["code"] for f in report["findings"]] == ["served-catalog-incomplete"]
    assert report["findings"][0]["message"].endswith(": work.item.create")
    assert facts["schema"]["authenticated_actor"] == "owner"
    assert doctor.exit_code(report) == 7


_SECRET = "hunter2-private-repository"


def _client_errors():
    errors = pytest.importorskip("vuoro_client.errors")
    from json import JSONDecodeError

    refused = errors.InvocationRejectedError
    return [
        (refused("repo-unauthorized", f"{_SECRET} only", status_code=403), "the server answered HTTP 403 repo-unauthorized"),
        (refused("identity-revoked", _SECRET, status_code=401), "the server answered HTTP 401 identity-revoked"),
        (refused(_SECRET, _SECRET, status_code=401), "the server answered HTTP 401"),
        (refused("transport-error", _SECRET, status_code=503), "the server answered HTTP 503"),
        (errors.ClientIncompatibleError(f"profile expects environment '{_SECRET}'"),
         "the server and this client do not fit together; check the profile's environment and the installed "
         "versions (ClientIncompatibleError)"),
        (JSONDecodeError(_SECRET, _SECRET, 0), "the server's answer could not be used (JSONDecodeError)"),
    ]


@pytest.mark.parametrize("stage", ["catalog_operation_names", "identity_current"])
@pytest.mark.parametrize("index", range(6))
def test_doctor_repeats_nothing_the_client_or_server_wrote(tmp_path, monkeypatch, stage, index):
    """With the client's own exceptions: it puts server text and profile values in them."""
    error, message = _client_errors()[index]
    profile = _current_served_profile(tmp_path, monkeypatch)

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(doctor._served, "identity_current", lambda *_a, **_k: {"actor": "a", "repo_id": "agentops"})
    monkeypatch.setattr(doctor._served, stage, fail)
    result = doctor._probe_served_backend({}, profile, repo_id="agentops")
    assert [c["message"] for c in result["conditions"]] == [message]
    assert _SECRET not in json.dumps(result)


@pytest.mark.parametrize("answer", [
    {"actor": "owner", "repo_id": "other"}, {"actor": "owner"}, {"repo_id": "agentops"},
    *({"actor": actor, "repo_id": "agentops"} for actor in (None, "", " ", 7, "a\x1b[2J")), {}])
def test_doctor_does_not_accept_an_answer_that_proves_nothing(tmp_path, monkeypatch, answer):
    profile = _current_served_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(doctor._served, "identity_current", lambda *_a, **_k: answer)
    result = doctor._probe_served_backend({}, profile, repo_id="agentops")
    assert result["authenticated_actor"] is None
    assert [c["code"] for c in result["conditions"]] == ["served-check-failed"]


def test_all_served_checks_share_one_deadline(tmp_path, monkeypatch):
    import threading
    import time

    profile = _current_served_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(doctor, "SERVED_PROBE_SECONDS", 0.2)
    release = threading.Event()
    monkeypatch.setattr(doctor._served, "identity_current", lambda *_a, **_k: release.wait(30))
    started = time.monotonic()
    try:
        result = doctor._probe_served_backend({}, profile, repo_id="agentops")
    finally:
        release.set()
    assert time.monotonic() - started < 10
    assert [c["code"] for c in result["conditions"]] == ["served-unreachable"]
    assert "within 0.2 seconds" in result["identity_error"]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="served mode requires Python 3.12+")
def test_a_blocked_name_lookup_does_not_hold_the_process(tmp_path):
    pytest.importorskip("vuoro_client")
    credential = tmp_path / "credential"
    credential.write_text("token")
    credential.chmod(0o600)
    profile = _write_served_profile(tmp_path / "profile.json", credential_ref=f"file:{credential}")
    (tmp_path / ".sprintctl").mkdir()
    (tmp_path / ".sprintctl" / "backend.json").write_text(json.dumps({"backend": "served", "repo_id": "agentops"}))
    script = (
        "import socket, time\n"
        "from sprintctl import cli, doctor\n"
        "doctor.SERVED_PROBE_SECONDS = 1\n"
        "socket.getaddrinfo = lambda *a, **k: time.sleep(40)\n"
        "cli.cli(['doctor', '--json'])\n"
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPRINTCTL_")} | {
        "SPRINTCTL_BACKEND": "served", "SPRINTCTL_VUORO_PROFILE": str(profile), "SPRINTCTL_DB": str(tmp_path / "none.db"),
        "SPRINTCTL_DEBUG": "1", "PYTHONPATH": str(Path(doctor.__file__).parents[1])}
    started = time.monotonic()
    result = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert time.monotonic() - started < 25
    assert result.returncode == 3, result.stderr
    assert "served-unreachable" in [f["code"] for f in json.loads(result.stdout)["findings"]]


def test_debug_output_still_shows_the_doctors_served_calls(tmp_path, monkeypatch, runner):
    """The probe has its own thread, and Click finds the invocation's state per thread."""
    from types import SimpleNamespace

    profile = _current_served_profile(tmp_path, monkeypatch)

    async def invoke(*_args, **_kwargs):
        return {"actor": "a", "repo_id": "agentops"}

    def identity(*_args, **_kwargs):
        import asyncio
        from sprintctl import debug_diagnostics

        return asyncio.run(debug_diagnostics.observe_invoke(
            SimpleNamespace(invoke=invoke), "work.identity.current", {}))

    monkeypatch.setattr(doctor._served, "identity_current", identity)
    collect = doctor.collect_report

    def report():
        facts = collect(cwd=tmp_path, environ={"SPRINTCTL_DB": str(tmp_path / "none.db")})
        doctor._probe_served_backend({}, profile, repo_id="agentops")
        return facts

    monkeypatch.setattr(doctor, "collect_report", report)
    result = runner.invoke(cli, ["doctor"], env={"SPRINTCTL_DEBUG": "1"})
    assert "work.identity.current status=ok" in result.stderr


def test_a_later_report_does_not_end_the_process_for_an_earlier_check(tmp_path, monkeypatch, runner):
    import threading

    release = threading.Event()
    earlier = threading.Thread(target=release.wait, args=(30,), daemon=True)
    earlier.start()
    monkeypatch.setattr(doctor, "_unfinished", [earlier])
    monkeypatch.setattr(doctor.os, "_exit", lambda code: pytest.fail(f"ended the process with {code}"))
    try:
        result = runner.invoke(cli, ["doctor", "--json"], env={"SPRINTCTL_DB": str(tmp_path / "none.db")})
    finally:
        release.set()
    assert json.loads(result.output)["schema_version"] == "sprintctl-doctor/v1"
