"""Best-effort human diagnostics on stderr, only with ``SPRINTCTL_DEBUG=1``.

Local store: the SQL statements a command ran, with timing, then a summary.
Served backend: each operation with its request id, duration, status and catalog
revision, then the local event stream against the served cursor.

Statement text is recorded before SQLite binds parameters, with its string
literals masked. Arguments, messages, URLs, headers and results are never read.
There is no machine-readable diagnostic contract. Elapsed scope is the root
callback through cleanup, including later parsing. Every diagnostic boundary is
isolated from the primary command's outcome.
"""
from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

import click

_STATE_KEY = '_sprintctl_local_debug'
_SCHEMA_READ = 'SELECT version FROM schema_version ORDER BY rowid LIMIT 1'


def _clock_ns() -> int:
    return time.perf_counter_ns()


def _safe_clock() -> int | None:
    try:
        value = _clock_ns()
        return value if type(value) is int and value >= 0 else None
    except Exception:
        return None


def _read_schema(connection) -> int | None:
    cursor = connection.execute(_SCHEMA_READ)
    try:
        row = cursor.fetchone()
    finally:
        cursor.close()
    value = row[0] if row is not None else None
    return value if type(value) is int and value >= 0 else None


def _format_summary(elapsed_ns: int | None, path: str | None, schema: int | None) -> str:
    elapsed = f'{elapsed_ns / 1_000_000:.3f}ms' if elapsed_ns is not None else 'unknown'
    if path is None:
        location = 'unknown'
    else:
        location = json.dumps(path[:256], ensure_ascii=True)
        if len(path) > 256:
            location += ' [truncated]'
    return f'debug local: elapsed={elapsed}; db={location}; schema={schema if schema is not None else "unknown"}'


def _duration(started: int, ended: int) -> str:
    return f'{(ended - started) / 1_000_000:.3f}ms'


# Comments and literals, in the order SQLite would read them. Double-quoted
# text is masked too: SQLite accepts an unknown quoted name as a string.
_LITERAL = re.compile(r"--[^\n]*|/\*.*?(?:\*/|\Z)|'(?:[^']|'')*(?:'|\Z)|\"(?:[^\"]|\"\")*(?:\"|\Z)", re.DOTALL)
_MAX_STATEMENT = 400
_MAX_LINES = 200


def _statement_text(sql: str) -> str:
    masked = _LITERAL.sub(lambda match: "'?'" if match.group()[0] in "'\"" else ' ', sql)
    text = ' '.join(masked.split())
    shown = json.dumps(text[:_MAX_STATEMENT], ensure_ascii=True)
    return shown + ' [truncated]' if len(text) > _MAX_STATEMENT else shown


class _Log:
    """Diagnostic lines of one kind, bounded so a long command stays readable."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.count = 0

    def add(self, line: str) -> None:
        self.count += 1
        if len(self.lines) < _MAX_LINES:
            self.lines.append(line)

    def render(self, kind: str) -> list[str]:
        omitted = self.count - len(self.lines)
        return [*self.lines, *([f'debug {kind}: {omitted} more not shown'] if omitted else [])]


class _TracedCursor(sqlite3.Cursor):
    def _timed(self, method, sql, *args):
        log = getattr(self.connection, 'statement_log', None)
        if log is None:
            return method(sql, *args)
        started = time.perf_counter_ns()
        status = 'failed'
        try:
            result = method(sql, *args)
            status = 'ok'
            return result
        finally:
            try:
                took = _duration(started, time.perf_counter_ns())
                log.add(f'debug sql: {took} {status} {_statement_text(sql)}')
            except Exception:
                pass

    def execute(self, sql, *args):
        return self._timed(super().execute, sql, *args)

    def executemany(self, sql, *args):
        return self._timed(super().executemany, sql, *args)

    def executescript(self, sql, *args):
        return self._timed(super().executescript, sql, *args)


class _TracedConnection(sqlite3.Connection):
    """Every statement goes through a traced cursor; silent until a log is set."""

    statement_log: _Log | None = None

    def cursor(self, factory=_TracedCursor):
        return super().cursor(factory)

    def execute(self, sql, *args):
        return self.cursor().execute(sql, *args)

    def executemany(self, sql, *args):
        return self.cursor().executemany(sql, *args)

    def executescript(self, sql, *args):
        return self.cursor().executescript(sql, *args)


def _token(value: Any) -> str:
    """A short identifier from the owner, or ``unknown`` if it is anything else."""
    if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}', value):
        return value
    return 'unknown'


def _write_summary(text: str) -> None:
    stream = click.get_text_stream('stderr')
    try:
        descriptor = stream.fileno()
    except (AttributeError, io.UnsupportedOperation):
        # In-memory Click/test streams have no descriptor or shutdown flush.
        click.echo(text, file=stream)
    else:
        # Do not leave buffered text for interpreter shutdown to flush again:
        # a closed pipe must not turn a successful command into exit 120.
        os.write(descriptor, (text + '\n').encode('ascii'))


class _Invocation:
    def __init__(self) -> None:
        self.started = _safe_clock()
        self.captured = False
        self.excluded = False
        self.path: str | None = None
        self.schema: int | None = None
        self.statements = _Log()
        self.operations = _Log()
        self.served: Any = None
        self.finishing = False

    def capture(self, connection, path: Path | None) -> None:
        context = click.get_current_context(silent=True)
        while context is not None:
            if context.params.get('project_path') is not None:
                self.excluded = True
                return
            context = context.parent
        if self.captured:
            return
        self.captured = True
        try:
            self.path = str(path.resolve())
        except Exception:
            pass
        try:
            self.schema = _read_schema(connection)
        except Exception:
            pass
        if isinstance(connection, _TracedConnection):
            connection.statement_log = self.statements

    def finish(self) -> None:
        self.finishing = True
        if self.operations.count:
            try:
                stream = _stream_line(self.served)
                _write_summary('\n'.join([*self.operations.render('served'), stream]))
            except Exception:
                pass
        if not self.captured or self.excluded:
            return
        ended = _safe_clock()
        elapsed = None
        if self.started is not None and ended is not None and ended >= self.started:
            elapsed = ended - self.started
        try:
            summary = _format_summary(elapsed, self.path, self.schema)
            _write_summary('\n'.join([*self.statements.render('sql'), summary]))
        except Exception:
            # A broken diagnostic stream/formatter must not replace an exit,
            # exception, or successful result from the primary command.
            pass


def install(context: click.Context) -> None:
    """Start only when opted in; do not resolve a backend or open storage."""
    try:
        context.obj.pop(_STATE_KEY, None)
        if os.environ.get('SPRINTCTL_DEBUG') != '1':
            return
        state = _Invocation()
        context.obj[_STATE_KEY] = state
        context.call_on_close(state.finish)
    except Exception:
        pass


def capture_local(obj: dict, connection, path: Path | None) -> None:
    """Use only the initialized connection already opened by _get_store."""
    try:
        state = obj.get(_STATE_KEY)
        if isinstance(state, _Invocation):
            state.capture(connection, path)
    except Exception:
        pass


def connect_options(obj: dict) -> dict[str, Any]:
    """Connection arguments for a store this invocation opens; none unless debugging."""
    return {'factory': _TracedConnection} if isinstance(obj.get(_STATE_KEY), _Invocation) else {}


def note_served(obj: dict, config: Any) -> None:
    """Remember which served repository the stream reading is about."""
    state = obj.get(_STATE_KEY)
    if isinstance(state, _Invocation):
        state.served = config


def _active_state() -> _Invocation | None:
    context = click.get_current_context(silent=True)
    obj = context.find_root().obj if context is not None else None
    state = obj.get(_STATE_KEY) if isinstance(obj, dict) else None
    return state if isinstance(state, _Invocation) and not state.finishing else None


async def observe_invoke(client: Any, operation: str, arguments: dict[str, Any], **kwargs: Any) -> Any:
    """``client.invoke``, recorded when debugging. The call itself is unchanged
    except that its request id is chosen here so that it can be shown."""
    state = _active_state()
    if state is None:
        return await client.invoke(operation, arguments, **kwargs)
    request_id = kwargs.setdefault('request_id', str(uuid.uuid4()))
    started = time.perf_counter_ns()
    status = 'interrupted'
    try:
        result = await client.invoke(operation, arguments, **kwargs)
        status = 'ok'
        return result
    except Exception as exc:
        # A rejection code is an identifier; the message may quote the input.
        code = getattr(exc, 'code', None)
        status = f'rejected:{_token(code)}' if code is not None else f'failed:{type(exc).__name__}'
        raise
    finally:
        try:
            took = _duration(started, time.perf_counter_ns())
            # The client keeps the catalog it validated the call against.
            catalog = getattr(client, '_catalog', None)
            revision = catalog.get('revision') if isinstance(catalog, dict) else None
            state.operations.add(
                f'debug served: {took} {_token(operation)} status={status} '
                f'request={_token(request_id)} catalog={_token(revision)}'
            )
        except Exception:
            pass


def _stream_line(config: Any) -> str:
    """The local producer stream against the served cursor for that stream.

    Reads the outbox read-only, and asks the owner only when there is one: a
    single extra ``work.read.records`` request of one row.
    """
    from . import authority_doctor, backend, served, sync

    if config is None:
        return 'debug stream: unknown (no served repository)'
    paths = sync.repository_sync_paths()
    if backend.resolve_repo_identity()[1] != config.repo_id:
        return 'debug stream: unknown (this directory belongs to another repository)'
    local = authority_doctor.local_snapshot(paths.outbox_path)
    if local['status'] != 'pass':
        return f"debug stream: unknown ({local['reason']})"
    head = local['next_origin_seq'] - 1
    cursor = None
    try:
        cursors = served.read_records(
            config.served_profile, repo_id=config.repo_id, after_offset=0, limit=1
        )['stream_high_water']
        # The owner lists a stream once it has accepted a record from it.
        cursor = cursors.get(local['stream_id'], 0)
    except Exception:
        pass
    if type(cursor) is not int:
        return f'debug stream: local={head} served=unknown lag=unknown'
    return f'debug stream: local={head} served={cursor} lag={head - cursor}'
