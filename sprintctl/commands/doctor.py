"""Diagnostic command registration extracted from :mod:`sprintctl.cli`."""

import click

from .. import doctor as _doctor


@click.command("doctor")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit deterministic JSON diagnostics")
def doctor_cmd(as_json: bool) -> None:
    """Diagnose install provenance, extras, backend config, and schema compatibility.

    In served mode this also proves that the server accepts the credential for
    this repository and offers the operations sprintctl needs.

    Exit codes: 0 healthy or warnings only; 3 server unreachable; 4 not
    authenticated; 5 credential revoked or expired; 6 credential does not cover
    this repository; 7 catalog lacks required operations; 1 any other error.
    """
    report = _doctor.collect_report()
    click.echo(_doctor.dumps(report) if as_json else _doctor.render_text(report))
    code = _doctor.exit_code(report)
    _doctor.leave_unfinished_checks(code)
    if code:
        raise click.exceptions.Exit(code)


def register(root: click.Group) -> None:
    root.add_command(doctor_cmd)
