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
