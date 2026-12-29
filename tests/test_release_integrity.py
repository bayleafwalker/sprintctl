import os
import re
from pathlib import Path
import subprocess
import sys
import tomllib

from sprintctl import CLI_CAPABILITIES, __version__
from sprintctl import doctor
from sprintctl.cli import cli


ROOT = Path(__file__).resolve().parents[1]


class TestReleaseIntegrity:
    def test_cli_version_option_reports_package_version(self, runner, db_path):
        result = runner.invoke(cli, ["--version"])
        assert result.exit_code == 0, result.output
        assert __version__ in result.output
        assert "sprintctl, version" in result.output

    def test_pyproject_console_script_points_to_cli_entrypoint(self):
        with (ROOT / "pyproject.toml").open("rb") as fh:
            pyproject = tomllib.load(fh)
        assert pyproject["project"]["scripts"]["sprintctl"] == "sprintctl.cli:cli"

    def test_served_extra_uses_digest_pinned_released_client_wheel(self):
        with (ROOT / "pyproject.toml").open("rb") as fh:
            pyproject = tomllib.load(fh)
        requirement, = pyproject["project"]["optional-dependencies"]["served"]
        assert "vuoro-client-v0.1.8/vuoro_client-0.1.8-py3-none-any.whl" in requirement
        assert "sha256=41237d59d2503498f5b994048bc3b466186cff8c2cfde2b49bbbea0198409405" in requirement
        assert "git+" not in requirement

    def test_remote_schema_cutover_is_a_minor_release_past_0_8(self):
        """0.8.0 is tagged against remote schema 17; a runtime whose minimum
        is 18 cannot serve a schema-17 authority, so it is 0.9.0 or later.
        0.10.0 keeps schema 18; it is a minor release because the adapter
        catalog changed (agentops#2539, agentops#2540). 0.10.1 is a patch:
        served runtime connection recovery (#2110), no catalog or schema change.
        Schema 19 (agentops#2541, the effect-intent store) raises the minimum
        the same way schema 18 did, so the next release is a coordinated
        cutover and a minor release past 0.10.1.  Schema 20 (agentops#2525,
        run continuation) raises it again; 19 and 20 ship together in 0.11.0.
        Schema 21 binds protected raw artifacts and work Releases; its strict
        floor requires 0.13.1. Patch 0.13.2 exposes the existing explicit
        Release contract through the served API without changing schema 21.
        Minor 0.14.0 adds typed native reservation replay, also on schema 21.
        Patch 0.14.2 adds proposal intake and pins evidence credentials without catalog changes.
        Minor 0.15.0 adds bound proposal causal admission on the same schema21.
        Patch 0.15.1 adds its offline carrier without further catalog changes.
        Minor 0.16.0 adds read-only evidence evaluation on the same schema21.
        Minor 0.17.0 adds authenticated cooperative attempt facts and schema22.
        Minor 0.18.0 adds read-only declared-effect preview on the same schema22.
        Minor 0.19.0 adds correlated run invocation receipts and schema23,
        the verification lookup index (schema24) and the agent directory and
        inbox (schema25). Minor 0.20.0 adds schema26 (run resolution facts and
        structured approvals) and schema27 (run-scoped delegation), raising the
        strict floor in a coordinated owner migration. Minor 0.21.0 adds the
        served invocation handshake and offline inspection on the same schema27.
        Minor 0.22.0 adds exact evidence and bounded parking reads. Candidate
        0.23.0 adds schema28 operator-request storage and served operations.
        Candidate 0.24.0 bounds session-note writes and predecessor-context pages
        on schema28. Candidate 0.25.0 is the schema29 lease-basis cutover.
        Minor 0.26.0 adds the authoritative continuation read on schema29.
        Published 0.27.0 adds principal continuation receipts and schema30.
        Minor 0.28.0 adds the read-only, nonauthorizing work-currentness
        observation and schema31's single delegation-operation admission.
        A schema29 owner reaches31 through the existing30 receipt migration,
        then the31 currentness constraint migration. Current source adds
        schema32 recipient consent, schema33 delivery storage, and schema34
        adjunct v2 capability revisions. Minor 0.32.0 adds operator request attention,
        deferral and clearing. Minor 0.33.0 makes authority stream recovery explicit
        and minor 0.34.0 stops work that depends on a withdrawn or rejected item
        while preserving the schema35
        owner and 32-through-35 runtime compatibility contract. Minor 0.35.0
        adds schema36 historical import storage and schema37 dependencies between
        repositories, schema38 maintenance decision instants, and accepts 32 through 38.
        Minor 0.36.0 expires attempt authorizations and 0.37.0 adds independent checks, on the same schemas.
        Minor 0.38.0 adds the overlap report and appended history, and 0.39.0 task authoring for
        agents and effect state reads, on the same schemas."""
        from sprintctl import pg_migrations

        with (ROOT / "pyproject.toml").open("rb") as fh:
            pyproject = tomllib.load(fh)
        assert pyproject["project"]["version"] == __version__ == "0.39.0"
        assert pyproject["tool"]["sprintctl"]["remote-schema-version"] == 38
        assert pg_migrations.MINIMUM_SCHEMA_VERSION == 32
        assert pg_migrations.CURRENT_SCHEMA_VERSION == 38

    def test_release_contract_names_this_version(self):
        """The tag workflow validates the wheel against RELEASE_VERSION; a
        stale one is how v0.7.4 failed to release."""
        text = (ROOT / "verification" / "validate_release_contract.py").read_text()
        assert f'RELEASE_VERSION = "{__version__}"' in text

    def test_pyproject_doctor_capabilities_match_runtime(self):
        with (ROOT / "pyproject.toml").open("rb") as fh:
            pyproject = tomllib.load(fh)
        settings = pyproject["tool"]["sprintctl"]
        assert pyproject["project"]["version"] == __version__
        assert sorted(settings["capabilities"]) == sorted(CLI_CAPABILITIES)
        assert settings["sqlite-schema-version"] == doctor.SQLITE_SCHEMA_VERSION
        assert settings["remote-schema-version"] == doctor.REMOTE_SCHEMA_VERSION

    def test_help_lists_current_resume_surface(self, runner, db_path):
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0, result.output
        for command in ("doctor", "usage", "handoff", "next-work", "session", "git-context", "reservation", "maintain"):
            assert command in result.output

    def test_module_entrypoint_exposes_cli_help(self, db_path):
        env = os.environ.copy()
        env["SPRINTCTL_DB"] = str(db_path)
        result = subprocess.run(
            [sys.executable, "-m", "sprintctl", "--help"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "Usage: python -m sprintctl" in result.stdout
        for command in ("doctor", "usage", "handoff", "next-work", "session", "git-context", "reservation", "maintain"):
            assert command in result.stdout

    def test_module_entrypoint_reports_package_version(self, db_path):
        env = os.environ.copy()
        env["SPRINTCTL_DB"] = str(db_path)
        result = subprocess.run(
            [sys.executable, "-m", "sprintctl", "--version"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert __version__ in result.stdout
        assert "sprintctl, version" in result.stdout

    def test_module_entrypoint_usage_lists_next_work_explain(self, db_path):
        env = os.environ.copy()
        env["SPRINTCTL_DB"] = str(db_path)
        result = subprocess.run(
            [sys.executable, "-m", "sprintctl", "usage"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        # `usage` is generated from the Click tree: one line per command path.
        assert re.search(r"^  next-work  .*\[--explain\]", result.stdout, re.M)
        assert re.search(r"^  session resume  .*\[--json\]", result.stdout, re.M)

    def test_module_entrypoint_next_work_help_includes_explain(self, db_path):
        env = os.environ.copy()
        env["SPRINTCTL_DB"] = str(db_path)
        result = subprocess.run(
            [sys.executable, "-m", "sprintctl", "next-work", "--help"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "--explain" in result.stdout

    def test_usage_reference_lists_current_contract_commands(self, runner, db_path):
        result = runner.invoke(cli, ["usage"])
        assert result.exit_code == 0, result.output
        assert f"sprintctl v{__version__}" in result.output
        for command, flags in (
            ("doctor", ("--json",)),
            ("usage", ("--context", "--sprint-id", "--json")),
            ("handoff", ("--sprint-id", "--output", "--events", "--format json|text", "--dry-run")),
            ("next-work", ("--sprint-id", "--json", "--explain")),
            ("session resume", ("--sprint-id", "--json")),
            ("git-context", ()),
            ("sprint show", ("--id", "--detail", "--watch", "--interval", "--json")),
            ("item list", ("--sprint-id", "--track", "--status", "--fzf", "--limit", "--all", "--json")),
            ("event add", ("--sprint-id", "--actor", "--item-id")),
            ("event log", ("--sprint-id", "--actor")),
            ("takeup take", ("--sprint-id", "--actor", "--instance-id", "--context")),
            ("takeup release", ("--sprint-id", "--actor")),
            ("status", ("--json", "--all")),
        ):
            match = re.search(rf"^  {re.escape(command)}  ((?:.*\n      .*)*|.*)$", result.output, re.M)
            assert match, f"usage lacks {command}"
            for flag in flags:
                assert flag in match.group(0), f"usage {command} lacks {flag}"
