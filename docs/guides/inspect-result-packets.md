# Inspect a result read packet offline

A read packet lets another reader inspect supplied work facts without source
credentials or the old conversation. It preserves the existing owner responses;
it does not authenticate them, import owner state or prove a complete result.

The local commands require the optional `inspection` extra. A source checkout
can use `uv sync --frozen --extra inspection` (the development extra also includes
the validator). The core CLI gives an installation hint when it is absent.

## Export one item's result with its joins

```sh
sprintctl result packet export --item-id 42 --output result.json
sprintctl result packet inspect result.json --expected-sha256 sha256:YOUR_64_LOWERCASE_HEX_DIGITS --artifact receipt.json
```

`export` reads the item from the selected backend (local or served)
and changes nothing there. The packet holds the item, its declared blockers,
Releases, reservations, commits, events, Decisions and references, and every join
those records declare. Two options add more:

- `--archive FILE` reads a customer work archive, or the restored-source response
  of one, instead of the backend. This adds reports and human review receipts.
- `--effect FILE` adds a saved effect, effect-attempt or run-evidence owner read.
  Repeat it for each read.

Each join and each role (request, attempt, artifact, receipt, observation,
Decision, reference) is `present`, `missing` or `unknown`. `missing` means the
source was read and does not have the record. `unknown` means the source does not
carry that kind of record. A join is never guessed: an actor or a target appears
only if a record names it.

`inspect` recomputes the joins, coverage and digests, and checks the owner digests
it can recompute. It exits 1 when the packet does not match itself or the expected
digest. `--artifact FILE` also exits 1 unless the accept Decision that closed the item
names the digest of that file. Changed bytes inherit no acceptance, and neither does a
file that only some other Decision names. `--require-closed` exits 1 when any join is
missing or unknown. That includes every item read from the backend whose Decision names
evidence, because the backend export does not hold the evidence. Add the record with
`--effect`, or export from a work archive that holds the report.

A packet states what kind of source it came from. It is refused when it claims that
source carries less than it does, or when its records are not in canonical order.

`sprintctl export` carries these packets. When it cannot make one, for example above
2 MiB, the file records the item and the reason under `result_packet_omissions`.
`sprintctl import` verifies every packet in the file first, then writes everything or
nothing. The copied item has a new identity and gets no Release or
Decision of its own. Read the source result back with:

```sh
sprintctl result packet export --item-id NEW_ID --imported --output result.json
```

An item copied more than once can hold several source packets. `--imported` writes the
newest and says how many the item retains; the others stay in its events.

Limits:

- A record that no other record names (a note, commit, blocker or reference) can be
  dropped without a broken join. Only a packet digest you hold separately shows that.
- Anyone can recompute the digests of a packet they edited. The digests show change
  against an expectation, not who wrote the packet.
- A blocker in another repository is counted, not listed. The count is unknown when a
  work archive or an older server does not give it.
- A failed read shows the owner's refusal, or a fixed reason and the error type. The
  text of a connection error can hold a credential, so it is not repeated.
- A served export makes several reads, not one snapshot. The packet says so.
- Fields that sprintctl uses for a session id, replay key, correlation reference, claim
  token, host name, worktree, instance or process id are taken out, and the record lists
  them under `removed`. They are known by name, whatever the case and separators
  (`hostName`, `HOST-NAME`). A value under another name, such as `host`, stays. Free text that quotes
  a session id of the same item gets `[session handle removed]`, if the id has at least
  16 characters and a digit. Free text can still hold a shorter id, one from another
  item, or a replay key or host name.
- Content that a digest covers cannot be changed. When it holds such a field or session
  id, the export is refused and names the field. This covers the item, Releases, reports,
  receipts and effect records.
- The packet of a copied item keeps the event that holds the source's packet, and lists
  the packet itself under `removed`.
- Content that looks like a credential is refused.
- A refusal names a record by its position and never repeats a value from the file.

## Package saved owner responses

First save an existing acceptance-snapshot response through the bounded
[effect explanation](explain-effects.md) JSON command. Optionally save a
same-repository/item continuation response through [run brief](resume-work.md).
Then package the supplied files:

```sh
sprintctl result packet create --acceptance acceptance.json --continuation continuation.json --output result.json
```

Creation prints the canonical packet digest. Store or deliver that expectation
through an independent channel when integrity comparison is needed. A digest
copied from inside an untrusted packet supplies no independent expectation.
Optional `--source-ref` adds a caller-declared reference, not an authenticated
revision. A packaging timestamp is from the caller clock, not a source observation.

```sh
sprintctl result packet inspect result.json
sprintctl result packet inspect result.json --expected-sha256 sha256:YOUR_64_LOWERCASE_HEX_DIGITS --format json
```

Inspection distinguishes self-consistency, the caller's expected digest,
unverified source authenticity, different/unknown Release records, missing
receipts and incomplete owner collections. The expectation's independence is
itself unverified by the tool. A matching protected receipt cannot hide a
mismatched requested artifact. Cross-response atomicity and currentness are
not established. The snapshot identities are not seals of their whole responses.

The packet digest covers canonical JSON content, including complete embedded
responses and metadata, excluding only its own digest field. Formatting and
object-member order are outside that digest domain. Owner Release, artifact,
receipt and snapshot digests retain their own distinct meanings.

A valid conflicting read is inspectable and can exit zero. A packet self-digest
or expected-digest mismatch exits one after displaying the report. Zero is not
an acceptance verdict. Malformed versions/schemas, duplicate JSON keys,
nonfinite numbers, invalid Unicode, excessive nesting and files over2MiB are
refused. Known credential-shaped content is refused rather than silently
redacted while retaining a misleading hash.

Creation writes a private temporary file and publishes complete bytes without
overwriting an existing output. It never reads a file named inside a reference,
executes metadata, opens a database or calls an owner/network endpoint. JSON
inspection retains the complete packet and original owner responses. Text bounds
and quotes caller metadata and retains the existing bounded explanation/briefing.

In this supplied-response form, terminal Decision binding, actors, attempt history and target acknowledgment or
observation remain missing where the supplied read does not contain them. This
is not the separately guarded archival transfer fixture, a production export
endpoint, an owner import path, a resume capability or external artifact custody.
The exact contract and qualification gates are in the
[packet design](../plans/result-read-packet.md).
