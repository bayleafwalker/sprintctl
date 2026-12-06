# S4 historical-source material, preparation slice — 6 December 2026

Status: source-only destination preparation under agentops#2485. Does not
establish an import authority, approve loss, perform migration, authorize
cutover or start soak. Governing direction: Decision 199 and the
[AgentOps S4 proposal](https://github.com/bayleafwalker/agentops/blob/main/docs/plans/2026-10-03-s4-evidence-home-preparation.md).
The source owner is Auditctl; Sprintctl owns destination evidence semantics.

## Bounded implementation

`sprintctl.historical_source` defines a versioned, closed canonical material
representation and preparation/verification functions. It is deliberately
**not** a native append operation, storage migration or automatic importer.
A future authenticated operator importer must resolve and verify source
manifest, source-report bytes, review, source repository/workspace scope,
Git path/commit/blob or protected tail snapshot, complete source coverage
and replay/receipt semantics before persisting anything. This module does
not trust a caller-supplied review reference as proof of those conditions.

For an exact raw-line source location, the module binds:

- the source-owner diagnostic record's line hash, stable identity, original
  producer tuple (when present), line and byte offset;
- independent review/manifest/report digests and mapping revision;
- committed shard source SHA-256, repository/path, Git commit and blob, or
  separately typed protected tail source SHA-256, host/path and reviewer
  (no fabricated committed fields);
- exact original bytes including framing, complete parsed JSON, explicitly
  present/absent record and stream class, original payload and record
  digests, and their distinct digest domains.

The original payload digest is checked against the Auditctl canonical
payload and projection. The original central-v1 record digest is verified
only when present, explicitly declared as that domain and sufficiently
qualified by the reviewed source diagnostic. Unknown or unverifiable record
digest domains remain visible; missing digests are not invented. Historical
empty-runtime-session originals use their exact bytes and empty string,
with a separate `historical-rejected-current` state based on the exact
`empty-runtime-session` source diagnostic; ordinary ingestion is unchanged.
Only that specific raw-line historical refusal is supported here. Other
refusal kinds, malformed/incomplete envelopes, unbound source positions,
invalid classes, canonical digest mismatches, unknown representation fields
and unsupported identity-free material refuse.

Index-only positions have their own `index-only-gap` representation. It
binds an explicitly reviewed frozen index snapshot and known schema version,
type-tagged index-row digest and exact source-owner preflight row. This
report-only slice does not reconstruct the stored row or manufacture
authored JSON, raw line bytes, original authored digests or record class;
both current-valid/rejected-current index observations are still coverage
gaps. The future owner material carrier, if independently reviewed, must
verify the complete exact stored row values against the source index
digest domain before claiming any row-material preservation. Neither
raw-line nor index-gap material proves stream completeness or authority.

`content_digest` re-derives the entire closed representation from its bound
source bytes or exact gap reference, requires canonical equality, and
hashes domain + separator + canonical bytes. It excludes later destination
chain identities and receipt times. A verifier needs an externally held
expected content digest; consistent replacement of all bytes creates a new
digest, not proof of historical authenticity. The returned material may
contain private data and must remain within the approved source boundary.

No decoded source assertion can be used as an execution fact, grant,
terminal Decision or authority. Historical record class `decision` is not a
new terminal authority decision.

## Verification

At Sprintctl base `a5d91936d6aa0d6bd90e784c530843450f6dcc45`, the focused
synthetic suite passed 40 tests. Together with existing evidence evaluation
and entry contract tests, 63 passed. Tests cover Unicode and CRLF
preservation, explicit absence, observation vs decision, original digest
domains, raw-line/position mismatch, unsupported/malformed input, protected
tail variant, index-gap refusal of manufactured bytes, and closed material
re-verification. No production records or credentials were used.

A separate synthetic source-owner interoperability check
(`scripts/s4_historical_source_crosscheck.py`) used the exact Auditctl source
revision `47f58d21bfb3fb312b795dc5c226190af3cecc97`, actual source-owner
envelope builder, central digest and source diagnostic. The current-valid
observation and decision both verified original central-v1 digests;
the empty-runtime-session diagnostic preserved its original bytes and
absence of original central digest. Use explicit Python paths to the
isolated Sprintctl checkout and a source-pinned Auditctl checkout with
Auditctl's ordinary package dependencies. No service, SQLite ledger or
PostgreSQL connection is used for this check.

## Existing served evaluation and remaining prerequisites

The same Sprintctl base already implements and registers
`work.evidence.evaluate-v1` via `evidence_evaluation.py`,
`vuoro_adapter.py` and `work_application.py`. Its versioned read-time
evaluation reports exact chain and Release watermarks, snapshot digest,
as-of, evaluated input assurance, validity and authored assertions.
`docs/plans/s4-served-evidence-evaluation-2026-10-09.md` explicitly
restricts it to unsupported execution-authority coverage, unknown effect,
reconcile recommendation and `authorizes_execution:false`. It does not
treat source provenance or author claims as authenticated execution facts.

This slice makes no changes to that deliberately conservative contract.
A separate owner-released authenticated execution source for accepted
attempts, redemption, independent terminal/non-invocation proofs and
watermarks remains necessary before deriving more specific uncertainty
outcomes. Historical import authority, append-only storage migration,
complete manifest replay/coverage reconciliation (including genuine source
gaps and loss decisions), real isolated destination rehearsal, cutover and
soak remain open. Do not use the synthetic source material as a substitute
for any of those gates.

## Follow-on: exact typed index carrier binding (6 December 2026)

The source material carrier prerequisite described above now has a source-only
implementation in Auditctl PR37, exact merged revision
`f15fc3cfb1ac22e6044e47fb28c2e09e2169005d`. This follow-on uses the landed
Sprintctl preparation PR240 at
`78efd5123c32218592b63afe5ab7f42286e365ac`.

`sprintctl.index_source_material.prepare_index_material_batch` is a pure,
independent destination consumer of that **versioned source wire format**.
It takes the exact private carrier and report bytes and their separately held
SHA-256 identities, source repository mapping and the review/manifest
binding. Neither digest is inferred from an untrusted material claim.
It requires the carrier's exact canonical encoding, closed provenance,
known v2/v4 source schema, exact complete *reviewed selection* and sorted
unique positions/identities. It verifies every stored column and typed
cell against the original `auditctl-index-row/v1` source digest and
corresponding report row. It rejects missing positions, malformed tags,
type coercion, duplicate or out-of-order rows, unrecognized fields,
source mismatch, bounds and any asserted authored-line/authority flags.
An error supplies no partial material batch. This independently verifies
the source format without importing the Auditctl package into Sprintctl's
runtime or rereading a source database.

Each result is a distinct `index-only-material` historical representation
binding the complete typed row, source carrier digest, exact source
report row, source snapshot, schema, review and mapping input. It preserves
original stored values including text whitespace, empty string, null,
blob and real values; **stored index fields are not original authored
JSON or authored digests**. Original authored event, raw line, record
and stream class, payload digest and central record digest remain null,
and all execution/terminal/stream-completeness flags remain false.
Stored decision/class fields are not promoted to current Decision authority.
The existing report-only `index-only-gap` remains separately valid and
is not silently upgraded or overwritten. No original source authority
is lost or substituted.

The full carrier and report are verified before producing any result.
The existing `content_digest` now re-derives individual material records,
including typed row digest, provenance and closed representation, and
computes the separate destination content binding. Individual re-verification
does **not** reconstruct or independently authenticate the complete source
report: retain its bytes, the carrier and independently held digests for
full batch reconciliation, as well as an independently held destination
content digest. The operator's review reference and source repository
mapping are inputs, not authentication.

Both source artifacts retain the owner's 64 MiB bounds; the destination
caps each canonical material at 20 MiB and the total batch at 128 MiB.
This is preparation only and is not a new CLI, hosted append path,
database schema, migration, import transaction or receipt. Keep all actual
carrier/material bytes private; never commit or publish stored data.

**Synthetic verification:** 35 new destination tests passed and the focused
history/evaluation/entry suite passed 98 tests. The independent cross-owner
script `scripts/s4_index_material_crosscheck.py` exercised exact landed
Auditctl PR37 source: freshly constructed stand-alone v2 and v4 synthetic
SQLite snapshots, source preflight and private carrier writer/verification,
then Sprintctl's independent destination batch and per-record verifier.
Both schema versions preserved current-valid and historical-rejected-current
typed material, including source-origin position, raw-line absence,
class distinctions and exact row digest, without changing source/report
bytes. Run this script with explicit source-pinned Auditctl and Sprintctl
roots on PYTHONPATH and Auditctl's ordinary package dependencies.

The operator's loss/review decision, source authority reconciliation,
authenticated execution source, reviewed import-storage constraints,
idempotent transaction/receipt semantics, full real-manifest isolated
rehearsal, cutover and soak are still separate open prerequisites.
The complete reviewed-carrier selection does not establish original
authored stream completeness.
