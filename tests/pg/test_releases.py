"""PostgreSQL integration tests: Releases (S3 PR2, schema 15).

An execution reservation freezes what it picked up under a content digest, in
the reservation's own transaction.  Release rows are append-only; a revise
decision retires the current release, and decisions default to it.
"""
from __future__ import annotations

import io

import pytest

from sprintctl import authority, db as _db, outbox, releases
from tests.pg._shared import (
    pg,
    pg_migrations,
    PG_MARKS,
    _PG_URL,
    _append_authority_command,
    _uid,
    assert_disposable_connection,
    json,
    uuid,
    psycopg,
    dict_row,
)

pytestmark = PG_MARKS


def _item(store, title=None):
    sprint_id = pg.create_sprint(store, f"Releases-{_uid()}", status="active")
    track_id = pg.get_or_create_track(store, sprint_id, "releases")
    item_id = pg.create_work_item(store, sprint_id, track_id, title or f"item {_uid()}")
    pg.set_work_item_status(store, item_id, "active")
    return item_id


def _reserve(store, item_id, role="execution", **kwargs):
    return pg.reserve(store, item_id, actor="agent", session_id="s1", role=role, **kwargs)


def _edit(backend, store, item_id, description):
    _row, revision = backend.get_work_item_with_edit_revision(store, item_id)
    backend.update_work_item_description(
        store, item_id, description, expected_revision=revision, actor="editor"
    )


class TestReserveFreezesARelease:
    def test_execution_reserve_creates_exactly_one_release_and_is_idempotent(self, store):
        item_id = _item(store)
        pg.add_ref(store, item_id, "doc", "docs/plans/release.md", "plan")
        first = _reserve(store, item_id)
        second = _reserve(store, item_id)
        [release] = pg.list_releases(store, item_id)
        assert first["release_digest"] == second["release_digest"] == release["release_digest"]
        assert release["acceptance_contract"] == {"review_required": True}
        assert release["context_refs"] == [
            {"label": "plan", "ref_type": "doc", "url": "docs/plans/release.md"}
        ]
        item = pg.get_work_item(store, item_id)
        assert release["release_digest"] == releases.release_digest(
            item["aggregate_uuid"], release["item_revision"],
            release["acceptance_contract"], release["context_refs"],
        )
        assert pg.get_release(store, release["release_digest"])["id"] == release["id"]
        assert pg.current_release(store, item_id)["id"] == release["id"]

    def test_declared_write_scope_is_stored_canonically_under_its_own_digest(self, store):
        """agentops#2433: both spellings of a scope are one Release."""
        item_id = _item(store)
        undeclared = _reserve(store, item_id)["release_digest"]
        first = _reserve(store, item_id, acceptance_contract={"write_scope": ["tests/", "src"]})
        second = _reserve(store, item_id, acceptance_contract={"write_scope": ["src", "tests", "src"]})
        assert first["release_digest"] == second["release_digest"] != undeclared
        release = pg.current_release(store, item_id)
        assert release["acceptance_contract"] == {"write_scope": ["src", "tests"]}
        assert release["release_digest"] == releases.release_digest(
            pg.get_work_item(store, item_id)["aggregate_uuid"], release["item_revision"],
            release["acceptance_contract"], release["context_refs"],
        )
        with pytest.raises(ValueError, match="write_scope"):
            _reserve(store, item_id, acceptance_contract={"write_scope": ["../up"]})
        assert len(pg.list_releases(store, item_id)) == 2

    @pytest.mark.parametrize("role", ["verification", "observation"])
    def test_non_execution_reserve_creates_none(self, store, role):
        item_id = _item(store)
        assert _reserve(store, item_id, role=role)["release_digest"] is None
        assert pg.list_releases(store, item_id) == []
        assert pg.current_release(store, item_id) is None

    def test_an_edit_freezes_a_new_release_on_the_next_reserve(self, store):
        item_id = _item(store)
        first = _reserve(store, item_id)["release_digest"]
        _edit(pg, store, item_id, "sharper acceptance criteria")
        second = _reserve(store, item_id)["release_digest"]
        assert first != second
        assert pg.current_release(store, item_id)["release_digest"] == second

    def test_a_stale_queued_request_is_rejected(self, store):
        item_id = _item(store)
        requested_against = pg.item_release_revision(store, item_id)
        _row, edit_revision = pg.get_work_item_with_edit_revision(store, item_id)
        _edit(pg, store, item_id, "changed while the request was queued")
        for basis in (requested_against, edit_revision):
            with pytest.raises(releases.StaleReleaseBasis, match="revision changed"):
                _reserve(store, item_id, expected_revision=basis)
        assert pg.list_releases(store, item_id) == []
        assert pg.list_reservations(store, item_id) == []
        current = pg.item_release_revision(store, item_id)
        frozen = _reserve(store, item_id, expected_revision=current)["release_digest"]
        assert pg.get_release(store, frozen)["item_revision"] == current


class TestReviseAndDecisions:
    def test_revise_then_reserve_creates_a_new_current_release(self, store):
        item_id = _item(store)
        first = _reserve(store, item_id)["release_digest"]
        revise = pg.record_decision(store, item_id, "revise", actor="reviewer")
        assert revise["release_digest"] == first
        assert pg.current_release(store, item_id) is None
        second = _reserve(store, item_id)["release_digest"]
        assert second != first
        current = pg.current_release(store, item_id)
        assert current["release_digest"] == second
        assert current["item_revision"].endswith("@revise:1")

    def test_decision_defaults_to_the_current_release(self, store):
        item_id = _item(store)
        digest = _reserve(store, item_id)["release_digest"]
        pg.set_work_item_status(store, item_id, "done", actor="closer")
        [decision] = pg.list_decisions(store, item_id)
        assert decision["release_digest"] == digest

    def test_decision_refuses_a_foreign_release(self, store):
        item_id = _item(store)
        foreign = _reserve(store, _item(store))["release_digest"]
        for digest in (foreign, "f" * 64):
            with pytest.raises(releases.ReleaseMismatch, match="not a release of item"):
                pg.record_decision(store, item_id, "accept", actor="owner", release_digest=digest)
        assert pg.list_decisions(store, item_id) == []
        assert pg.get_work_item(store, item_id)["status"] == "active"

    def test_authority_decision_command_refuses_a_foreign_release(self, store, tmp_path):
        item_id = _item(store)
        foreign = _reserve(store, _item(store))["release_digest"]
        item = pg.get_work_item(store, item_id)
        producer = outbox.open_outbox(tmp_path / "release-authority.db")
        try:
            command = _append_authority_command(
                producer,
                store,
                record_type="decision.record",
                aggregate_type="item",
                aggregate_uuid=item["aggregate_uuid"],
                basis_revision=authority.item_revision(item),
                payload={"kind": "reject", "rationale": "Review the requested release", "release_digest": foreign},
            )
            refused = authority.arbitrate_command(store, command)
        finally:
            producer.close()
        assert refused.accepted is False
        assert refused.reason_code == "invalid-command"
        assert pg.list_decisions(store, item_id) == []


class TestAppendOnly:
    def test_release_tables_refuse_update_delete_and_truncate(self, store):
        item_id = _item(store)
        digest = _reserve(store, item_id)["release_digest"]
        with store.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO release_commit (repo_id, release_digest, commit_sha) "
                "VALUES (%s, %s, %s)",
                (store.repo_id, digest, "a" * 40),
            )
        store.conn.commit()
        for statement in (
            "UPDATE work_release SET actor = 'x' WHERE repo_id = %s",
            "DELETE FROM work_release WHERE repo_id = %s",
            "UPDATE release_commit SET ref = 'x' WHERE repo_id = %s",
            "DELETE FROM release_commit WHERE repo_id = %s",
            # work_release is FK-referenced, so only its dependent can be
            # truncated without CASCADE; both carry the same trigger.
            "TRUNCATE release_commit",
        ):
            with pytest.raises(psycopg.errors.Error, match="append-only"):
                with store.conn.cursor() as cur:
                    cur.execute(statement, (store.repo_id,) if "%s" in statement else None)
            store.conn.rollback()
        assert [c["commit_sha"] for c in pg.list_release_commits(store, digest)] == ["a" * 40]
        with store.conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT tgname FROM pg_trigger WHERE tgname IN "
                "('work_release_no_truncate', 'release_commit_no_truncate') ORDER BY tgname"
            )
            assert [row["tgname"] for row in cur.fetchall()] == [
                "release_commit_no_truncate", "work_release_no_truncate",
            ]
        store.conn.rollback()

    def test_release_commit_and_reservation_shape_checks(self, store):
        item_id = _item(store)
        digest = _reserve(store, item_id)["release_digest"]
        for statement, params in (
            (
                "INSERT INTO release_commit (repo_id, release_digest, commit_sha) "
                "VALUES (%s, %s, 'NOTHEX')",
                (store.repo_id, digest),
            ),
            (
                "INSERT INTO release_commit (repo_id, release_digest, commit_sha) "
                "VALUES (%s, %s, %s)",
                (store.repo_id, "d" * 64, "a" * 40),
            ),
            (
                "INSERT INTO reservation (repo_id, work_item_id, session_id, actor, role, "
                "release_digest) VALUES (%s, %s, 's', 'a', 'observation', %s)",
                (store.repo_id, item_id, digest),
            ),
        ):
            with pytest.raises(psycopg.errors.IntegrityError):
                with store.conn.cursor() as cur:
                    cur.execute(statement, params)
            store.conn.rollback()


def _refused(store, statement, params, match):
    with pytest.raises(psycopg.errors.Error, match=match):
        with store.conn.cursor() as cur:
            cur.execute(statement, params)
        store.conn.commit()
    store.conn.rollback()


class TestRollingWindow:
    """Writes shaped like a v0.4.1 (schema 14) pod against schema 15 fail loudly."""

    def test_old_pod_execution_reserve_without_a_release_is_refused(self, store):
        item_id = _item(store)
        _refused(
            store,
            "INSERT INTO reservation(repo_id, work_item_id, session_id, actor, role, state, "
            "created_at, last_activity_at, correlation_ref) "
            "VALUES (%s, %s, 's', 'old-pod', 'execution', 'active', now(), now(), NULL)",
            (store.repo_id, item_id),
            "must freeze a release",
        )
        with store.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO reservation(repo_id, work_item_id, session_id, actor, role) "
                "VALUES (%s, %s, 's', 'old-pod', 'observation')",
                (store.repo_id, item_id),
            )
        store.conn.commit()
        assert pg.list_releases(store, item_id) == []

    def test_old_pod_decision_with_a_foreign_or_null_release_is_refused(self, store):
        item_id = _item(store)
        foreign = _reserve(store, _item(store))["release_digest"]
        insert = (
            "INSERT INTO work_decision (repo_id, kind, work_item_id, release_digest, actor) "
            "VALUES (%s, 'revise', %s, %s, 'old-pod')"
        )
        _refused(store, insert, (store.repo_id, item_id, foreign), "not a release of work item")
        _refused(store, insert, (store.repo_id, item_id, "f" * 64), "not a release of work item")
        # No release yet: an unbound decision is still what a decision is.
        with store.conn.cursor() as cur:
            cur.execute(insert, (store.repo_id, item_id, None))
        store.conn.commit()
        _reserve(store, item_id)
        _refused(store, insert, (store.repo_id, item_id, None), "must bind it")
        # The old pod's done path (a direct status write) stays refused too.
        _refused(
            store,
            "UPDATE work_item SET status = 'done' WHERE repo_id = %s AND id = %s",
            (store.repo_id, item_id),
            "terminal decision",
        )

    def test_reservation_cannot_name_another_items_release(self, store):
        item_id = _item(store)
        foreign = _reserve(store, _item(store))["release_digest"]
        _refused(
            store,
            "INSERT INTO reservation(repo_id, work_item_id, session_id, actor, role, "
            "release_digest) VALUES (%s, %s, 's', 'a', 'execution', %s)",
            (store.repo_id, item_id, foreign),
            "reservation_release_item_fk",
        )

    def test_reservation_release_digest_is_immutable(self, store):
        item_id = _item(store)
        reservation = _reserve(store, item_id)
        _edit(pg, store, item_id, "moved on")
        other = _reserve(store, item_id)["release_digest"]
        for value in (None, other):
            _refused(
                store,
                "UPDATE reservation SET release_digest = %s WHERE repo_id = %s AND id = %s",
                (value, store.repo_id, reservation["id"]),
                "release_digest is immutable",
            )
        pg.release_reservation(store, reservation["id"], actor="agent")
        assert pg.get_reservation(store, reservation["id"])["release_digest"] == (
            reservation["release_digest"]
        )


class TestSchema15Migration:
    def test_migrating_14_to_15_is_idempotent(self, pg_test_scope, monkeypatch, store):
        schema = "release_v15_" + uuid.uuid4().hex
        conn = psycopg.connect(_PG_URL, row_factory=dict_row)
        assert_disposable_connection(conn)
        repo_id = pg_test_scope("release-migration")
        try:
            with conn.cursor() as cur:
                cur.execute(f'CREATE SCHEMA "{schema}"')
                cur.execute(f'SET search_path TO "{schema}"')
            conn.commit()
            store = pg.PgStore(conn, repo_id)
            with monkeypatch.context() as patch:
                patch.setattr(pg, "_apply_schema_version_15", lambda cur: None)
                # Schema 21 references the Release table withheld in this fixture.
                patch.setattr(pg, "_apply_schema_version_21", lambda cur: None)
                patch.setattr(pg, "_apply_schema_version_22", lambda cur: None)
                patch.setattr(pg, "_apply_schema_version_23", lambda cur: None)
                patch.setattr(pg, "_apply_schema_version_25", lambda cur: None)
                patch.setattr(pg, "_apply_schema_version_26", lambda cur: None)
                # This fixture intentionally omits newer schema owners; the
                # real schema-28 install is exercised by its dedicated PG gate.
                patch.setattr(pg, "_apply_schema_version_28", lambda cur: None)
                patch.setattr(pg, "_apply_schema_version_29", lambda cur: None)
                from sprintctl import (agent_capability_schema, continuation_receipt_schema,
                                       recipient_binding_schema, recipient_delivery_schema)
                patch.setattr(continuation_receipt_schema, "install", lambda cur: None)
                # Schema 32 depends on the schema 28 request owner withheld here.
                patch.setattr(recipient_binding_schema, "install", lambda cur: None)
                patch.setattr(recipient_delivery_schema, "install", lambda cur: None)
                patch.setattr(agent_capability_schema, "install", lambda cur: None)
                # The intentionally incomplete schema-14 fixture omits the
                # inbox prerequisite used by schema 27's delegation FK.
                from sprintctl import delegation_schema, work_currentness_schema
                patch.setattr(delegation_schema, "install", lambda cur: None)
                patch.setattr(work_currentness_schema, "install", lambda cur: None)
                patch.setattr(pg_migrations, "compatibility_handshake", lambda store: {"compatible": True})
                pg_migrations.migrate_schema(store)
            with conn.cursor() as cur:
                cur.execute("DROP TABLE project_dep")
                store.remote_schema_version = 14
                cur.execute("UPDATE schema_version SET version = 14")
                cur.execute("SELECT to_regclass('work_release') AS relation")
                assert cur.fetchone()["relation"] is None
            conn.commit()
            sprint_id = pg.create_sprint(store, "v14", status="active")
            track_id = pg.get_or_create_track(store, sprint_id, "t")
            item_id = pg.create_work_item(store, sprint_id, track_id, "reserved before 15")
            pg.set_work_item_status(store, item_id, "active")
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO reservation (repo_id, work_item_id, session_id, actor, role) "
                    "VALUES (%s, %s, 's', 'a', 'execution')",
                    (repo_id, item_id),
                )
            conn.commit()

            assert pg_migrations.migrate_schema(store)["applied_versions"] == list(range(15, pg_migrations.CURRENT_SCHEMA_VERSION + 1))
            with conn.cursor() as cur:
                assert recipient_binding_schema.inspect_catalog(cur)["complete"]
                assert recipient_binding_schema.inspect_catalog(cur)["available"]
            with conn.cursor() as cur:
                pg._apply_schema_version_15(cur)
            conn.commit()
            assert pg_migrations.migrate_schema(store)["applied_versions"] == []

            with conn.cursor() as cur:
                cur.execute("SELECT release_digest FROM reservation WHERE repo_id = %s", (repo_id,))
                assert [row["release_digest"] for row in cur.fetchall()] == [None]
                # A legacy execution reservation stays valid and updatable.
                cur.execute(
                    "UPDATE reservation SET state = 'released' WHERE repo_id = %s", (repo_id,)
                )
            conn.commit()
            assert pg.list_releases(store, item_id) == []
            assert _reserve(store, item_id)["release_digest"] is not None
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("SET search_path TO public")
                cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            conn.commit()
            conn.close()


class TestBackendParity:
    def test_sqlite_releases_carry_to_postgres_and_both_freeze_the_same_digest(
        self, pg_test_scope, tmp_path
    ):
        conn = _db.get_connection(tmp_path / "releases.db")
        _db.init_db(conn)
        sid = _db.create_sprint(conn, "Release parity", status="active")
        tid = _db.get_or_create_track(conn, sid, "eng")
        item_id = _db.create_work_item(conn, sid, tid, "parity")
        _db.add_ref(conn, item_id, "pr", "https://example.invalid/pr/1", "pr")
        first = _db.reserve(conn, item_id, actor="agent", session_id="s1")["release_digest"]
        conn.execute(
            "INSERT INTO release_commit (release_digest, commit_sha, ref) VALUES (?, ?, ?)",
            (first, "c" * 40, "refs/heads/feature"),
        )
        conn.commit()
        _db.record_decision(conn, item_id, "revise", actor="reviewer")

        rt_repo_id = pg_test_scope("release-parity")
        buf = io.StringIO()
        pg.export_ndjson(conn, rt_repo_id, buf)
        rt_store = pg.PgStore(conn=psycopg.connect(_PG_URL, row_factory=dict_row), repo_id=rt_repo_id)
        pg.init_db(rt_store)
        try:
            records = [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.strip()]
            counts = pg.import_ndjson(rt_store, records, remap_ids=True)
            assert (counts["work_release"], counts["release_commit"]) == (1, 1)
            [pg_item] = pg.list_work_items(rt_store)
            pg_item_id = pg_item["id"]
            [carried] = pg.list_releases(rt_store, pg_item_id)
            [local] = _db.list_releases(conn, item_id)
            for key in ("release_digest", "item_revision", "acceptance_contract", "context_refs"):
                assert carried[key] == local[key]
            assert [c["commit_sha"] for c in pg.list_release_commits(rt_store, first)] == ["c" * 40]
            reservations = pg.list_reservations(rt_store, pg_item_id, active_only=False)
            assert [r["release_digest"] for r in reservations] == [first]
            [decision] = pg.list_decisions(rt_store, pg_item_id)
            assert decision["release_digest"] == first

            # The revise carried too: neither backend has a current release,
            # and the same next step freezes the same new release on both.
            assert pg.current_release(rt_store, pg_item_id) is None
            assert _db.current_release(conn, item_id) is None
            assert pg.item_release_revision(rt_store, pg_item_id) == _db.item_release_revision(
                conn, item_id
            )
            _edit(_db, conn, item_id, "after review")
            _edit(pg, rt_store, pg_item_id, "after review")
            local_next = _db.reserve(conn, item_id, actor="agent", session_id="s2")
            pg_next = pg.reserve(rt_store, pg_item_id, actor="agent", session_id="s2")
            assert local_next["release_digest"] == pg_next["release_digest"] != first
            assert (
                _db.current_release(conn, item_id)["release_digest"]
                == pg.current_release(rt_store, pg_item_id)["release_digest"]
            )
        finally:
            rt_store.conn.close()
            conn.close()


class TestAcceptanceContractEvidenceObligations:
    """#2446: a Release may declare the evidence it owes; nothing blocks on it."""

    def test_normalize_rejects_a_non_list(self):
        with pytest.raises(ValueError, match="evidence_obligations"):
            releases.normalize_acceptance_contract({"evidence_obligations": "test-run"})

    def test_normalize_rejects_an_empty_string_label(self):
        with pytest.raises(ValueError, match="evidence_obligations"):
            releases.normalize_acceptance_contract({"evidence_obligations": ["test-run", ""]})

    def test_unmet_obligations_empty_list_for_a_release_without_the_key(self, store):
        item_id = _item(store)
        digest = _reserve(store, item_id)["release_digest"]
        pg.record_decision(store, item_id, "accept", actor="owner")
        assert pg.unmet_obligations(store, digest) == []

    def test_unmet_obligations_never_raises_for_an_unknown_digest(self, store):
        assert pg.unmet_obligations(store, "a" * 64) == []

    def test_unmet_obligations_met(self, store):
        item_id = _item(store)
        digest = _reserve(
            store, item_id, acceptance_contract={"evidence_obligations": ["test-run"]}
        )["release_digest"]
        pg.record_decision(
            store, item_id, "accept", actor="owner", evidence_digests=["a" * 64]
        )
        assert pg.unmet_obligations(store, digest) == []

    def test_unmet_obligations_unmet(self, store):
        item_id = _item(store)
        digest = _reserve(
            store, item_id, acceptance_contract={"evidence_obligations": ["test-run", "review"]}
        )["release_digest"]
        decision = pg.record_decision(store, item_id, "accept", actor="owner")
        assert pg.unmet_obligations(store, digest) == [
            {
                "item_id": item_id,
                "decision_id": decision["id"],
                "release_digest": digest,
                "unmet": ["test-run", "review"],
            }
        ]

    def test_unmet_obligations_undeclared(self, store):
        item_id = _item(store)
        digest = _reserve(store, item_id)["release_digest"]
        pg.record_decision(store, item_id, "accept", actor="owner")
        assert pg.unmet_obligations(store, digest) == []

    def test_list_unmet_obligations_reports_only_the_unmet_release(self, store):
        # The pg ``store`` fixture is module-scoped, so scope the report to a
        # sprint of this test's own making; an unfiltered report would also
        # carry the releases the tests above declared.
        sprint_id = pg.create_sprint(store, f"Releases-{_uid()}", status="active")
        track_id = pg.get_or_create_track(store, sprint_id, "releases")

        def _sprint_item(title):
            item_id = pg.create_work_item(store, sprint_id, track_id, f"{title} {_uid()}")
            pg.set_work_item_status(store, item_id, "active")
            return item_id

        met_item = _sprint_item("met")
        met_digest = _reserve(
            store, met_item, acceptance_contract={"evidence_obligations": ["review"]}
        )["release_digest"]
        pg.record_decision(store, met_item, "accept", actor="owner", evidence_digests=["b" * 64])
        unmet_item = _sprint_item("unmet")
        unmet_digest = _reserve(
            store, unmet_item, acceptance_contract={"evidence_obligations": ["review"]}
        )["release_digest"]
        unmet_decision = pg.record_decision(store, unmet_item, "accept", actor="owner")
        undeclared_item = _sprint_item("undeclared")
        _reserve(store, undeclared_item)
        pg.record_decision(store, undeclared_item, "accept", actor="owner")

        report = pg.list_unmet_obligations(store, sprint_id=sprint_id)
        assert report["count"] == 1
        assert report["items"] == [
            {
                "item_id": unmet_item,
                "decision_id": unmet_decision["id"],
                "release_digest": unmet_digest,
                "unmet": ["review"],
            }
        ]
        assert met_digest not in {row["release_digest"] for row in report["items"]}
