"""The review handoff and repository inventory over a PostgreSQL role that cannot write."""

import os
from dataclasses import replace
from types import SimpleNamespace

import pytest

from sprintctl import pg, served
from tests.pg._shared import PG_MARKS, dict_row, psycopg
from tests.pg.test_decisions import _legacy_item
from tests.pg.test_work_lease import _context, _invoke

pytestmark = PG_MARKS

READ_ROLE = "sprintctl_production_probe"


@pytest.fixture
def reader(store, monkeypatch):
    """An application on a role with SELECT and nothing else on work tables."""
    url = os.environ.get("SPRINTCTL_TEST_PG_PRODUCTION_GUARD_URL")
    if not url:
        pytest.skip("SPRINTCTL_TEST_PG_PRODUCTION_GUARD_URL not set")
    with store.conn.cursor() as cur:
        cur.execute(f"GRANT USAGE ON SCHEMA public TO {READ_ROLE}")
        cur.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {READ_ROLE}")
    store.conn.commit()
    conn = psycopg.connect(url, row_factory=dict_row)
    scoped = replace(store, conn=conn)
    monkeypatch.setattr(scoped, "connection_factory", lambda: psycopg.connect(url, row_factory=dict_row))
    try:
        yield scoped
    finally:
        conn.close()
        with store.conn.cursor() as cur:
            cur.execute(f"REVOKE SELECT ON ALL TABLES IN SCHEMA public FROM {READ_ROLE}")
        store.conn.commit()


def _state(store):
    """Row count of every table, and the event high-water mark."""
    with store.conn.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
        counts = {}
        for name in [row["tablename"] for row in cur.fetchall()]:
            cur.execute(f'SELECT COUNT(*) AS n FROM "{name}"')
            counts[name] = cur.fetchone()["n"]
        cur.execute("SELECT MAX(id) AS id, (SELECT last_value FROM event_id_seq) AS seq FROM event")
        high_water = cur.fetchone()
    store.conn.rollback()
    return counts, high_water


def test_review_handoff_needs_no_write_privilege(store, reader, monkeypatch):
    import importlib

    session = importlib.import_module("sprintctl.commands.session")
    from sprintctl import review_handoff

    sprint, track, legacy = _legacy_item(store, "done")
    accepted = pg.create_work_item(store, sprint, track, "accepted")
    pg.set_work_item_status(store, accepted, "active")
    release = pg.reserve(store, accepted, actor="a", session_id="s")["release_digest"]
    pg.create_event(store, sprint, "author", "decision", work_item_id=accepted, payload={"summary": "route"})
    pg.record_decision(store, accepted, "accept", actor="owner", rationale="met",
                       evidence_digests=["ab" * 32], release_digest=release)
    withdrawn = pg.create_work_item(store, sprint, track, "withdrawn")
    pg.record_decision(store, withdrawn, "withdraw", actor="owner", rationale="dropped")
    pg.create_work_item(store, sprint, track, "OPEN_WORK")
    before = _state(store)

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with reader.conn.cursor() as cur:
            cur.execute("INSERT INTO event (repo_id, sprint_id, source_type, actor, event_type) "
                        "VALUES (%s, %s, 'actor', 'x', 'x')", (store.repo_id, sprint))
    reader.conn.rollback()

    monkeypatch.setattr(served, "read_many", lambda _profile, calls, *, repo_id: [
        _invoke(reader, operation, arguments, _context()) for operation, arguments in calls
    ])
    config = SimpleNamespace(mode="served", repo_id=store.repo_id, repo_source="marker",
                             served_profile=SimpleNamespace(endpoint="https://owner.example.invalid"))
    bundle = review_handoff.build_review_bundle(
        repo_id=store.repo_id, backend="served", atomic=False, version="0", generated_at="now",
        **session._served_review_facts(config, sprint),
    )
    rows = {row["id"]: row for row in bundle["items"]}
    assert {ident: row["acceptance"] for ident, row in rows.items()} == {
        legacy: "unknown", accepted: "accepted", withdrawn: "withdrawn",
    }
    assert rows[accepted]["release"]["release_digest"] == release and rows[accepted]["gaps"] == []
    assert [note["summary"] for note in rows[accepted]["decision_notes"]] == ["route"]
    assert "OPEN_WORK" not in review_handoff.render_review_text(bundle)
    assert _state(store) == before


def test_repository_inventory_filters_stored_repositories(store, reader, pg_test_scope):
    pg.create_sprint(store, "Mine", status="active")
    hidden = replace(store, repo_id=pg_test_scope("hidden"))
    pg.create_sprint(hidden, "Hidden", status="active")
    before = _state(store)

    def inventory(allowed):
        context = _context()
        context.identity.authorizes_repo = lambda repo_id: repo_id in allowed
        return [row["repo_id"] for row in _invoke(reader, "work.read.repositories", {}, context)["repositories"]]

    assert inventory({store.repo_id}) == [store.repo_id]
    assert inventory({store.repo_id, hidden.repo_id}) == sorted([store.repo_id, hidden.repo_id])
    assert inventory({store.repo_id, "granted-but-empty"}) == [store.repo_id]
    assert _state(store) == before
