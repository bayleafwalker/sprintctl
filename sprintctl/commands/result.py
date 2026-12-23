"""Offline inspection of owner read artifacts, and export of one item's result packet."""
import hashlib
import json
import os
from pathlib import Path
import tempfile

import click

from .. import accepted_result
from ..result_packet import MAX_BYTES, PacketError, canonical, create_packet, decode, inspect_packet, render_inspection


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
@click.option('--acceptance', type=click.File('rb'), required=True)
@click.option('--continuation', type=click.File('rb'))
@click.option('--source-ref', help='Optional caller-declared, unverified source reference')
@click.option('--output', type=click.Path(dir_okay=False), required=True)
def create(acceptance, continuation, source_ref, output):
    """Create a bounded local read packet; perform no owner or artifact calls."""
    try:
        value = create_packet(_read(acceptance), _read(continuation) if continuation else None,
                              source_ref=source_ref)
        _publish(value, output)
    except (PacketError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(value['packet_sha256'])


def _read_backend(obj, item_id):
    """Read one item from the configured backend. Never writes."""
    from .. import cli_runtime as runtime
    from .. import served

    item_id = runtime._apply_scoped_id(obj, item_id, field='item')
    config = runtime._served_config_or_none(obj)
    if config is None:
        store, backend = runtime._get_store(obj)
        if obj['backend_config'].mode == 'local':
            store.execute('BEGIN')
            try:
                return obj['backend_config'].repo_id, accepted_result.read_store(backend, store, item_id)
            finally:
                store.rollback()
        with backend.repeatable_read_snapshot(store) as snapshot:
            return store.repo_id, accepted_result.read_store(backend, snapshot, item_id)

    def call(read, **values):
        return runtime._run_served('result packet export', read, config.served_profile,
                                   repo_id=config.repo_id, **values)

    def release(digest):
        try:
            return served.read_release(config.served_profile, repo_id=config.repo_id, release_digest=digest)
        except Exception as exc:  # noqa: BLE001 - only the owner's own not-found is an absent record
            if getattr(exc, 'code', None) == 'release-not-found':
                return None
            raise click.ClickException(
                f'served release read failed: {runtime._served_failure_detail(exc)}') from exc

    return config.repo_id, accepted_result.read_served(
        lambda: call(served.read_item, item_id=item_id),
        lambda: call(served.read_item_decisions, item_id=item_id),
        lambda: call(served.reservation_operation, operation='work.read.reservations',
                     arguments={'item_id': item_id, 'active_only': False}), release)


@packet.command('export')
@click.option('--item-id', required=True, help='Item ID or repo#id')
@click.option('--archive', type=click.File('rb'),
              help='Read a customer work archive or restored-source response instead of the backend')
@click.option('--effect', 'effects', type=click.File('rb'), multiple=True,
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
        if archive:
            repo_id, number = backend.parse_scoped_id(item_id, field='item')
            found, *read = accepted_result.read_archive(decode(archive.read(archive_bytes + 1), archive_bytes), number)
            if repo_id not in (None, found):
                raise PacketError(f'the archive is for repository {found!r}')
            repo_id = found
        else:
            repo_id, read = _read_backend(obj, item_id)
        if imported:
            retained = [row for kind, row in read[0]
                        if kind == 'event' and row['event_type'] == accepted_result.IMPORTED_EVENT_TYPE]
            if not retained:
                raise PacketError(f'item {item_id} retains no imported result packet')
            payload = retained[-1]['payload']
            value = (json.loads(payload) if isinstance(payload, str) else payload)['packet']
            accepted_result.validate(value)
        else:
            value = accepted_result.create(repo_id or 'local', *read, effects=[_read(stream) for stream in effects])
        _publish(value, output)
    except (PacketError, OSError, backend.ReferenceParseError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(value['packet_sha256'])


@packet.command('inspect')
@click.argument('input_file', type=click.File('rb'))
@click.option('--expected-sha256', help='Independent expectation; source/independence remains caller responsibility')
@click.option('--artifact', type=click.File('rb'),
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
    click.echo(json.dumps(report, ensure_ascii=True, sort_keys=True) if output_format == 'json' else text)
    if failed:
        raise click.exceptions.Exit(1)
