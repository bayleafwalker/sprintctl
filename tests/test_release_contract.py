from __future__ import annotations

import re
from pathlib import Path

import pytest

from verification.validate_release_contract import (
    _adapter_requirement,
    _locked_adapter_requirement,
    _validate_adapter_pin,
    validate_wheel,
)

ROOT = Path(__file__).parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release-sprintctl.yaml"
GATEWAY_WORKFLOW = ROOT / ".github" / "workflows" / "gateway-admission.yml"


def test_adapter_dependency_is_an_immutable_github_wheel_pin() -> None:
    requirement = _adapter_requirement()
    lock_url, lock_digest = _locked_adapter_requirement()
    digest = _validate_adapter_pin(requirement)

    assert requirement.split("#", 1)[0] == lock_url
    assert digest == lock_digest
    assert len(digest) == 64


def _assert_release_workflow(workflow: str) -> None:
    assert 'tags:\n      - "v*"' in workflow
    assert "workflow_dispatch" not in workflow
    assert "pypi" not in workflow.lower()
    assert "gh release upload" not in workflow
    assert "--clobber" not in workflow
    assert "uv publish" not in workflow
    assert "attestations: write" in workflow
    assert "contents: write" in workflow
    assert "id-token: write" in workflow


def _assert_release_order(workflow: str) -> None:
    assert workflow.count('"3.11"') == 1
    assert workflow.count('"3.12"') == 2
    assert workflow.count("uv build --wheel") == 1
    assert workflow.count("uses: actions/attest@v4") == 1
    assert "needs: [tests, gateway-admission, historical-import-integration]" in workflow
    historical_job = workflow.split("  historical-import-integration:", 1)[1].split("\n  publish:", 1)[0]
    assert "uses: ./.github/workflows/historical-import-integration.yml" in historical_job

    gateway_job = workflow.split("  gateway-admission:", 1)[1].split("\n  publish:", 1)[0]
    assert "uses: ./.github/workflows/gateway-admission.yml" in gateway_job
    gateway_job = GATEWAY_WORKFLOW.read_text(encoding="utf-8")
    assert 'python-version: "3.12"' in gateway_job
    assert "--frozen --extra dev --extra remote --extra gateway-test" in gateway_job
    assert "tests/test_served_onboarding.py" in gateway_job
    assert "vuoro_service.gateway_identity" in gateway_job
    assert "tests/test_recipient_admission_adapter.py" in gateway_job
    assert "test_private_adapter_rechecks_gateway_expiry_after_owner_lock_wait" in gateway_job
    assert "test_signed_delivery_replay_convergence_auth_and_restricted_read" in gateway_job
    assert "test_invalid_signed_admission_has_no_inbox_or_ledger_effect" in gateway_job
    assert "test_jti_conflict_rolls_back_message_counter_delivery_and_key" in gateway_job
    assert "test_authority_read_age_is_rechecked_after_waiting_on_jti_uniqueness" in gateway_job
    assert "test_historical_replay_rechecks_gateway_expiry_after_request_lock_wait" in gateway_job
    assert "pg-cleanup-report-check.py" in gateway_job
    # The private receiver node now includes the unsupported-receiver
    # continuation fallback as a second case. Keep the exact count and the
    # zero-skip/deselect gate independent of the production workflow script.
    assert r"\b13 passed\b" in gateway_job
    assert "expected exactly 13 passed recipient-delivery cases" in gateway_job
    assert "zero skipped or deselected cases" in gateway_job
    assert "-m 'pg and gateway_admission'" not in gateway_job
    recipient_delivery_nodes = re.findall(
        r"tests/pg/test_recipient_binding\.py::([A-Za-z0-9_]+)", gateway_job
    )
    assert (
        "tests/pg/test_private_delivery_receiver.py::"
        "test_signed_gateway_delivery_and_private_owner_readback"
    ) in gateway_job
    assert recipient_delivery_nodes == [
        "test_signed_delivery_replay_convergence_auth_and_restricted_read",
        "test_invalid_signed_admission_has_no_inbox_or_ledger_effect",
        "test_current_v1_declaration_cannot_receive_resolution_notification",
        "test_schema32_remains_compatible_but_private_delivery_fails_closed",
        "test_concurrent_same_logical_delivery_converges_on_one_message",
        "test_jti_conflict_rolls_back_message_counter_delivery_and_key",
        "test_authority_read_age_is_rechecked_after_waiting_on_jti_uniqueness",
        "test_historical_replay_rechecks_gateway_expiry_after_request_lock_wait",
        "test_private_adapter_rechecks_gateway_expiry_after_owner_lock_wait",
    ]

    sync = workflow.index("uv sync --frozen --extra dev")
    full_suite = workflow.index("uv run pytest -q")
    build = workflow.index("uv build --wheel --out-dir dist")
    validation = workflow.index("verification/validate_release_contract.py")
    attestation = workflow.index("uses: actions/attest@v4")
    release_create = workflow.index('gh release create "$tag"')
    release_publish = workflow.index('gh release edit "$GITHUB_REF_NAME"')
    assert sync < full_suite < build < validation < attestation < release_create
    assert release_create < release_publish
    assert "--verify-tag" in workflow
    assert '"$wheel"' in workflow


def test_release_workflow_is_tag_only_github_only_and_attested() -> None:
    _assert_release_workflow(WORKFLOW.read_text(encoding="utf-8"))


def test_release_workflow_has_two_python_gates_and_one_gated_build() -> None:
    _assert_release_order(WORKFLOW.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "broken",
    [
        lambda workflow: workflow.replace(
            "uv sync --frozen --extra dev", "uv sync --frozen"
        ),
        lambda workflow: workflow.replace(
            "uv run pytest -q", "uv run pytest tests/test_release_contract.py"
        ),
        lambda workflow: workflow.replace(
            "          uv build --wheel --out-dir dist\n",
            "          uv build --wheel --out-dir dist\n"
            "          uv build --wheel --out-dir dist\n",
        ),
        lambda workflow: workflow.replace("            --verify-tag \\\n", ""),
        lambda workflow: workflow.replace(
            '            "$wheel"\n', '            --clobber "$wheel"\n'
        ),
        lambda workflow: workflow.replace("  contents: write", "  contents: read"),
        lambda workflow: workflow.replace("  id-token: write", "  id-token: read"),
        lambda workflow: workflow.replace(
            "needs: [tests, gateway-admission, historical-import-integration]", "needs: [tests, historical-import-integration]"
        ),
        lambda workflow: workflow.replace(
            "needs: [tests, gateway-admission, historical-import-integration]",
            "needs: [tests, gateway-admission]",
        ),
    ],
    ids=(
        "partial-sync",
        "partial-suite",
        "second-build",
        "missing-verify-tag",
        "clobber-release-asset",
        "read-only-release-permission",
        "read-only-attestation-permission",
        "release-without-gateway-admission-gate",
        "release-without-historical-import-gate",
    ),
)
def test_release_workflow_contract_rejects_regressions(broken) -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    with pytest.raises((AssertionError, ValueError)):
        mutated = broken(workflow)
        _assert_release_workflow(mutated)
        _assert_release_order(mutated)


@pytest.mark.skipif(
    not list((ROOT / "dist").glob("*.whl")),
    reason="release wheel is built by the release workflow",
)
def test_built_wheel_satisfies_release_contract() -> None:
    wheels = sorted((ROOT / "dist").glob("*.whl"))
    assert len(wheels) == 1
    validate_wheel(wheels[0], tag=f"v{wheels[0].name.split('-')[1]}")
