# S4 isolated historical persistence — schema 36 source candidate

The operator ratified the isolated historical namespace and dedicated
manifest-scoped importer boundary for agentops#2485. This is an owner source
migration/transaction implementation, **not a release/deployment, live
grant, actual source import, cutover or soak**. The canonical starting
revision is Sprintctl PR241 merge `6fffc61d4adf85a290a74b79cc653542a7a44356`.
The source preparation contract remains
[s4-historical-source-material-2026-12-06.md](s4-historical-source-material-2026-12-06.md).
Source index gaps never become authored rows or stream completeness.

## Deployment prerequisites and compatibility

The deployment owner must preprovision an **empty** `work_evidence` schema
owned by the same actual Work migration principal owning `work`. The
dedicated importer principal is NOLOGIN by default, NOINHERIT, NOSUPERUSER,
NOCREATEDB, NOCREATEROLE, NOREPLICATION and NOBYPASSRLS, with no outgoing
memberships or Work/Audit usage/table rights. Controlled incoming
deployment-owner administration is not importer authority. Shared role
coordinate: `vuoro_work_evidence_import`. Cloud uses the per-tenant
Work purpose `evidence_import`, separate from runtime purposes/DSNs.
The owner migrator receives role coordinates
`SPRINTCTL_WORK_EVIDENCE_IMPORT_ROLE` and `SPRINTCTL_WORK_RUNTIME_ROLE`.
Both are names, not credentials. The normal runtime receives neither
importer credential nor implicit import permission. Do not assume NOLOGIN
revokes database PUBLIC CONNECT; it denies authentication. Do not change
unrelated database access merely to stage this role.

`sprintctl remote-schema migrate` is the canonical serialized migrator and
defaults to the new latest target 36. An explicitly staged
`--target-version 35` remains supported for the previous composition;
there is no implicit fallback if the 36 role/namespace prerequisites
are absent. No target downgrade is permitted. Runtime schema range is
32–36; schema36 requires its exact read-only structure/ownership/ACL
fingerprint. Source code does not mutate a deployed schema automatically.
The candidate owner release, service composition and Cloud schema
coordinate must be released/qualified separately before migration jobs
can use 36. Existing released schema35 runtimes refuse 36.

Migration refuses a foreign/prepopulated namespace, unexpected namespace
ACL/metadata, invalid role attributes/effective privilege or existing
reserved evidence kind/reference before ledger advance. It installs
immutable private manifest, expected ordinal, closure, source identity,
material and receipt records, with exact material/manifest digest checks,
append-only row and truncate guards, and restrictive run/evidence FKs.
The ordinary Work runtime has no isolated schema USAGE, direct raw
table/column/sequence privileges, or importer membership. The importer
obtains only schema USAGE and execute on the exact two entrypoints below.
The owner catalog probe checks exact normal role boundary and participating
storage, constraints, indexes, SQL function definitions and triggers,
without reading material. PostgreSQL 16.16 observed catalog fingerprint:
`d9cd70203d402194ca9cdcbdfd678093915483d329e69d9c4ac2d9e94d11eeb8`.
No ad-hoc repair of missing/altered historical storage at runtime. The
existing schema26 approval catalog still fingerprints every original
trigger; only the exact added schema36 run guard is accounted for by
the separate historical fingerprint at schema36. Complete composed
compatibility is verified *inside* the schema36 migration transaction
before ledger commit. A populated historical namespace under an older
owner ledger refuses instead of silently serving mismatched history.

## Owner-admin approval (separate from importer)

`sprintctl.historical_import.prepare_manifest(basis=..., materials=...)`
validates each exact prepared material, its original reviewed source
manifest/mapping revision, nonduplicate canonical content and ordinal list.
It returns closed canonical manifest bytes and SHA-256. The basis includes
independently reviewed **target** repository, workspace, authentic dedicated
import run and its registered principal, dedicated importer role, source
manifest SHA-256, mapping revision, importer build SHA-256, review reference
and UTC expiry. Never infer target repo/workspace from stored index columns
or inventory labels. The source owner report/carrier and external review
remain separately held; this operation does not authenticate them.

Only the directly authenticated Work migration-owner administration identity
may call:

- `work_evidence.approve_historical_manifest(bytea,text)`: independently
  reviewed exact manifest bytes and digest. Checks closed fields, ordinal
  continuity, bounded expiry (at most 24 hours), exact target run/workspace/
  principal and empty evidence chain, no grant or claim bindings. The
  real registered import run describes this importer, not a fabricated
  historical actor/run. No importer grant is activated by approval.
- `work_evidence.close_historical_manifest(text,text)`: exact manifest
  digest and reviewed closure reference. Appends immutable closure; exact
  replay returns the original closure. Changed closure conflicts.

Approval and closure are explicit owner administrative control operations,
not application traffic or normal runtime methods. A conflicting approval,
missing run, mismatched independently reviewed scope or expired request
refuses without changing the manifest. Preserve independently held exact
manifest digest and approval receipt. The owner may not repurpose the
migration credential as importer.

## Import and exact receipt contract

The deployment owner may activate the separately approved principal only
for a reviewed manifest under its own operational authorization. The
normal runtime never receives its DSN. Exact SQL interfaces:

- `work_evidence.import_historical_material(text,integer,text,bytea)`
  takes manifest SHA-256, zero-based approved ordinal, destination
  domain-separated content digest and exact canonical historical material
  bytes. The function requires the authenticated **session** principal,
  not a caller role string or SET ROLE alias. Locks the manifest,
  verifies exact approved digest, ordinal and source identity, rejects
  expired/closed or out-of-order new material, and stores immutable
  material with exact content hash. Distinct source locations can bind
  the same verified original source identity; exact duplicate material
  uses its original ordinal. A different manifest may not create another
  receipt or chain item for an already committed exact content digest;
  reconcile the original receipt instead; competing source event IDs/producer tuples/
  explicit source idempotency keys or conflicting immutable content stop.
  Any refusal rolls back the entire attempted ordinal (including new
  material, ordinary-chain item and receipt), and the unchanged expected
  ordinal blocks later imports; operator review/closure is required.
- `work_evidence.historical_import_receipt(text,integer)` returns only
  the matching committed immutable receipt, or null if not committed.
  Exact retry after committed response loss returns the original receipt
  even after expiry/closure, with no new write, while the same approved
  importer is authenticated. A different principal refuses. New writes
  are denied after expiry/closure. Database role disable and termination
  remain deployment-owned. Receipt has no raw material, fabricated
  authority, or source completeness assertion.

There is no second authoritative evidence chain. Each ordinal appends a
single opaque `historical-source/v1` item to the approved dedicated run
on the existing Work chain under its same advisory lock; item ID/key,
content digest, predecessor and entry digest are committed together
with the private material and receipt. The historical row has **no
claims**, no old run/actor/grant authority, and opaque digest-only
reference. Ordinary runtime may read its standard opaque chain item,
not private raw contents. The migration reserves this kind/reference
and protects the dedicated run from ordinary inserts, update/delete or
cascade deletion of its historical chain rows and from mutation of the
approved import run itself (including later grant/claim arrays). Existing ordinary runs
continue their previous chain contract. Historical evidence cannot satisfy
the protected artifact verification kind or bound effect causal-tail
admission. It never writes terminal/effect authority.

## Restore boundary and gates

All private material/manifest/closure/source identities and exact receipts
must survive a qualified owner-controlled database backup/restore with
the existing Work run-chain references and original tenant role
coordinates. A different-role/different-tenant restore is not qualified
by this slice and must not silently relabel prior importer identities. Ordinary portable Work task-graph
archive is not that full database backup. The separate Cloud/Appservice
owner must preserve isolated namespace/owner/grants, include it in
retirement dump/catalog verification, and restore importer NOLOGIN with
no usable runtime secret. Before any future importer activation, close
outstanding restored approvals under explicit owner administration
(including those not yet expired); preserve closure as additional
immutable history, never silently rewrite prior approval. A later
reconciliation ends the activation by closing remaining approvals,
revoking connection/login and terminating remaining importer sessions.
Normal Work reprovision grants in `work` must never reach `work_evidence`.

The isolated PostgreSQL owner gate rehearses a logical dump and restore into a
fresh cluster with the same role names and a NOLOGIN importer. It compares all
private historical tables and the public evidence-chain digests, verifies the
restored catalog and runtime isolation, and closes a restored pending manifest
before enabling the fixture importer. Previously committed ordinals return
their original receipts. Closed manifests refuse new ordinals. The deployment
owner still qualifies physical backup and restore, its own role provisioning,
and connection revocation.

Verification uses `scripts/s4-disposable-pg.sh` (fresh local-only PostgreSQL
cluster, exact test interpreter and PG 16 binary; no ambient DSN). The
real PG suite covers canonical 35→36/fresh/replay and prerequisite
rollbacks, exact ordinal/digest, source conflict and distinct source-copy
binding, concurrent duplicates, committed reply loss retry, closure/expiry,
actual opaque chain linkage under owner digest algorithm, runtime direct
SQL read/update/delete/cascade/forged kind/ordinary append denial, ordinary
run positive append, role drift/regrant and actual protected bound-effect
refusal. Existing pre-S4 fixtures explicitly stage 35 (they use arbitrary
test schemas without historical-role provisioning); the actual schema36
suite above tests the new scoped deployment contract. No tests were
allowed to silently stage latest without its prerequisites.

Production acceptance still requires owner release/composition/coordinate,
qualified role provisioning and restore/reprovision lifecycle,
complete **real** frozen manifest rehearsal, digest/coverage reconciliation
including approved index-only loss, remaining authenticated execution-fact
source gate, coordinated cutover and actual soak. This source candidate
does not establish those outcomes.

### CI readiness follow-up (6 December 2026)

The complete owner implementation/verification source
`08fb0b8c10133f901ee7b620f9f4b572418b363a` was independently exercised in
fresh exact-lock installed environments, without ambient backend/profile,
credentials, home metadata or sandbox-blocked local kernel probes. These
runs supersede the earlier broad test observation that used the ambient
workstation installation and produced unrelated marker/metadata/ptrace
failures (the earlier receipt remains preserved). No tests were weakened.

- Python 3.11.16 full CI selection: 3,381 passed, 2,134 conditional skips,
  14 existing perf deselections, exit 0.
- Python 3.12.14 full CI selection: 3,498 passed, 2,035 conditional skips,
  14 existing perf deselections, exit 0.
- Exact ordinary PostgreSQL CI selection on disposable PG16.16 and Python
  3.11: 2,002 passed, 13 expected separate-gateway deselections, zero
  skipped; 103 cleanup fixtures checked with zero remaining rows.
- Exact pinned published gateway verifier 0.1.104: 43 signed tests and
  exactly 13 recipient-delivery PostgreSQL cases passed, no skipped or
  deselected gateway cases, two cleanup fixtures with zero remaining rows.
- The separate isolated schema36 gate on Python 3.12 and PG16.16: nine
  tests passed with zero skipped/deselected. The new gate requires major16,
  checks all cases and is invoked by both CI and the release workflow;
  the existing ordinary PG and gateway gates remain unchanged.

The previous broad failure record contained one own CLI invocation regression
that was fixed before these exact source runs; the clean runs demonstrate the
remaining failures were environmental rather than reasons to weaken the
gates. The CI-only follow-up adds an isolated reusable workflow and makes
wheel publication depend on it; no product schema or runtime code changed
after the complete runs. New workflow/static checks and the full isolated
schema36 harness passed against the final gate change. This is a local
CI-equivalent qualification, not a remote GitHub Actions run, release,
deployment or approval to apply the migration.

## Offline selected-manifest reconciliation (source-only)

`historical_reconciliation.verify_selection` checks the complete ordered
material byte selection against a separately supplied reviewed manifest digest.
It reconstructs canonical bytes through the existing owner preparation function
and keeps authored current/rejected classes, report-only gaps and typed index
material distinct. The review digest is an independently obtained input, not
an authority a local caller can manufacture by hashing its own selection.
Offline preparation does not claim any receipt is absent.

After a separately authorized owner approval, retain its exact authenticated
approval receipt (manifest digest, item count, approval and expiry). The
operator may obtain one
receipt per ordinal through the existing manifest-scoped receipt function.
Only a successful owner read returning SQL NULL is an unconfirmed receipt;
an unavailable or failed response stops reconciliation. With writers paused
and an exact source selection, `reconcile_selection` checks the entire receipt
vector, the deterministic item identities, exact canonical chain linkage,
closed nonauthority flags, timestamps inside the owner-approved interval and
previously confirmed receipts.
A changed or disappearing confirmation, receipt gap, selection mutation or
missing read fails closed. A complete selected receipt vector is **not** a
complete real historical inventory or an independent source/destination raw
byte export comparison. Preserved index gaps never become authored coverage.

The helper is pure Python: no connection/profile discovery, role activation,
outbox, import execution or terminal/effect authority. The disposable PostgreSQL
test proves separately approved fixture material can be committed and its
discarded response recovered from a fresh importer connection, then exact
receipt reconciliation survives manifest closure. This complements rather than
replaces the released offline ordinary reservation/trailer/evidence/proposal
proof and does not prove authenticated execution facts, live import, actual
source coverage, hook transition, cutover or soak.
