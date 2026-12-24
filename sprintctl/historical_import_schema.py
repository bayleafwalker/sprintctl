"""Schema 36: isolated, manifest-scoped historical import storage.

No normal Work runtime operation receives the importer role or raw data. The
migration owner installs this store only where the deployment provisioned the
empty ``work_evidence`` namespace and a NOLOGIN importer role. A deployment that
imports no history provisions neither and runs at schema 36 without the store.
All effect authority remains with the ordinary Work owner.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any

from .pg_migrations import RemoteSchemaMigrationError

IMPORT_ROLE_ENV = "SPRINTCTL_WORK_EVIDENCE_IMPORT_ROLE"
RUNTIME_ROLE_ENV = "SPRINTCTL_WORK_RUNTIME_ROLE"
NAMESPACE = "work_evidence"
IMPORT_FUNCTIONS = ("import_historical_material", "historical_import_receipt")
# On work.evidence_item, outside the store: losing the store is then detectable.
INSTALLED_MARKER = "sprintctl-historical-import:installed"
TABLES = (
    "import_policy",
    "historical_manifest",
    "historical_expected",
    "historical_manifest_close",
    "historical_identity",
    "historical_material",
    "historical_receipt",
)
FUNCTIONS = (
    "append_only",
    "guard_work_evidence",
    "guard_work_run",
    "approve_historical_manifest",
    "close_historical_manifest",
    "import_historical_material",
    "historical_import_receipt",
)
EXPECTED_CATALOG_FINGERPRINT = (
    "e765f92fc15ea4ee69881ffb875d9e5b2feb96cbc753dd77d8370ac604c03394"
)


def _need(condition: bool, reason: str) -> None:
    if not condition:
        raise RemoteSchemaMigrationError(reason)


def _rows(cur, query, params=None):
    from psycopg.rows import tuple_row

    prior = cur.row_factory
    try:
        cur.row_factory = tuple_row
        cur.execute(query, params)
        return [list(row) for row in cur.fetchall()]
    finally:
        cur.row_factory = prior


def _role_config() -> tuple[str, str]:
    importer = os.environ.get(IMPORT_ROLE_ENV)
    runtime = os.environ.get(RUNTIME_ROLE_ENV)
    _need(
        all(
            isinstance(v, str) and re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", v)
            for v in (importer, runtime)
        )
        and importer != runtime,
        "schema36 requires explicit distinct importer and runtime role coordinates",
    )
    return importer, runtime


def _role_boundary(
    cur, owner: str, importer: str, runtime: str, *, installing: bool
) -> bool:
    rows = _rows(
        cur,
        """
        SELECT rolname,rolcanlogin,rolinherit,rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls
        FROM pg_catalog.pg_roles WHERE rolname=ANY(%s) ORDER BY rolname
    """,
        ([owner, importer, runtime],),
    )
    roles = {r[0]: r[1:] for r in rows}
    if set(roles) != {owner, importer, runtime}:
        return False
    i = roles[importer]
    if any(i[1:]) or (installing and i[0]):
        return False
    if any(roles[runtime][2:]) or any(roles[owner][2:]):
        return False
    rows = _rows(
        cur,
        """
        SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_auth_members m
                  JOIN pg_catalog.pg_roles r ON r.oid=m.member WHERE r.rolname=%s),
               pg_catalog.pg_has_role(%s,%s,'MEMBER'),
               pg_catalog.pg_has_role(%s,%s,'MEMBER'),
               pg_catalog.has_database_privilege(%s,current_database(),'CREATE'),
               EXISTS(SELECT 1 FROM pg_catalog.pg_namespace n
                  WHERE n.nspname IN ('work','audit') AND
                    (pg_catalog.has_schema_privilege(%s,n.oid,'USAGE') OR
                     pg_catalog.has_schema_privilege(%s,n.oid,'CREATE'))),
               EXISTS(SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                 WHERE n.nspname IN ('work','audit') AND c.relkind IN ('r','p','v','m','f')
                 AND (pg_catalog.has_table_privilege(%s,c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                      OR pg_catalog.has_any_column_privilege(%s,c.oid,'SELECT,INSERT,UPDATE,REFERENCES')))
    """,
        (
            importer,
            runtime,
            importer,
            runtime,
            owner,
            importer,
            importer,
            importer,
            importer,
            importer,
        ),
    )
    return rows == [[False, False, False, False, False, False]]


def _installed_marker(cur) -> bool:
    return _rows(
        cur, "SELECT obj_description(to_regclass('evidence_item'),'pg_class')"
    ) == [[INSTALLED_MARKER]]


def _orphaned_rows(cur) -> bool:
    """Rows that claim to be imported although no storage backs them.

    A restore may have dropped both store and marker, or an older release,
    which does not reserve the kind, may have written them. A role that may read
    only the catalog cannot tell, and must still get a handshake.
    """
    if _rows(cur, "SELECT has_table_privilege(to_regclass('evidence_item'),'SELECT')") != [[True]]:
        return False
    return _rows(
        cur,
        "SELECT EXISTS(SELECT 1 FROM evidence_item "
        "WHERE kind='historical-source/v1' AND collector='historical-import')",
    ) == [[True]]


def install_if_provisioned(cur: Any) -> bool:
    """Install the store when this deployment asks for it; return whether it did.

    Either role coordinate or an existing namespace is a request, and every
    partial or invalid request still refuses. Only a deployment with none of
    them is left without the store.
    """
    namespace = _rows(
        cur, "SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname='work_evidence')"
    ) == [[True]]
    if not (
        namespace or os.environ.get(IMPORT_ROLE_ENV) or os.environ.get(RUNTIME_ROLE_ENV)
    ):
        _need(
            not _orphaned_rows(cur),
            "imported historical evidence exists without its storage; restore it from backup, "
            "or remove the rows if no import ever ran here",
        )
        return False
    state = inspect_catalog(cur)
    if state["available"] and state["complete"]:
        return False
    _need(
        not _installed_marker(cur),
        "installed historical import storage is missing or altered; restore it from backup",
    )
    install(cur)
    return True


def install(cur: Any) -> None:
    """Install canonical storage in the preprovisioned, empty namespace."""
    from psycopg import sql

    importer, runtime = _role_config()
    rows = _rows(
        cur,
        """
        SELECT current_user,session_user,current_schema(),
            (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='work'),
            (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='work_evidence')
    """,
    )
    _need(len(rows) == 1, "schema36 ownership unavailable")
    owner, session, current, work_owner, evidence_owner = rows[0]
    _need(
        owner == session == work_owner == evidence_owner
        and current == "work"
        and owner not in {importer, runtime},
        "schema36 requires direct Work migration owner and preprovisioned work_evidence namespace",
    )
    _need(
        _role_boundary(cur, owner, importer, runtime, installing=True),
        "schema36 importer or runtime role boundary invalid",
    )
    rows = _rows(
        cur,
        """
        SELECT EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='work_evidence'),
               EXISTS(SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='work_evidence'),
               EXISTS(SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace WHERE n.nspname='work_evidence'),
               EXISTS(SELECT 1 FROM pg_trigger t WHERE t.tgname LIKE 'sprintctl_historical_%' AND NOT t.tgisinternal)
    """,
    )
    _need(
        rows == [[False, False, False, False]],
        "schema36 refuses pre-existing historical objects",
    )
    _need(
        not _rows(
            cur,
            """
        SELECT a.grantee FROM pg_namespace n
        CROSS JOIN LATERAL aclexplode(COALESCE(n.nspacl,acldefault('n',n.nspowner))) a
        WHERE n.nspname='work_evidence' AND a.grantee<>n.nspowner
    """,
        ),
        "schema36 preprovisioned namespace has unexpected grants",
    )
    _need(
        _rows(
            cur,
            """
        SELECT obj_description(oid,'pg_namespace') IS NULL FROM pg_namespace WHERE nspname='work_evidence'
    """,
        )
        == [[True]],
        "schema36 refuses pre-existing historical namespace metadata",
    )
    _need(
        _rows(
            cur,
            """
        SELECT EXISTS(SELECT 1 FROM work.evidence_item WHERE kind='historical-source/v1' OR ref LIKE 'historical-material:%')
    """,
        )
        == [[False]],
        "schema36 reserved historical evidence kind/ref already present",
    )
    cur.execute(DDL)
    cur.execute(
        "INSERT INTO work_evidence.import_policy(singleton,importer_role,runtime_role) VALUES (true,%s,%s)",
        (importer, runtime),
    )
    # Explicit grants, no reliance on Work default table privileges.
    cur.execute("REVOKE ALL ON SCHEMA work_evidence FROM PUBLIC")
    cur.execute(
        sql.SQL("REVOKE ALL ON SCHEMA work_evidence FROM {}").format(
            sql.Identifier(runtime)
        )
    )
    cur.execute(
        sql.SQL("GRANT USAGE ON SCHEMA work_evidence TO {}").format(
            sql.Identifier(importer)
        )
    )
    cur.execute("REVOKE ALL ON ALL TABLES IN SCHEMA work_evidence FROM PUBLIC")
    cur.execute("REVOKE ALL ON ALL FUNCTIONS IN SCHEMA work_evidence FROM PUBLIC")
    for role in (runtime, importer):
        cur.execute(
            sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA work_evidence FROM {}").format(
                sql.Identifier(role)
            )
        )
        cur.execute(
            sql.SQL(
                "REVOKE ALL ON ALL FUNCTIONS IN SCHEMA work_evidence FROM {}"
            ).format(sql.Identifier(role))
        )
    cur.execute(
        sql.SQL(
            "GRANT EXECUTE ON FUNCTION work_evidence.import_historical_material(text,integer,text,bytea), work_evidence.historical_import_receipt(text,integer) TO {}"
        ).format(sql.Identifier(importer))
    )
    # Non-secret deployment identity metadata is visible through pg_catalog, so
    # a runtime probe needs no access to private policy/manifest tables.
    cur.execute(
        sql.SQL("COMMENT ON SCHEMA work_evidence IS {}").format(
            sql.Literal(
                json.dumps(
                    {"importer": importer, "runtime": runtime},
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
        )
    )
    cur.execute(
        sql.SQL("COMMENT ON TABLE work.evidence_item IS {}").format(
            sql.Literal(INSTALLED_MARKER)
        )
    )
    checked = inspect_catalog(cur)
    _need(
        checked["complete"] and checked["available"],
        "schema36 historical storage/ACL qualification failed",
    )


def _catalog_content(cur) -> dict:
    queries = {
        "relations": """SELECT c.relname,c.relkind,c.relpersistence,c.relrowsecurity,c.relforcerowsecurity
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='work_evidence' ORDER BY c.relname""",
        "columns": """SELECT c.relname,a.attnum,a.attname,format_type(a.atttypid,a.atttypmod),
            a.attnotnull,pg_get_expr(d.adbin,d.adrelid),a.attidentity,a.attgenerated
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_attribute a ON a.attrelid=c.oid
            LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
            WHERE n.nspname='work_evidence' AND c.relkind='r' AND a.attnum>0 AND NOT a.attisdropped
            ORDER BY c.relname,a.attnum""",
        "constraints": """SELECT c.relname,k.conname,pg_get_constraintdef(k.oid),k.convalidated
            FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='work_evidence' ORDER BY c.relname,k.conname""",
        "indexes": """SELECT c.relname,pg_get_indexdef(c.oid),i.indisvalid,i.indisready
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_index i ON i.indexrelid=c.oid
            WHERE n.nspname='work_evidence' ORDER BY c.relname""",
        "functions": """SELECT p.proname,pg_get_function_identity_arguments(p.oid),pg_get_functiondef(p.oid),
            p.prosecdef,p.provolatile,p.proconfig
            FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='work_evidence' ORDER BY p.proname,pg_get_function_identity_arguments(p.oid)""",
        "triggers": """SELECT n.nspname,c.relname,t.tgname,pg_get_triggerdef(t.oid),t.tgenabled
            FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE NOT t.tgisinternal AND (n.nspname='work_evidence' OR
                (n.nspname='work' AND c.relname IN ('evidence_item','run') AND t.tgname LIKE 'sprintctl_historical_%'))
            ORDER BY n.nspname,c.relname,t.tgname""",
    }
    return {key: _rows(cur, q) for key, q in queries.items()}


def storage_state(storage: dict | None) -> str | None:
    """One word for an operator; None below schema 36."""
    if storage is None:
        return None
    if storage["available"]:
        return "installed" if storage["complete"] else "altered"
    return "not-installed" if storage["complete"] else "missing"


def _absent(cur) -> dict:
    """No store: fine unless this database once had it."""
    return {
        "available": False,
        "complete": not (_installed_marker(cur) or _orphaned_rows(cur)),
        "catalog_fingerprint": None,
    }


def inspect_catalog(cur: Any) -> dict:
    """Read-only exact structural and role ACL check; never reads private rows."""
    rows = _rows(
        cur,
        "SELECT pg_get_userbyid(nspowner),obj_description(oid,'pg_namespace') FROM pg_namespace WHERE nspname='work_evidence'",
    )
    if not rows:
        return _absent(cur)
    owner, description = rows[0]
    content = _catalog_content(cur)
    if not any(content.values()) and description is None:
        return _absent(cur)
    fingerprint = hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    try:
        roles = json.loads(description)
        importer, runtime = roles["importer"], roles["runtime"]
        role_shape = (
            set(roles) == {"importer", "runtime"}
            and isinstance(importer, str)
            and isinstance(runtime, str)
            and len({owner, importer, runtime}) == 3
        )
    except (ValueError, TypeError, KeyError):
        role_shape = False
    acl_ok = False
    if role_shape and _role_boundary(cur, owner, importer, runtime, installing=False):
        # All non-owner grants are exact: importer USAGE and two executes.
        rows = _rows(
            cur,
            """
          SELECT 'namespace',n.nspname,pg_get_userbyid(a.grantee),a.privilege_type,a.is_grantable
          FROM pg_namespace n CROSS JOIN LATERAL aclexplode(COALESCE(n.nspacl,acldefault('n',n.nspowner))) a
          WHERE n.nspname='work_evidence' AND a.grantee<>n.nspowner
          UNION ALL
          SELECT 'relation',c.relname,pg_get_userbyid(a.grantee),a.privilege_type,a.is_grantable
          FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl,acldefault('r',c.relowner))) a
          WHERE n.nspname='work_evidence' AND c.relkind='r' AND a.grantee<>c.relowner
          UNION ALL
          SELECT 'column',c.relname||'.'||att.attname,pg_get_userbyid(a.grantee),a.privilege_type,a.is_grantable
          FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_attribute att ON att.attrelid=c.oid
          CROSS JOIN LATERAL aclexplode(att.attacl) a
          WHERE n.nspname='work_evidence' AND att.attnum>0 AND NOT att.attisdropped AND a.grantee<>c.relowner
          UNION ALL
          SELECT 'function',p.proname,pg_get_userbyid(a.grantee),a.privilege_type,a.is_grantable
          FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
          CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl,acldefault('f',p.proowner))) a
          WHERE n.nspname='work_evidence' AND a.grantee<>p.proowner
        """,
        )
        expected = {
            ("namespace", NAMESPACE, importer, "USAGE", False),
            *(
                ("function", name, importer, "EXECUTE", False)
                for name in IMPORT_FUNCTIONS
            ),
        }
        ownership = _rows(
            cur,
            """
          SELECT EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                        WHERE n.nspname='work_evidence' AND pg_get_userbyid(c.relowner)<>%s)
              OR EXISTS(SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                        WHERE n.nspname='work_evidence' AND pg_get_userbyid(p.proowner)<>%s)
              OR NOT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname='work' AND pg_get_userbyid(nspowner)=%s)
              OR NOT EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='work' AND c.relname='evidence_item' AND pg_get_userbyid(c.relowner)=%s),
                 pg_catalog.has_schema_privilege(%s,'work_evidence','USAGE'),
                 pg_catalog.has_schema_privilege(%s,'work_evidence','CREATE')
        """,
            (owner, owner, owner, owner, runtime, runtime),
        )
        acl_ok = {tuple(row) for row in rows} == expected and ownership == [
            [False, False, False]
        ]
    return {
        "available": True,
        "complete": fingerprint == EXPECTED_CATALOG_FINGERPRINT and acl_ok,
        "catalog_fingerprint": fingerprint,
        "expected_catalog_fingerprint": EXPECTED_CATALOG_FINGERPRINT,
        "role_boundary": acl_ok,
    }


# pg_temp must stay named, and last, in every function's search_path. When it is
# not named PostgreSQL searches it first for types, so a caller could shadow
# "jsonb" with a temporary domain and run its own code as the function owner.
DDL = r"""
CREATE TABLE work_evidence.import_policy (
  singleton boolean PRIMARY KEY CHECK(singleton),
  importer_role text NOT NULL,
  runtime_role text NOT NULL CHECK(runtime_role<>importer_role)
);
CREATE TABLE work_evidence.historical_manifest (
  manifest_sha256 text PRIMARY KEY CHECK(manifest_sha256 ~ '^[0-9a-f]{64}$'),
  manifest_bytes bytea NOT NULL CHECK(octet_length(manifest_bytes) BETWEEN 1 AND 33554432),
  CHECK(encode(sha256(manifest_bytes),'hex')=manifest_sha256),
  repo_id text NOT NULL, workspace_id text NOT NULL, run_id text NOT NULL,
  importer_role text NOT NULL, approved_by text NOT NULL,
  source_manifest_sha256 text NOT NULL CHECK(source_manifest_sha256 ~ '^[0-9a-f]{64}$'),
  mapping_revision text NOT NULL, importer_build_sha256 text NOT NULL CHECK(importer_build_sha256 ~ '^[0-9a-f]{64}$'),
  review_ref text NOT NULL, item_count integer NOT NULL CHECK(item_count BETWEEN 1 AND 100000),
  approved_at timestamptz NOT NULL, expires_at timestamptz NOT NULL,
  CHECK(expires_at>approved_at AND expires_at<=approved_at+interval '24 hours'),
  UNIQUE(repo_id,run_id),
  FOREIGN KEY(repo_id,run_id) REFERENCES work.run(repo_id,run_id) ON DELETE RESTRICT
);
CREATE TABLE work_evidence.historical_expected (
  manifest_sha256 text NOT NULL REFERENCES work_evidence.historical_manifest ON DELETE RESTRICT,
  ordinal integer NOT NULL CHECK(ordinal>=0),
  content_digest text NOT NULL CHECK(content_digest ~ '^sha256:[0-9a-f]{64}$'),
  event_id text NOT NULL CHECK(event_id ~ '^ad:[0-9A-HJKMNP-TV-Z]{26}$'),
  PRIMARY KEY(manifest_sha256,ordinal),
  UNIQUE(manifest_sha256,content_digest),
  UNIQUE(manifest_sha256,ordinal,content_digest)
);
CREATE TABLE work_evidence.historical_manifest_close (
  manifest_sha256 text PRIMARY KEY REFERENCES work_evidence.historical_manifest ON DELETE RESTRICT,
  closed_by text NOT NULL, reason_ref text NOT NULL, closed_at timestamptz NOT NULL
);
CREATE TABLE work_evidence.historical_identity (
  event_id text PRIMARY KEY CHECK(event_id ~ '^ad:[0-9A-HJKMNP-TV-Z]{26}$'),
  repo_id text NOT NULL, workspace_id text NOT NULL, source_scope text NOT NULL,
  origin_stream_id text, origin_seq bigint,
  source_idempotency_key text,
  integrity_domain text NOT NULL CHECK(integrity_domain IN ('auditctl-raw-line/v1','auditctl-index-row/v1')),
  integrity_sha256 text NOT NULL CHECK(integrity_sha256 ~ '^[0-9a-f]{64}$'),
  CHECK((origin_stream_id IS NULL AND origin_seq IS NULL) OR
        (origin_stream_id IS NOT NULL AND origin_seq IS NOT NULL AND origin_seq>0)),
  UNIQUE(origin_stream_id,origin_seq),
  UNIQUE(source_idempotency_key)
);
CREATE TABLE work_evidence.historical_material (
  content_digest text PRIMARY KEY CHECK(content_digest ~ '^sha256:[0-9a-f]{64}$'),
  event_id text NOT NULL REFERENCES work_evidence.historical_identity ON DELETE RESTRICT,
  material_bytes bytea NOT NULL CHECK(octet_length(material_bytes) BETWEEN 1 AND 20971520),
  CHECK('sha256:'||encode(sha256(convert_to('s4-historical-source/v1','UTF8')||decode('00','hex')||material_bytes),'hex')=content_digest)
);
CREATE TABLE work_evidence.historical_receipt (
  manifest_sha256 text NOT NULL, ordinal integer NOT NULL,
  content_digest text NOT NULL REFERENCES work_evidence.historical_material ON DELETE RESTRICT,
  repo_id text NOT NULL, run_id text NOT NULL, item_id text NOT NULL,
  entry_digest text NOT NULL CHECK(entry_digest ~ '^sha256:[0-9a-f]{64}$'),
  receipt jsonb NOT NULL CHECK(jsonb_typeof(receipt)='object'),
  CHECK(receipt->>'manifest_sha256' IS NOT DISTINCT FROM manifest_sha256
    AND receipt->>'ordinal' IS NOT DISTINCT FROM ordinal::text
    AND receipt->>'content_digest' IS NOT DISTINCT FROM content_digest
    AND receipt->>'item_id' IS NOT DISTINCT FROM item_id
    AND receipt->>'entry_digest' IS NOT DISTINCT FROM entry_digest
    AND receipt->'establishes_execution_fact' IS NOT DISTINCT FROM 'false'::jsonb
    AND receipt->'establishes_terminal_decision' IS NOT DISTINCT FROM 'false'::jsonb
    AND receipt->'establishes_stream_completeness' IS NOT DISTINCT FROM 'false'::jsonb),
  PRIMARY KEY(manifest_sha256,ordinal),
  UNIQUE(content_digest),
  FOREIGN KEY(manifest_sha256,ordinal,content_digest)
    REFERENCES work_evidence.historical_expected(manifest_sha256,ordinal,content_digest) ON DELETE RESTRICT,
  FOREIGN KEY(repo_id,run_id,item_id) REFERENCES work.evidence_item(repo_id,run_id,item_id) ON DELETE RESTRICT
);
CREATE FUNCTION work_evidence.append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN RAISE EXCEPTION 'historical evidence is append-only' USING ERRCODE='23514'; END $$;
CREATE TRIGGER immutable_row BEFORE UPDATE OR DELETE ON work_evidence.import_policy FOR EACH ROW EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_truncate BEFORE TRUNCATE ON work_evidence.import_policy FOR EACH STATEMENT EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_row BEFORE UPDATE OR DELETE ON work_evidence.historical_manifest FOR EACH ROW EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_truncate BEFORE TRUNCATE ON work_evidence.historical_manifest FOR EACH STATEMENT EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_row BEFORE UPDATE OR DELETE ON work_evidence.historical_expected FOR EACH ROW EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_truncate BEFORE TRUNCATE ON work_evidence.historical_expected FOR EACH STATEMENT EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_row BEFORE UPDATE OR DELETE ON work_evidence.historical_manifest_close FOR EACH ROW EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_truncate BEFORE TRUNCATE ON work_evidence.historical_manifest_close FOR EACH STATEMENT EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_row BEFORE UPDATE OR DELETE ON work_evidence.historical_identity FOR EACH ROW EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_truncate BEFORE TRUNCATE ON work_evidence.historical_identity FOR EACH STATEMENT EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_row BEFORE UPDATE OR DELETE ON work_evidence.historical_material FOR EACH ROW EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_truncate BEFORE TRUNCATE ON work_evidence.historical_material FOR EACH STATEMENT EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_row BEFORE UPDATE OR DELETE ON work_evidence.historical_receipt FOR EACH ROW EXECUTE FUNCTION work_evidence.append_only();
CREATE TRIGGER immutable_truncate BEFORE TRUNCATE ON work_evidence.historical_receipt FOR EACH STATEMENT EXECUTE FUNCTION work_evidence.append_only();

CREATE FUNCTION work_evidence.guard_work_evidence() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE m work_evidence.historical_manifest%ROWTYPE;
BEGIN
  IF TG_OP='TRUNCATE' THEN
    IF EXISTS(SELECT 1 FROM work_evidence.historical_manifest) THEN
      RAISE EXCEPTION 'historical evidence chain protected' USING ERRCODE='23514';
    END IF;
    RETURN NULL;
  END IF;
  IF TG_OP<>'INSERT' THEN
    IF OLD.kind='historical-source/v1' OR EXISTS(SELECT 1 FROM work_evidence.historical_manifest
        WHERE repo_id=OLD.repo_id AND run_id=OLD.run_id) THEN
      RAISE EXCEPTION 'historical evidence chain protected' USING ERRCODE='23514';
    END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('evidence-chain:'||NEW.repo_id||':'||NEW.run_id,0));
  SELECT * INTO m FROM work_evidence.historical_manifest WHERE repo_id=NEW.repo_id AND run_id=NEW.run_id;
  IF FOUND THEN
    IF TG_OP<>'INSERT' OR session_user<>m.importer_role OR NEW.kind<>'historical-source/v1'
       OR NEW.claims<>'[]'::jsonb OR NEW.collector<>'historical-import'
       OR NEW.ref IS DISTINCT FROM 'historical-material:'||NEW.digest THEN
      RAISE EXCEPTION 'historical evidence run is import-only' USING ERRCODE='42501';
    END IF;
  ELSIF NEW.kind='historical-source/v1' OR NEW.ref LIKE 'historical-material:%' THEN
    RAISE EXCEPTION 'historical evidence kind reserved' USING ERRCODE='42501';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER sprintctl_historical_guard_row BEFORE INSERT OR UPDATE OR DELETE ON work.evidence_item
 FOR EACH ROW EXECUTE FUNCTION work_evidence.guard_work_evidence();
CREATE TRIGGER sprintctl_historical_guard_truncate BEFORE TRUNCATE ON work.evidence_item
 FOR EACH STATEMENT EXECUTE FUNCTION work_evidence.guard_work_evidence();

CREATE FUNCTION work_evidence.guard_work_run() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF EXISTS(SELECT 1 FROM work_evidence.historical_manifest WHERE repo_id=OLD.repo_id AND run_id=OLD.run_id) THEN
    RAISE EXCEPTION 'historical import run is immutable' USING ERRCODE='23514';
  END IF;
  IF TG_OP='DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER sprintctl_historical_run_guard BEFORE UPDATE OR DELETE ON work.run
 FOR EACH ROW EXECUTE FUNCTION work_evidence.guard_work_run();

CREATE FUNCTION work_evidence.approve_historical_manifest(p_bytes bytea,p_sha text) RETURNS jsonb
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE j json; m jsonb; e jsonb; original json; n integer; i integer:=0; at_time timestamptz;
        expiry timestamptz; policy work_evidence.import_policy%ROWTYPE; old work_evidence.historical_manifest%ROWTYPE;
        r work.run%ROWTYPE;
BEGIN
  IF session_user<>current_user THEN RAISE EXCEPTION 'owner administration requires direct migration identity' USING ERRCODE='42501'; END IF;
  IF p_bytes IS NULL OR octet_length(p_bytes) NOT BETWEEN 1 AND 33554432 OR p_sha IS NULL
      OR encode(sha256(p_bytes),'hex')<>p_sha THEN
    RAISE EXCEPTION 'manifest digest or bound mismatch' USING ERRCODE='22023';
  END IF;
  j:=convert_from(p_bytes,'UTF8')::json; m:=j::jsonb;
  IF jsonb_typeof(m)<>'object' OR NOT m ?& ARRAY['schema_version','target_repo_id','target_workspace_id','import_run_id','import_run_principal_id','importer_role','source_manifest_sha256','mapping_revision','importer_build_sha256','review_ref','expires_at','entries']
     OR (SELECT count(*) FROM json_object_keys(j))<>12
     OR m->>'schema_version'<>'s4-historical-import-manifest/v1' OR jsonb_typeof(m->'entries')<>'array' THEN
    RAISE EXCEPTION 'invalid closed historical manifest' USING ERRCODE='22023';
  END IF;
  IF EXISTS(SELECT 1 FROM jsonb_each(m) x WHERE x.key<>'entries' AND (jsonb_typeof(x.value)<>'string' OR length(x.value#>>'{}') NOT BETWEEN 1 AND 4096 OR btrim(x.value#>>'{}')='')) THEN
    RAISE EXCEPTION 'invalid historical manifest fields' USING ERRCODE='22023';
  END IF;
  IF m->>'source_manifest_sha256' !~ '^[0-9a-f]{64}$' OR m->>'importer_build_sha256' !~ '^[0-9a-f]{64}$' OR m->>'import_run_id' !~ '^run_[0-9A-HJKMNP-TV-Z]{26}$' OR m->>'expires_at' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$' THEN
    RAISE EXCEPTION 'invalid historical manifest basis' USING ERRCODE='22023';
  END IF;
  SELECT * INTO STRICT policy FROM work_evidence.import_policy;
  IF m->>'importer_role'<>policy.importer_role THEN RAISE EXCEPTION 'manifest importer mismatch' USING ERRCODE='42501'; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('evidence-chain:'||(m->>'target_repo_id')||':'||(m->>'import_run_id'),0));
  SELECT * INTO old FROM work_evidence.historical_manifest WHERE manifest_sha256=p_sha;
  IF FOUND THEN
    IF old.manifest_bytes<>p_bytes THEN RAISE EXCEPTION 'manifest replay conflict' USING ERRCODE='23505'; END IF;
    RETURN jsonb_build_object('manifest_sha256',p_sha,'approved_at',to_char(old.approved_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),'expires_at',to_char(old.expires_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),'item_count',old.item_count);
  END IF;
  at_time:=clock_timestamp();
  expiry:=(m->>'expires_at')::timestamptz;
  n:=jsonb_array_length(m->'entries');
  IF n NOT BETWEEN 1 AND 100000 OR expiry<=at_time OR expiry>at_time+interval '24 hours' THEN
    RAISE EXCEPTION 'manifest expiry or count invalid' USING ERRCODE='22023';
  END IF;
  SELECT * INTO r FROM work.run WHERE repo_id=m->>'target_repo_id' AND run_id=m->>'import_run_id' FOR UPDATE;
  IF NOT FOUND OR r.workspace_id<>m->>'target_workspace_id' OR r.principal_id<>m->>'import_run_principal_id'
     OR r.grant_id IS NOT NULL OR r.grant_ids<>'[]'::jsonb OR r.claim_ids<>'[]'::jsonb
     OR EXISTS(SELECT 1 FROM work.evidence_item WHERE repo_id=r.repo_id AND run_id=r.run_id) THEN
    RAISE EXCEPTION 'dedicated registered import run basis invalid' USING ERRCODE='42501';
  END IF;
  INSERT INTO work_evidence.historical_manifest VALUES(p_sha,p_bytes,r.repo_id,r.workspace_id,r.run_id,
    policy.importer_role,session_user,m->>'source_manifest_sha256',m->>'mapping_revision',m->>'importer_build_sha256',
    m->>'review_ref',n,at_time,expiry);
  FOR original IN SELECT value FROM json_array_elements(j->'entries') LOOP
    e:=original::jsonb;
    IF jsonb_typeof(e)<>'object' OR NOT e ?& ARRAY['ordinal','content_digest','event_id']
       OR (SELECT count(*) FROM json_object_keys(original))<>3
       OR jsonb_typeof(e->'ordinal')<>'number' OR e->>'ordinal'<>i::text
       OR jsonb_typeof(e->'content_digest')<>'string' OR e->>'content_digest' !~ '^sha256:[0-9a-f]{64}$'
       OR jsonb_typeof(e->'event_id')<>'string' OR e->>'event_id' !~ '^ad:[0-9A-HJKMNP-TV-Z]{26}$' THEN
      RAISE EXCEPTION 'invalid manifest ordinal or source identity' USING ERRCODE='22023';
    END IF;
    IF EXISTS(SELECT 1 FROM work_evidence.historical_receipt WHERE content_digest=e->>'content_digest') THEN
      RAISE EXCEPTION 'historical material already committed; reconcile original manifest receipt' USING ERRCODE='23505';
    END IF;
    INSERT INTO work_evidence.historical_expected VALUES(p_sha,i,e->>'content_digest',e->>'event_id');
    i:=i+1;
  END LOOP;
  RETURN jsonb_build_object('manifest_sha256',p_sha,'approved_at',to_char(at_time AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),'expires_at',to_char(expiry AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),'item_count',n);
END $$;

CREATE FUNCTION work_evidence.close_historical_manifest(p_sha text,p_reason text) RETURNS jsonb
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE c work_evidence.historical_manifest_close%ROWTYPE;
BEGIN
  IF session_user<>current_user THEN RAISE EXCEPTION 'owner administration requires direct migration identity' USING ERRCODE='42501'; END IF;
  IF p_reason IS NULL OR length(p_reason) NOT BETWEEN 1 AND 4096 OR btrim(p_reason)='' THEN
    RAISE EXCEPTION 'invalid manifest closure reference' USING ERRCODE='22023';
  END IF;
  PERFORM 1 FROM work_evidence.historical_manifest WHERE manifest_sha256=p_sha FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'manifest unavailable' USING ERRCODE='42501'; END IF;
  SELECT * INTO c FROM work_evidence.historical_manifest_close WHERE manifest_sha256=p_sha;
  IF FOUND THEN
    IF c.reason_ref<>p_reason THEN RAISE EXCEPTION 'manifest closure conflict' USING ERRCODE='23505'; END IF;
  ELSE
    INSERT INTO work_evidence.historical_manifest_close VALUES(p_sha,session_user,p_reason,clock_timestamp()) RETURNING * INTO c;
  END IF;
  RETURN jsonb_build_object('manifest_sha256',p_sha,'closed_at',to_char(c.closed_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'));
END $$;

CREATE FUNCTION work_evidence.historical_import_receipt(p_sha text,p_ordinal integer) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE receipt_value jsonb;
BEGIN
  IF NOT EXISTS(SELECT 1 FROM work_evidence.historical_manifest WHERE manifest_sha256=p_sha AND importer_role=session_user) THEN
    RAISE EXCEPTION 'manifest unavailable' USING ERRCODE='42501';
  END IF;
  SELECT receipt INTO receipt_value FROM work_evidence.historical_receipt WHERE manifest_sha256=p_sha AND ordinal=p_ordinal;
  RETURN receipt_value;
END $$;

CREATE FUNCTION work_evidence.import_historical_material(p_sha text,p_ordinal integer,p_digest text,p_material bytea) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE m work_evidence.historical_manifest%ROWTYPE; expected work_evidence.historical_expected%ROWTYPE;
        stored work_evidence.historical_receipt%ROWTYPE; identity_row work_evidence.historical_identity%ROWTYPE;
        previous work_evidence.historical_receipt%ROWTYPE; tail work.evidence_item%ROWTYPE;
        v jsonb; src jsonb; b jsonb; representation text; domain_name text; integrity_hash text;
        src_scope text; origin text; seq bigint; source_key text; event_id text; item_id text; preceding text; entry text;
        raw_material bytea; receipt_value jsonb; now_at timestamptz;
BEGIN
  SELECT * INTO m FROM work_evidence.historical_manifest WHERE manifest_sha256=p_sha AND importer_role=session_user FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'manifest unavailable' USING ERRCODE='42501'; END IF;
  SELECT * INTO expected FROM work_evidence.historical_expected WHERE manifest_sha256=p_sha AND ordinal=p_ordinal;
  IF NOT FOUND OR p_digest IS DISTINCT FROM expected.content_digest OR p_material IS NULL
     OR octet_length(p_material) NOT BETWEEN 1 AND 20971520
     OR 'sha256:'||encode(sha256(convert_to('s4-historical-source/v1','UTF8')||decode('00','hex')||p_material),'hex')<>p_digest THEN
    RAISE EXCEPTION 'manifest ordinal or material digest mismatch' USING ERRCODE='22023';
  END IF;
  SELECT * INTO stored FROM work_evidence.historical_receipt WHERE manifest_sha256=p_sha AND ordinal=p_ordinal;
  IF FOUND THEN
    SELECT material_bytes INTO STRICT raw_material FROM work_evidence.historical_material WHERE content_digest=stored.content_digest;
    IF raw_material<>p_material THEN RAISE EXCEPTION 'material replay conflict' USING ERRCODE='23505'; END IF;
    RETURN stored.receipt;
  END IF;
  IF EXISTS(SELECT 1 FROM work_evidence.historical_receipt WHERE content_digest=p_digest) THEN
    RAISE EXCEPTION 'historical material already committed; reconcile original manifest receipt' USING ERRCODE='23505';
  END IF;
  now_at:=clock_timestamp();
  IF now_at>=m.expires_at OR EXISTS(SELECT 1 FROM work_evidence.historical_manifest_close WHERE manifest_sha256=p_sha) THEN
    RAISE EXCEPTION 'manifest not active' USING ERRCODE='42501';
  END IF;
  IF p_ordinal<>(SELECT count(*) FROM work_evidence.historical_receipt WHERE manifest_sha256=p_sha) THEN
    RAISE EXCEPTION 'manifest ordinal out of order' USING ERRCODE='22023';
  END IF;
  v:=convert_from(p_material,'UTF8')::jsonb; src:=v->'source_row'; b:=v->'binding'; representation:=v->>'representation';
  IF v->>'schema_version' IS DISTINCT FROM 's4-historical-source/v1'
     OR v->>'authority' IS DISTINCT FROM 'historical-source-only'
     OR v->'establishes_execution_fact' IS DISTINCT FROM 'false'::jsonb
     OR v->'establishes_terminal_decision' IS DISTINCT FROM 'false'::jsonb
     OR v->'establishes_stream_completeness' IS DISTINCT FROM 'false'::jsonb
     OR v#>>'{review,manifest_sha256}' IS DISTINCT FROM m.source_manifest_sha256
     OR v#>>'{review,mapping_revision}' IS DISTINCT FROM m.mapping_revision
     OR src->>'event_id' IS DISTINCT FROM expected.event_id THEN
    RAISE EXCEPTION 'material historical binding mismatch' USING ERRCODE='22023';
  END IF;
  IF representation='raw-line' AND v->'raw_line_available'='true'::jsonb
     AND b->>'stream_state' IN ('committed_shard','uncommitted_tail') THEN
    domain_name:='auditctl-raw-line/v1'; integrity_hash:=src->>'raw_line_sha256';
    source_key:=v#>>'{original_event,idempotency_key}';
    IF encode(sha256(decode(v->>'raw_line_base64','base64')),'hex') IS DISTINCT FROM integrity_hash THEN
      RAISE EXCEPTION 'raw historical material digest mismatch' USING ERRCODE='22023';
    END IF;
  ELSIF representation IN ('index-only-gap','index-only-material') AND b->>'stream_state'='index_only'
      AND v->'raw_line_available'='false'::jsonb AND v->'raw_line_base64'='null'::jsonb
      AND v->'original_event'='null'::jsonb AND v->'original_record_class'='null'::jsonb
      AND v->'original_stream_class'='null'::jsonb AND v->'original_payload_digest'='null'::jsonb
      AND v->'original_record_digest'='null'::jsonb THEN
    domain_name:='auditctl-index-row/v1'; integrity_hash:=src->>'index_row_sha256';
  ELSE RAISE EXCEPTION 'unsupported historical representation' USING ERRCODE='22023';
  END IF;
  event_id:=expected.event_id; src_scope:=b->>'source_repo_id'; origin:=src->>'origin_stream_id'; seq:=(src->>'origin_seq')::bigint;
  IF src_scope IS NULL OR btrim(src_scope)='' OR length(src_scope)>4096 OR integrity_hash IS NULL OR integrity_hash !~ '^[0-9a-f]{64}$'
     OR (origin IS NULL)<>(seq IS NULL) OR (seq IS NOT NULL AND seq<=0)
     OR (source_key IS NOT NULL AND (btrim(source_key)='' OR length(source_key)>4096)) THEN
    RAISE EXCEPTION 'source identity invalid' USING ERRCODE='22023';
  END IF;
  INSERT INTO work_evidence.historical_identity VALUES(event_id,m.repo_id,m.workspace_id,src_scope,origin,seq,source_key,domain_name,integrity_hash)
    ON CONFLICT DO NOTHING;
  SELECT * INTO identity_row FROM work_evidence.historical_identity h WHERE h.event_id=expected.event_id;
  IF NOT FOUND OR (identity_row.repo_id,identity_row.workspace_id,identity_row.source_scope,identity_row.origin_stream_id,identity_row.origin_seq,identity_row.source_idempotency_key,identity_row.integrity_domain,identity_row.integrity_sha256)
     IS DISTINCT FROM (m.repo_id,m.workspace_id,src_scope,origin,seq,source_key,domain_name,integrity_hash) THEN
    RAISE EXCEPTION 'historical source identity conflict' USING ERRCODE='23505';
  END IF;
  INSERT INTO work_evidence.historical_material VALUES(p_digest,event_id,p_material) ON CONFLICT DO NOTHING;
  SELECT material_bytes INTO STRICT raw_material FROM work_evidence.historical_material WHERE content_digest=p_digest;
  IF raw_material<>p_material THEN RAISE EXCEPTION 'historical content conflict' USING ERRCODE='23505'; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('evidence-chain:'||m.repo_id||':'||m.run_id,0));
  SELECT * INTO tail FROM work.evidence_item WHERE repo_id=m.repo_id AND run_id=m.run_id ORDER BY chain_seq DESC LIMIT 1;
  IF p_ordinal=0 THEN
    IF FOUND THEN RAISE EXCEPTION 'historical chain basis changed' USING ERRCODE='23514'; END IF;
    preceding:=NULL;
  ELSE
    SELECT * INTO STRICT previous FROM work_evidence.historical_receipt WHERE manifest_sha256=p_sha AND ordinal=p_ordinal-1;
    IF tail.item_id IS DISTINCT FROM previous.item_id OR tail.chain_seq IS DISTINCT FROM p_ordinal-1 OR tail.digest IS DISTINCT FROM previous.content_digest THEN
      RAISE EXCEPTION 'historical chain basis changed' USING ERRCODE='23514';
    END IF;
    preceding:=previous.entry_digest;
  END IF;
  now_at:=clock_timestamp();
  IF now_at>=m.expires_at THEN RAISE EXCEPTION 'manifest not active' USING ERRCODE='42501'; END IF;
  item_id:='historical:'||encode(sha256(convert_to(p_sha||':'||p_ordinal::text,'UTF8')),'hex');
  entry:='sha256:'||encode(sha256(convert_to(format('{"chain_prev_digest":%s,"chain_seq":%s,"digest":%s,"item_id":%s}',
    COALESCE(to_json(preceding)::text,'null'),p_ordinal,to_json(p_digest)::text,to_json(item_id)::text),'UTF8')),'hex');
  INSERT INTO work.evidence_item(repo_id,run_id,item_id,idempotency_key,request_digest,chain_seq,chain_prev_digest,kind,ref,digest,collector,validity,claims,provenance)
    VALUES(m.repo_id,m.run_id,item_id,item_id,substring(p_digest from 8),p_ordinal,preceding,
      'historical-source/v1','historical-material:'||p_digest,p_digest,'historical-import',
      jsonb_build_object('basis','indefinite','valid_from',to_char(now_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),'valid_until',NULL,'component_digests','{}'::jsonb),
      '[]'::jsonb,jsonb_build_object('historical_source',true,'manifest_sha256',p_sha,'ordinal',p_ordinal));
  receipt_value:=jsonb_build_object('schema_version','s4-historical-import-receipt/v1','manifest_sha256',p_sha,'ordinal',p_ordinal,
    'content_digest',p_digest,'item_id',item_id,'chain_seq',p_ordinal,'entry_digest',entry,'recorded_at',to_char(now_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
    'establishes_execution_fact',false,'establishes_terminal_decision',false,'establishes_stream_completeness',false);
  INSERT INTO work_evidence.historical_receipt VALUES(p_sha,p_ordinal,p_digest,m.repo_id,m.run_id,item_id,entry,receipt_value);
  RETURN receipt_value;
END $$;
"""
