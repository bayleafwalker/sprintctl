"""Rollover must lose nothing to an older sprintctl, an old archive or a full disk.

Sprintctl 0.32.0 renames the live outbox over the archive path without a lock.
``_old_rollover`` does the same at each step of the current rollover.
"""

from __future__ import annotations

import os
import sqlite3

import pytest

from sprintctl import authority_config, outbox

from tests.test_authority_recovery import ACK, _digest, _quarantine, _rollover
from tests.test_authority_retired_records import _append_historical, _append_note
from tests.test_served_authority_sync import _configure_served_repo, _rollout_paths


def _event_ids(path):
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        return [row[0] for row in conn.execute("SELECT event_id FROM outbox_record ORDER BY origin_seq")]
    finally:
        conn.close()


@pytest.fixture
def closed(runner, tmp_path, monkeypatch):
    """A quarantined stream of three records, ready for rollover."""
    _configure_served_repo(tmp_path, monkeypatch)
    records = [_append_note(tmp_path), _append_historical(tmp_path, "claim.renew"), _append_note(tmp_path)]
    stream = records[0].origin_stream_id
    digest = _digest(_quarantine(runner, stream))
    assert _quarantine(runner, stream, "--apply", ACK, digest).exit_code == 0
    paths = _rollout_paths(tmp_path)
    return {
        "paths": paths, "ids": [r.event_id for r in records],
        "archive": paths.state_dir / f"authority-command-outbox.{stream}.quarantined.db",
        "apply": lambda: _rollover(runner, "--apply", ACK, _digest(_rollover(runner))),
    }


def _old_rollover(closed):
    os.replace(closed["paths"].outbox_path, closed["archive"])
    outbox.open_outbox(closed["paths"].outbox_path).close()


def _hook(monkeypatch, target, name, action, *, call=1, after=False):
    original, calls = getattr(target, name), []

    def wrapper(*args, **kwargs):
        calls.append(name)
        if len(calls) == call and not after:
            action()
        result = original(*args, **kwargs)
        if len(calls) == call and after:
            action()
        return result

    monkeypatch.setattr(target, name, wrapper)
    return calls


@pytest.mark.parametrize("target, name, call, after", [
    (authority_config, "_copy_database", 1, False),
    (authority_config, "_copy_database", 1, True),
    (os, "link", 1, False),
    (os, "link", 1, True),
    (outbox, "start_fresh_stream", 1, False),
    (outbox, "start_fresh_stream", 1, True),
])
def test_an_older_rollover_at_any_step_loses_nothing(
    runner, tmp_path, monkeypatch, closed, target, name, call, after
):
    apply = closed["apply"]
    calls = _hook(monkeypatch, target, name, lambda: _old_rollover(closed), call=call, after=after)
    result = apply()
    assert calls, "the hooked step must run"
    assert result.exit_code == 1, result.output
    assert "another process replaced" in result.output
    assert _event_ids(closed["archive"]) == closed["ids"]
    assert _event_ids(closed["paths"].outbox_path) == []
    monkeypatch.undo()
    monkeypatch.chdir(tmp_path)
    assert _append_note(tmp_path).origin_seq == 1


@pytest.mark.parametrize("checkpointed", [False, True])
def test_an_older_rollover_after_the_last_check_leaves_a_complete_copy(
    runner, tmp_path, monkeypatch, closed, checkpointed
):
    """The commit empties the renamed file once its write-ahead log is applied."""
    apply = closed["apply"]
    fresh = outbox.start_fresh_stream

    def start(conn):
        fresh(conn)
        if checkpointed:  # As a large outbox does on its own at commit.
            conn.execute("PRAGMA wal_autocheckpoint = 1")

    monkeypatch.setattr(outbox, "start_fresh_stream", start)
    # Checks: after the lock, before the copy, before publishing, before the commit.
    calls = _hook(monkeypatch, authority_config, "_require_same_file",
                  lambda: os.replace(closed["paths"].outbox_path, closed["archive"]),
                  call=4, after=True)
    result = apply()
    assert len(calls) == 4
    if checkpointed:
        assert result.exit_code == 1, result.output
        [kept] = closed["paths"].state_dir.glob(".*.kept.db")
        assert str(kept) in result.output
        assert _event_ids(kept) == closed["ids"]
    else:
        assert _event_ids(closed["archive"]) == closed["ids"]
    monkeypatch.undo()
    monkeypatch.chdir(tmp_path)
    assert _append_note(tmp_path).origin_seq == 1


def test_an_error_after_an_older_rollover_points_to_the_archive(runner, monkeypatch, closed):
    apply = closed["apply"]

    def locked(*args):
        _old_rollover(closed)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(authority_config, "_copy_database", locked)
    result = apply()
    assert result.exit_code == 1
    assert "another process replaced" in result.output
    assert str(closed["archive"]) in result.output


def test_a_different_existing_archive_stops_rollover_untouched(runner, closed):
    other = sqlite3.connect(closed["archive"])
    outbox.init_outbox(other)
    other.close()
    before = closed["archive"].read_bytes()
    result = closed["apply"]()
    assert result.exit_code == 1
    assert "differs from the live outbox" in result.output
    assert closed["archive"].read_bytes() == before
    assert _event_ids(closed["paths"].outbox_path) == closed["ids"]
    closed["archive"].rename(closed["archive"].with_suffix(".old"))
    assert closed["apply"]().exit_code == 0


def test_an_identical_archive_from_an_interrupted_run_is_kept(runner, monkeypatch, closed):
    apply = closed["apply"]
    with monkeypatch.context() as patch:
        def crash(conn):
            raise KeyboardInterrupt
        patch.setattr(outbox, "start_fresh_stream", crash)
        apply()
    inode = closed["archive"].stat().st_ino
    result = apply()
    assert result.exit_code == 0, result.output
    assert closed["archive"].stat().st_ino == inode
    assert _event_ids(closed["archive"]) == closed["ids"]
    assert _event_ids(closed["paths"].outbox_path) == []


@pytest.mark.parametrize("error", [
    OSError(28, "No space left on device"), sqlite3.OperationalError("database or disk is full"),
])
@pytest.mark.parametrize("step", ["_copy_database", "_write_rollover_manifest"])
def test_a_full_disk_is_reported_and_a_rerun_works(runner, monkeypatch, closed, step, error):
    apply = closed["apply"]
    with monkeypatch.context() as patch:
        def full(*args):
            raise error
        patch.setattr(authority_config, step, full)
        result = apply()
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "The live outbox was not changed. It is safe to run rollover again." in result.output
    assert _event_ids(closed["paths"].outbox_path) == closed["ids"]
    assert apply().exit_code == 0
    assert _event_ids(closed["archive"]) == closed["ids"]
