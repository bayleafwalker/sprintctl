"""The printed recovery guidance, followed against the real owner application."""

from __future__ import annotations

import pytest

import sprintctl.cli as cli_module
from sprintctl import backend
from sprintctl.application import WorkApplication

from tests._authority_guidance_walk import STUCK_STATES, _records, assert_stream_works, walk
from tests.pg._shared import PG_MARKS, pg
from tests.test_served_authority_sync import _configure_served_repo
from tests.test_work_application import _context

pytestmark = PG_MARKS

# The other states need a ledger that lost records, which the owner cannot produce.
FRESH_LEDGER_STATES = [
    name for name, (_kinds, high_water, _held) in STUCK_STATES.items() if high_water == 0
]


@pytest.mark.parametrize("state", FRESH_LEDGER_STATES)
def test_following_the_printed_guidance_unblocks_a_real_stream(
    runner, store, tmp_path, monkeypatch, state
):
    # The served facade is replaced below, so its Python floor does not apply.
    monkeypatch.setattr(backend, "SERVED_MIN_PYTHON", (3, 11))
    _configure_served_repo(tmp_path, monkeypatch)
    app = WorkApplication.postgres(store)

    def serve(name, operation, *arguments):
        def call(_profile, *, repo_id=None, idempotency_key=None, **values):
            context = _context(actor="worker", idempotency_key=idempotency_key)
            return app.invoke(operation, {k: values[k] for k in arguments if k in values}, context)
        monkeypatch.setattr(cli_module._served, name, call)

    serve("read_records", "work.read.records", "after_offset", "limit")
    serve("read_decisions", "work.read.decisions", "after_offset", "limit")
    serve("batch_apply", "work.batch.apply", "records")
    serve("identity_current", "work.identity.current")
    monkeypatch.setattr(cli_module._served, "batch_record_types", lambda *a, **k: ())
    _records(tmp_path, *STUCK_STATES[state][0])

    walk(runner, ["sprintctl", "authority", "reconcile"])

    note = assert_stream_works(runner, tmp_path)
    assert note.event_id in [r.record.event_id for r in pg.list_ingested_records(store)]
