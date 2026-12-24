"""Offline inspection of owner read artifacts, and export of one item's result packet."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

import click

from .. import accepted_result
from ..result_packet import MAX_BYTES, PacketError, canonical, create_packet, decode, inspect_packet, render_inspection


class _File(click.File):
    """A file option whose error does not repeat the given path."""

    def convert(self, value, param, ctx):
        try:
            return super().convert(value, param, ctx)
        except click.BadParameter as exc:
            raise click.BadParameter('the file could not be opened', ctx=ctx, param=param) from exc


def _read(stream):
    return decode(stream.read(MAX_BYTES + 1))


def _publish(value, output):
    """Publish only complete bytes and refuse overwriting existing evidence."""
    target = Path(output)
    descriptor, temporary = tempfile.mkstemp(prefix='.sprintctl-packet-', dir=target.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, target)
    finally:
        os.unlink(temporary)


@click.group('result')
def result():
    """Export and inspect result packets without importing owner state."""


@result.group('packet')
def packet():
    """Package owner responses; integrity does not authenticate their source."""


@packet.command('create')
@click.option('--acceptance', type=_File('rb'), required=True)
@click.option('--continuation', type=_File('rb'))
@click.option('--source-ref', help='Optional caller-declared, unverified source reference')
@click.option('--output', type=click.Path(dir_okay=False), required=True)
def create(acceptance, continuation, source_ref, output):
    """Create a bounded local read packet; perform no owner or artifact calls."""
    try:
        value = create_packet(_read(acceptance), _read(continuation) if continuation else None,
                              source_ref=source_ref)
        _publish(value, output)
    except (PacketError, OSError) as exc:
        raise click.ClickException(_failure(exc)) from exc
    click.echo(value['packet_sha256'])


def _failure(exc):
    """An operating system message names a path the caller gave; it is not repeated."""
    return f'the output could not be written: {exc.strerror}' if isinstance(exc, OSError) else str(exc)


def _read_backend(obj, repo_id, item_id):
    """Read one item from the configured backend. Never writes."""
    from .. import cli_runtime as runtime
    from .. import served

    if repo_id is not None:
        if obj.get('explicit_repo_id') not in (None, repo_id):
            raise PacketError('--repo-id and --item-id name different repositories')
        obj['explicit_repo_id'] = repo_id
    config = runtime._served_config_or_none(obj)
    if config is None:
        store, backend = runtime._get_store(obj)
        store.execute('BEGIN')
        try:
            return obj['backend_config'].repo_id, accepted_result.read_store(backend, store, item_id)
        finally:
            store.rollback()

    def call(read, *, absent=None, **values):
        try:
            return read(config.served_profile, repo_id=config.repo_id, **values)
        except Exception as exc:  # noqa: BLE001 - only the owner's own not-found is an absent record
            code = getattr(exc, 'code', None)
            if absent is not None and code == absent:
                return None
            # The text of a connection or credential error can hold a secret, so only its kind is shown.
            shown = code if isinstance(code, str) and re.fullmatch('[a-z-]+', code) else type(exc).__name__
            raise click.ClickException(f'the served read failed ({shown}); nothing was exported') from exc

    return config.repo_id, accepted_result.read_served(
        lambda: call(served.read_item, item_id=item_id),
        lambda: call(served.read_item_decisions, item_id=item_id),
        lambda: call(served.reservation_operation, operation='work.read.reservations',
                     arguments={'item_id': item_id, 'active_only': False}),
        lambda digest: call(served.read_release, absent='release-not-found', release_digest=digest))


@packet.command('export')
@click.option('--item-id', required=True, help='Item ID or repo#id')
@click.option('--archive', type=_File('rb'),
              help='Read a customer work archive or restored-source response instead of the backend')
@click.option('--effect', 'effects', type=_File('rb'), multiple=True,
              help='Add a saved effect, effect-attempt or run-evidence owner read; repeatable')
@click.option('--imported', is_flag=True, help='Return the packet that sprint import retained on this item')
@click.option('--output', type=click.Path(dir_okay=False), required=True)
@click.pass_obj
def export(obj, item_id, archive, effects, imported, output):
    """Export one item's records and declared joins as an integrity-bound packet."""
    from .. import backend
    from ..work_archive import MAX_BYTES as archive_bytes

    if imported and (archive or effects):
        raise click.UsageError('--imported returns a retained packet and takes no other source')
    try:
        repo_id, number = backend.parse_scoped_id(item_id, field='item')
        if archive:
            found, *read = accepted_result.read_archive(decode(archive.read(archive_bytes + 1), archive_bytes), number)
            if repo_id not in (None, found):
                raise PacketError('the archive is for a different repository')
            repo_id = found
        else:
            repo_id, read = _read_backend(obj, repo_id, number)
        if imported:
            kept = [row for kind, row in read[0]
                    if kind == 'event' and row['event_type'] == accepted_result.IMPORTED_EVENT_TYPE]
            if not kept:
                raise PacketError(f'item {number} retains no imported result packet')
            value = accepted_result.retained(kept[-1]['payload'])
        else:
            value = accepted_result.create(repo_id or 'local', *read, effects=[_read(stream) for stream in effects])
        _publish(value, output)
    except backend.ReferenceParseError as exc:
        raise click.ClickException('--item-id needs an item ID or repo#id') from exc
    except (PacketError, OSError) as exc:
        raise click.ClickException(_failure(exc)) from exc
    click.echo(value['packet_sha256'])


@packet.command('inspect')
@click.argument('input_file', type=_File('rb'))
@click.option('--expected-sha256', help='Independent expectation; source/independence remains caller responsibility')
@click.option('--artifact', type=_File('rb'),
              help='Check whether an accept Decision in the packet names the digest of this file')
@click.option('--require-closed', is_flag=True, help='Also exit 1 when any join is missing or unknown')
@click.option('--format', 'output_format', type=click.Choice(['text', 'json']), default='text')
def inspect(input_file, expected_sha256, artifact, require_closed, output_format):
    """Inspect local packet content and optional expected canonical digest."""
    try:
        value = _read(input_file)
        if isinstance(value, dict) and value.get('schema') == accepted_result.SCHEMA:
            digest = 'sha256:' + hashlib.file_digest(artifact, 'sha256').hexdigest() if artifact else None
            report = accepted_result.inspect(value, expected_sha256=expected_sha256, artifact_sha256=digest)
            text, failed = accepted_result.render(report), accepted_result.failed(report)
            failed = failed or require_closed and report['closure']['state'] != 'closed'
        elif artifact or require_closed:
            raise PacketError('--artifact and --require-closed need a packet made by result packet export')
        else:
            report = inspect_packet(value, expected_sha256=expected_sha256)
            integrity = report['integrity']
            text = render_inspection(report)
            failed = not integrity['self_consistent'] or integrity['external_expectation'] == 'mismatch'
    except PacketError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(report, sort_keys=True) if output_format == 'json' else text)
    if failed:
        raise click.exceptions.Exit(1)
