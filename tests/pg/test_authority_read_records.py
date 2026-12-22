"""The served ledger page and its cursors against real owner storage."""

from contextlib import closing

import psycopg
from psycopg.rows import dict_row

from sprintctl import outbox
from sprintctl.application import WorkApplication
from tests.pg._shared import PG_MARKS, _PG_URL, pg
from tests.test_work_application import _context

pytestmark = PG_MARKS


def test_reading_on_from_the_last_offset_covers_an_overtaking_cursor(
    store, tmp_path, monkeypatch
):
    """A commit between the two statements puts the cursor ahead of the page.

    ``authority reconcile`` relies on both halves: the overtaking is real, and
    a later read from the last offset returns every record the cursor covers.
    """
    with closing(outbox.open_outbox(tmp_path / "producer.db")) as producer:
        record = outbox.append_observation(
            producer, event_type="work.completed", actor="owner", payload={"item": "test"}
        )
    app = WorkApplication.postgres(store)
    read_cursors = pg.list_ingest_stream_high_water

    def commit_then_read(target):
        monkeypatch.setattr(pg, "list_ingest_stream_high_water", read_cursors)
        with psycopg.connect(_PG_URL, row_factory=dict_row) as conn:
            pg.ingest_records(pg.PgStore(conn, store.repo_id), [record])
        return read_cursors(target)

    monkeypatch.setattr(pg, "list_ingest_stream_high_water", commit_then_read)
    arguments = {"after_offset": 0, "limit": 250}
    first = app.invoke("work.read.records", arguments, _context())
    assert first["records"] == []
    assert first["stream_high_water"] == {record.origin_stream_id: 1}

    second = app.invoke("work.read.records", arguments, _context())
    assert [row["record"]["event_id"] for row in second["records"]] == [record.event_id]
