"""Per-repository configuration for authority-command rollout.

The configuration is fixed below ``.sprintctl`` and defaults to ``off``.
This module selects rollout behavior only; it does not arbitrate or apply any
authority command.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import stat
import tempfile
from typing import Callable, Iterable, Mapping
from uuid import UUID

from . import backend, outbox


AUTHORITY_COMMAND_CONFIG_VERSION = 1
_STATE_DIRECTORY_NAME = ".sprintctl"
_CONFIG_FILENAME = "authority-command.json"
_OUTBOX_FILENAME = "authority-command-outbox.db"
_TERMINAL_DIRECTORY_NAME = "authority-terminal-decisions"


class AuthorityCommandConfigError(ValueError):
    """The repository authority-command configuration is malformed or unsafe."""


class AuthorityCommandMode(StrEnum):
    """How authority commands participate in the rollout."""

    OFF = "off"
    SHADOW = "shadow"
    ENFORCE = "enforce"


@dataclass(frozen=True, slots=True)
class AuthorityCommandPaths:
    repo_root: Path
    state_dir: Path
    config_path: Path
    outbox_path: Path
    terminal_dir: Path


@dataclass(frozen=True, slots=True)
class AuthorityCommandConfig:
    mode: AuthorityCommandMode | str = AuthorityCommandMode.OFF
    version: int = AUTHORITY_COMMAND_CONFIG_VERSION

    def __post_init__(self) -> None:
        try:
            mode = AuthorityCommandMode(self.mode)
        except (TypeError, ValueError) as exc:
            raise AuthorityCommandConfigError(
                "authority command mode must be off, shadow, or enforce"
            ) from exc
        if self.version != AUTHORITY_COMMAND_CONFIG_VERSION:
            raise AuthorityCommandConfigError(
                "unsupported authority command config version; "
                f"expected {AUTHORITY_COMMAND_CONFIG_VERSION}"
            )
        object.__setattr__(self, "mode", mode)

    def to_dict(self) -> dict[str, object]:
        return {"version": self.version, "mode": self.mode.value}


@dataclass(frozen=True, slots=True)
class AuthorityCommandStatus:
    config: AuthorityCommandConfig
    configured: bool
    paths: AuthorityCommandPaths

    @property
    def mode(self) -> AuthorityCommandMode:
        return self.config.mode

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode.value,
            "configured": self.configured,
            "repo_root": str(self.paths.repo_root),
            "config_path": str(self.paths.config_path),
            "outbox_path": str(self.paths.outbox_path),
        }


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _validated_repo_root(repo_root: Path) -> Path:
    resolved = repo_root.resolve()
    if not resolved.is_dir():
        raise AuthorityCommandConfigError(
            f"authority command repo root is not a directory: {repo_root}"
        )
    return resolved


def _validated_paths(repo_root: Path) -> AuthorityCommandPaths:
    root = _validated_repo_root(repo_root)
    state_dir = root / _STATE_DIRECTORY_NAME
    resolved_state = state_dir.resolve()
    if not _is_within(resolved_state, root):
        raise AuthorityCommandConfigError(
            f"authority command state directory must remain under {root}: {state_dir}"
        )
    paths = AuthorityCommandPaths(
        repo_root=root,
        state_dir=state_dir,
        config_path=state_dir / _CONFIG_FILENAME,
        outbox_path=state_dir / _OUTBOX_FILENAME,
        terminal_dir=state_dir / _TERMINAL_DIRECTORY_NAME,
    )
    for path in (paths.config_path, paths.outbox_path, paths.terminal_dir):
        if not _is_within(path.resolve(), resolved_state):
            raise AuthorityCommandConfigError(
                f"authority command path must remain under {state_dir}: {path}"
            )
    return paths


def authority_command_paths(
    *,
    cwd: Path | None = None,
    repo_root: Path | None = None,
) -> AuthorityCommandPaths:
    if repo_root is None:
        resolved_root, _repo_id, _marker = backend.resolve_repo_identity(cwd)
        if resolved_root is None:
            raise AuthorityCommandConfigError(
                "cannot resolve a repository for authority command configuration"
            )
        repo_root = resolved_root
    return _validated_paths(repo_root)


def _parse_config(path: Path) -> AuthorityCommandConfig:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuthorityCommandConfigError(
            f"invalid authority command config {path}: cannot be read as JSON ({type(exc).__name__})"
        ) from exc
    if not isinstance(raw, dict):
        raise AuthorityCommandConfigError(
            f"invalid authority command config {path}: expected an object"
        )
    expected = {"version", "mode"}
    unknown = set(raw) - expected
    missing = sorted(expected - set(raw))
    if unknown or missing:
        details = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if unknown:
            # A name is not repeated: anything may have been pasted there.
            details.append(f"{len(unknown)} unknown field(s); only mode and version are allowed")
        raise AuthorityCommandConfigError(
            f"invalid authority command config {path}: " + "; ".join(details)
        )
    return AuthorityCommandConfig(mode=raw["mode"], version=raw["version"])


def load_authority_command_config(paths: AuthorityCommandPaths) -> AuthorityCommandConfig:
    expected = _validated_paths(paths.repo_root)
    if paths != expected:
        raise AuthorityCommandConfigError(
            "authority command paths must be derived from the repo root"
        )
    if not paths.config_path.exists():
        return AuthorityCommandConfig()
    if not paths.config_path.is_file():
        raise AuthorityCommandConfigError(
            f"authority command config is not a regular file: {paths.config_path}"
        )
    return _parse_config(paths.config_path)


def authority_command_status(
    *,
    cwd: Path | None = None,
    repo_root: Path | None = None,
) -> AuthorityCommandStatus:
    paths = authority_command_paths(cwd=cwd, repo_root=repo_root)
    return AuthorityCommandStatus(
        config=load_authority_command_config(paths),
        configured=paths.config_path.exists(),
        paths=paths,
    )


def set_authority_command_mode(
    mode: AuthorityCommandMode | str,
    *,
    cwd: Path | None = None,
    repo_root: Path | None = None,
) -> AuthorityCommandStatus:
    config = AuthorityCommandConfig(mode=mode)
    paths = authority_command_paths(cwd=cwd, repo_root=repo_root)
    outbox.make_private_directory(paths.state_dir)
    paths = _validated_paths(paths.repo_root)
    payload = json.dumps(config.to_dict(), sort_keys=True, indent=2) + "\n"
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{_CONFIG_FILENAME}.",
        dir=paths.state_dir,
        text=True,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, paths.config_path)
        directory_fd = os.open(paths.state_dir, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()
    return authority_command_status(repo_root=paths.repo_root)


def _canonical_event_id(event_id: str | UUID) -> str:
    try:
        canonical = str(UUID(str(event_id)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise AuthorityCommandConfigError(
            "authority event_id must be a UUID"
        ) from exc
    if str(event_id) != canonical:
        raise AuthorityCommandConfigError(
            "authority event_id must be a canonical UUID"
        )
    return canonical


def _terminal_path(paths: AuthorityCommandPaths, event_id: str | UUID) -> Path:
    expected = _validated_paths(paths.repo_root)
    if paths != expected:
        raise AuthorityCommandConfigError("authority command paths must be derived from the repo root")
    canonical_event_id = _canonical_event_id(event_id)
    path = paths.terminal_dir / f"{canonical_event_id}.json"
    if not _is_within(path.resolve(), paths.terminal_dir.resolve()):
        raise AuthorityCommandConfigError("authority terminal path must remain under its fixed directory")
    return path


def _require_private(path: Path, *, directory: bool) -> None:
    try:
        metadata = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise AuthorityCommandConfigError(
            f"cannot inspect authority state path {path}: {exc}"
        ) from exc
    expected_kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_kind(metadata.st_mode):
        kind = "directory" if directory else "file"
        raise AuthorityCommandConfigError(
            f"authority state path is not a regular {kind}: {path}"
        )
    expected_mode = 0o700 if directory else 0o600
    actual_mode = stat.S_IMODE(metadata.st_mode)
    # A directory under a setgid parent inherits S_ISGID. That bit only makes
    # new entries inherit the directory's group; it grants no group or other
    # access, so a 02700 directory is exactly as private as 0700. Tolerate that
    # one bit on directories only; every permission bit must still match, and
    # setuid/sticky (or setgid on a file) are still refused.
    checked_mode = actual_mode & ~stat.S_ISGID if directory else actual_mode
    if checked_mode != expected_mode:
        raise AuthorityCommandConfigError(
            f"authority state path has unsafe permissions {actual_mode:04o}; "
            f"expected {expected_mode:04o}: {path}\n"
            "Another account may have been able to change it. Check its content, then run:\n"
            f"    chmod {expected_mode:o} {shlex.quote(str(path))}"
        )


def mark_terminal_authority_decision(
    paths: AuthorityCommandPaths, *, event_id: str | UUID, outcome: str,
    served_decision: Mapping[str, object] | None = None,
    quarantine_reason: str | None = None,
) -> None:
    """Durably acknowledge a direct terminal response without altering outbox.

    The producer log is immutable.  This local receipt lets sync skip a
    command that was already conclusively accepted or rejected, while an
    unknown transport outcome has no receipt and remains replayable.
    """
    if outcome not in {
        "accepted", "rejected", "absent-from-served-ledger", "quarantined-divergent-stream",
    }:
        raise AuthorityCommandConfigError(
            "terminal authority outcome must be accepted, rejected, absent-from-served-ledger, "
            "or quarantined-divergent-stream"
        )
    if outcome == "absent-from-served-ledger" and served_decision is not None:
        raise AuthorityCommandConfigError("an absent served record cannot carry a served decision")
    if outcome == "quarantined-divergent-stream":
        if not isinstance(quarantine_reason, str) or not quarantine_reason.strip():
            raise AuthorityCommandConfigError("a quarantined stream requires a non-empty reason")
        if served_decision is not None:
            raise AuthorityCommandConfigError("a quarantined stream cannot carry a served decision")
    elif quarantine_reason is not None:
        raise AuthorityCommandConfigError("only a quarantined stream may carry a quarantine reason")
    path = _terminal_path(paths, event_id)
    outbox.make_private_directory(paths.state_dir)
    outbox.make_private_directory(paths.terminal_dir)
    _require_private(paths.terminal_dir, directory=True)
    payload_value: dict[str, object] = {
        "event_id": _canonical_event_id(event_id), "outcome": outcome,
    }
    if served_decision is not None:
        # Durable local recovery evidence, never an authority decision of its
        # own.  The served decision remains authoritative.
        payload_value["served_decision"] = dict(served_decision)
    if quarantine_reason is not None:
        payload_value["quarantine_reason"] = quarantine_reason.strip()
    payload = json.dumps(payload_value, sort_keys=True) + "\n"
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=paths.terminal_dir, text=True)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload); handle.flush(); os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        directory_fd = os.open(paths.terminal_dir, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary.exists():
            temporary.unlink()


def archive_terminal_authority_outbox(
    paths: AuthorityCommandPaths, *, origin_stream_id: str, reason: str,
    verify: Callable[[sqlite3.Connection], None] | None = None,
) -> Path:
    """Archive a fully-terminal authority outbox and start a new stream.

    A copy of the whole SQLite database is retained under ``.sprintctl``.  The
    producer write lock is held from ``verify`` until the records are gone from
    the live outbox, so no append can fall between the check and the change.
    ``verify`` must prove every authority command has a terminal local receipt.
    Native intake requests are not part of the stream and stay in the live file.

    Sprintctl 0.32.0 and older renames the live file instead, without taking the
    lock.  The path is therefore checked before every step that relies on it, an
    existing archive is never replaced, and the copy is kept until the published
    archive is known to hold the records.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise AuthorityCommandConfigError("authority stream rollover requires a non-empty reason")
    canonical_stream = _canonical_event_id(origin_stream_id)
    source = paths.outbox_path
    if not source.exists():
        raise AuthorityCommandConfigError("authority outbox does not exist")
    archive = paths.state_dir / f"authority-command-outbox.{canonical_stream}.quarantined.db"
    clearing = False
    conn = copy = None
    opened = _file_identity(source)
    try:
        conn = outbox.open_outbox(source)
        conn.execute("BEGIN IMMEDIATE")
        _require_same_file(source, opened, archive)
        if outbox.get_origin_stream_id(conn) != canonical_stream:
            raise AuthorityCommandConfigError("the authority stream changed; nothing was archived")
        if verify is not None:
            verify(conn)
        # The write lock is held, so no other rollover of this stream is using these.
        for left in interrupted_rollover_copies(paths):
            if left.stream_id == canonical_stream and left.redundant:
                left.remove()
        fd, copy_name = tempfile.mkstemp(prefix=f".{archive.name}.", dir=paths.state_dir)
        os.close(fd)
        copy = Path(copy_name)
        _require_same_file(source, opened, archive)
        _copy_database(source, copy)
        _require_same_file(source, opened, archive)
        if not _is_interrupted_archive(copy, conn):
            raise AuthorityCommandConfigError(
                "the archive copy does not match the outbox; nothing was changed"
            )
        try:
            _publish_archive(copy, archive)
        except FileExistsError:
            if not _is_interrupted_archive(archive, conn):
                aside = archive.with_name(f"{Path(copy_name).name.lstrip('.')}.old")
                raise AuthorityCommandConfigError(
                    f"{archive} already exists and differs from the live outbox. Neither file was "
                    "changed. Move the archive to another name to keep it, then run rollover "
                    f"again:\n    mv -n -- {shlex.quote(str(archive))} {shlex.quote(str(aside))}"
                ) from None
        _write_rollover_manifest(
            paths, archive, canonical_stream, reason, sorted(outbox.damaged_rows(conn).values())
        )
        _sync_directory(paths.state_dir)
        clearing = True
        outbox.start_fresh_stream(conn)
        _require_same_file(source, opened, archive)
        conn.commit()
        # Closing writes the change into the file itself, wherever it now is.
        conn.close()
        if not _is_interrupted_archive(archive, copy):
            # An older rollover renamed the live file in the last instant.
            kept = Path(f"{copy_name}.kept.db")
            os.replace(copy, kept)
            raise AuthorityCommandConfigError(
                f"another rollover replaced {archive} at the same moment. "
                f"Every record of the old stream is in {kept}."
            )
    except (OSError, sqlite3.Error) as exc:
        if not clearing:
            _require_same_file(source, opened, archive)
        raise AuthorityCommandConfigError(
            f"rollover did not finish ({exc}). "
            + (f"Every record is in {archive}. " if clearing else "The live outbox was not changed. ")
            + "It is safe to run rollover again."
        ) from exc
    finally:
        # Closing discards an uncommitted transaction.
        if conn is not None:
            conn.close()
        if copy is not None:
            copy.unlink(missing_ok=True)
    return archive


def _publish_archive(copy: Path, archive: Path) -> None:
    """Give the finished copy its archive name, never replacing an existing file.

    A hard link does that in one step.  Some filesystems have none; there the
    archive is created exclusively and filled.  An interruption then leaves an
    incomplete archive, which the next run reports as differing, and the live
    outbox is still complete.
    """
    try:
        os.link(copy, archive)
        return
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS, errno.EMLINK}:
            raise
    fd = os.open(archive, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as target, copy.open("rb") as source:
        shutil.copyfileobj(source, target)
        target.flush()
        os.fsync(target.fileno())


@dataclass(frozen=True, slots=True)
class RolloverCopy:
    """A hidden working copy that a killed rollover did not remove."""

    path: Path
    stream_id: str
    #: Nothing is lost by removing it: it was read completely, and the live
    #: outbox or the archive holds every record.  An empty file holds nothing.
    redundant: bool
    #: False if any part of it could not be read, so its content is not known.
    readable: bool = True

    @property
    def next_command(self) -> str:
        if self.redundant:
            names = " ".join(shlex.quote(str(p)) for p in self._files())
            return f"rm -- {names}"
        if not self.readable:
            return set_aside_command(*self._files())
        kept = self.path.with_name(f"{self.path.name.lstrip('.')}.kept.db")
        return f"mv -n -- {shlex.quote(str(self.path))} {shlex.quote(str(kept))}"

    def describe(self) -> str:
        state = (
            "holds nothing that is not kept elsewhere" if self.redundant
            else "may hold the only copy of some records; keep it" if self.readable
            else "cannot be read completely and may hold the only copy of some records; keep it"
        )
        return f"An interrupted rollover left {self.path}. It {state}:\n    {self.next_command}"

    def _files(self) -> list[Path]:
        journal = Path(f"{self.path}-journal")
        return [self.path, journal] if journal.exists() else [self.path]

    def remove(self) -> None:
        for path in self._files():
            path.unlink(missing_ok=True)


_ROLLOVER_COPY = re.compile(
    r"\.authority-command-outbox\.([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
    r"\.quarantined\.db\.[a-z0-9_]+"
)


def interrupted_rollover_copies(paths: AuthorityCommandPaths) -> list[RolloverCopy]:
    """Find working copies left by killed rollovers.  Reads only.

    A rollover that is running now also has one.
    """
    found = []
    try:
        names = sorted(os.listdir(paths.state_dir))
    except FileNotFoundError:
        return []
    for name in names:
        match = _ROLLOVER_COPY.fullmatch(name)
        if match is None:
            continue
        path, stream_id = paths.state_dir / name, match[1]
        archive = paths.state_dir / f"authority-command-outbox.{stream_id}.quarantined.db"
        records = read_outbox_file(path)
        empty = path.is_file() and path.stat().st_size == 0
        redundant = empty or (records is not None and any(
            _holds(other, records) for other in (
                read_outbox_file(archive), read_outbox_file(paths.outbox_path, live=True),
            )
        ))
        found.append(RolloverCopy(path, stream_id, redundant, readable=empty or records is not None))
    return found


def _holds(other: list[dict] | None, records: list[dict]) -> bool:
    return other is not None and {tuple(r.items()) for r in records} <= {
        tuple(r.items()) for r in other
    }


def read_outbox_file(path: Path, *, live: bool = False) -> list[dict] | None:
    """Return every record of an outbox file, or ``None`` if any may be missing.

    ``None`` never means empty: a missing, damaged or unfinished file gives no
    evidence of what it held.  Reading creates nothing beside a file that has no
    write-ahead log; the live outbox, and one an old rollover renamed, can.
    """
    try:
        if not path.is_file() or Path(f"{path}-journal").exists():
            return None
        log = Path(f"{path}-wal")
        immutable = not live and not (log.exists() and log.stat().st_size)
        uri = f"{path.resolve().as_uri()}?mode=ro{'&immutable=1' if immutable else ''}"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            if [row[0] for row in conn.execute("PRAGMA quick_check")] != ["ok"]:
                return None
            following = dict(conn.execute("SELECT origin_stream_id,next_origin_seq FROM outbox_stream"))
            records = [dict(row) for row in conn.execute(
                "SELECT * FROM outbox_record ORDER BY origin_stream_id,origin_seq")]
        for stream_id, next_seq in following.items():
            if [r["origin_seq"] for r in records if r["origin_stream_id"] == stream_id] != list(range(1, next_seq)):
                return None
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None
    return records if {r["origin_stream_id"] for r in records} <= set(following) else None


def set_aside_command(*files: Path) -> str:
    """Return the command that moves files out of the doctor's sight, keeping them."""
    directory = shlex.quote(str(files[0].parent / "set-aside"))
    names = " ".join(shlex.quote(str(path)) for path in files)
    return f"mkdir -p -m 700 {directory} && mv -n -- {names} {directory}/"


@dataclass(frozen=True, slots=True)
class ArchivedOutbox:
    """A closed stream's file: its archive, or another copy rollover kept."""

    path: Path
    stream_id: str
    role: str  # "archive" or "kept-copy"
    #: The rollover's own record, for an archive.  It can outlive the archive.
    manifest: Path | None = None


_ARCHIVED_OUTBOX = re.compile(
    r"\.?authority-command-outbox\.([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.(.+)"
)


def archived_outboxes(paths: AuthorityCommandPaths) -> list[ArchivedOutbox]:
    """List every closed stream's file, and every archive that should exist.  Reads only.

    Any name rollover, its printed commands or an operator's rename can give is
    included, except the working copies ``interrupted_rollover_copies`` lists.
    """
    try:
        names = set(os.listdir(paths.state_dir))
    except FileNotFoundError:
        return []
    found = {}
    for name in sorted(names):
        match = _ARCHIVED_OUTBOX.fullmatch(name)
        if match is None or _ROLLOVER_COPY.fullmatch(name) or name.endswith(("-journal", "-wal", "-shm")):
            continue
        stream_id, rest = match.groups()
        archive = f"authority-command-outbox.{stream_id}.quarantined.db"
        if name == archive or name == f"authority-command-outbox.{stream_id}.rollover.json":
            manifest = paths.state_dir / f"authority-command-outbox.{stream_id}.rollover.json"
            found[archive] = ArchivedOutbox(
                paths.state_dir / archive, stream_id, "archive", manifest if manifest.name in names else None)
        elif not rest.startswith("rollover.json"):
            found[name] = ArchivedOutbox(paths.state_dir / name, stream_id, "kept-copy")
    return list(found.values())


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino


def _require_same_file(source: Path, opened: tuple[int, int] | None, archive: Path) -> None:
    if opened is None or _file_identity(source) != opened:
        raise AuthorityCommandConfigError(
            f"another process replaced {source} during this rollover, probably an older sprintctl "
            f"rolling it over. This command changed nothing; look for the records in {archive}."
        )


def _outbox_rows(database: Path | sqlite3.Connection) -> list[tuple]:
    """Return the complete stream and record rows of an outbox."""
    if isinstance(database, Path):
        uri = f"{database.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            return _outbox_rows(conn)
    return [
        tuple(row)
        for query in (
            "SELECT * FROM outbox_stream",
            "SELECT * FROM outbox_record ORDER BY origin_stream_id, origin_seq",
        )
        for row in database.execute(query)
    ]


def _is_interrupted_archive(archive: Path, original: Path | sqlite3.Connection) -> bool:
    """True if the archive holds exactly the records of the original."""
    try:
        return _outbox_rows(archive) == _outbox_rows(original)
    except sqlite3.Error:
        return False


def _copy_database(source: Path, destination: Path) -> None:
    """Durably copy the committed content of a database that is locked for writing."""
    with (
        closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as reader,
        closing(sqlite3.connect(str(destination))) as writer,
    ):
        reader.backup(writer)
        # One self-contained file: nothing left in a write-ahead log.
        writer.execute("PRAGMA journal_mode = DELETE")
    with destination.open("rb") as handle:
        os.fsync(handle.fileno())


def _write_rollover_manifest(
    paths: AuthorityCommandPaths, archive: Path, stream_id: str, reason: str,
    damaged_sequences: list[int],
) -> None:
    _write_state_file(paths, f"authority-command-outbox.{stream_id}.rollover.json", {
        "origin_stream_id": stream_id,
        "archived_outbox": archive.name,
        "reason": reason.strip(),
        # Shown to the operator before closing, so the doctor tells them from later damage.
        "damaged_sequences": damaged_sequences,
    })


def damaged_when_closed(manifest: Path | None, stream_id: str) -> frozenset[int]:
    """Return the sequences that rollover recorded as already damaged."""
    value = _read_state_file(manifest, stream_id)
    found = value.get("damaged_sequences")
    return frozenset(n for n in found if type(n) is int) if isinstance(found, list) else frozenset()


def _delivered_path(paths: AuthorityCommandPaths, stream_id: str) -> Path:
    return paths.state_dir / f"authority-observations.{_canonical_event_id(stream_id)}.delivered.json"


def delivered_observations(paths: AuthorityCommandPaths, stream_id: str) -> frozenset[str]:
    """Return the observations of a stream that a reconciliation found in the served ledger.

    A file that is missing or malformed proves nothing; reconciling writes it again.
    """
    path = _delivered_path(paths, stream_id)
    if path.exists():
        _require_private(path, directory=False)
    found = _read_state_file(path, stream_id).get("event_ids")
    return frozenset(i for i in found if isinstance(i, str)) if isinstance(found, list) else frozenset()


def record_delivered_observations(
    paths: AuthorityCommandPaths, stream_id: str, event_ids: Iterable[str]
) -> None:
    """Keep local proof of delivery, which commands have as receipts, for observations."""
    path = _delivered_path(paths, stream_id)
    # Two reconciliations at once must not drop each other's entries.
    directory_fd = os.open(paths.state_dir, os.O_RDONLY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        _write_state_file(paths, path.name, {
            "origin_stream_id": stream_id,
            "event_ids": sorted(delivered_observations(paths, stream_id) | set(event_ids)),
        })
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _read_state_file(path: Path | None, stream_id: str) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path is not None else None
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) and value.get("origin_stream_id") == stream_id else {}


def _write_state_file(paths: AuthorityCommandPaths, name: str, value: dict[str, object]) -> None:
    target = paths.state_dir / name
    payload = json.dumps(value, sort_keys=True) + "\n"
    fd, temporary_name = tempfile.mkstemp(prefix=f".{name}.", dir=paths.state_dir, text=True)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload); handle.flush(); os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _sync_directory(path: Path) -> None:
    directory_fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def is_terminal_authority_decision(paths: AuthorityCommandPaths, *, event_id: str | UUID) -> bool:
    return terminal_authority_outcome(paths, event_id=event_id) is not None


def terminal_authority_outcome(
    paths: AuthorityCommandPaths, *, event_id: str | UUID,
) -> str | None:
    """Return the validated outcome of a local terminal receipt, if there is one."""
    path = _terminal_path(paths, event_id)
    if not path.exists():
        return None
    _require_private(paths.terminal_dir, directory=True)
    _require_private(path, directory=False)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuthorityCommandConfigError(f"invalid authority terminal receipt {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("event_id") != _canonical_event_id(event_id):
        raise AuthorityCommandConfigError(f"invalid authority terminal receipt {path}")
    outcome = value.get("outcome")
    if outcome not in {"accepted", "rejected", "absent-from-served-ledger", "quarantined-divergent-stream"}:
        raise AuthorityCommandConfigError(f"invalid authority terminal receipt {path}")
    if outcome == "quarantined-divergent-stream":
        if not isinstance(value.get("quarantine_reason"), str) or not value["quarantine_reason"].strip():
            raise AuthorityCommandConfigError(f"invalid authority terminal receipt {path}")
    elif "quarantine_reason" in value:
        raise AuthorityCommandConfigError(f"invalid authority terminal receipt {path}")
    return outcome


__all__ = [
    "AUTHORITY_COMMAND_CONFIG_VERSION",
    "AuthorityCommandConfig",
    "AuthorityCommandConfigError",
    "AuthorityCommandMode",
    "AuthorityCommandPaths",
    "AuthorityCommandStatus",
    "ArchivedOutbox",
    "RolloverCopy",
    "authority_command_paths",
    "authority_command_status",
    "terminal_authority_outcome",
    "archive_terminal_authority_outbox",
    "archived_outboxes",
    "interrupted_rollover_copies",
    "load_authority_command_config",
    "is_terminal_authority_decision",
    "mark_terminal_authority_decision",
    "read_outbox_file",
    "set_aside_command",
    "set_authority_command_mode",
]
