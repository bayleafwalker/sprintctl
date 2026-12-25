# Declared write scope

An execution reservation can declare which repository paths the work is
expected to change. The declaration is stored in the Release's acceptance
contract as `write_scope`, so it is part of the release digest.

```bash
REV=$(sprintctl item show --id 12 --json | jq -r .item.edit_revision)
sprintctl reservation reserve --item-id 12 --actor me --expected-revision "$REV" \
  --write-scope src/parser --write-scope 'tests/**/test_parser*.py'
```

It is a declaration, not a permission. sprintctl does not block writes outside
it, and no status change or decision depends on it.

- **No `write_scope`** means the scope is unknown. It never means that nothing
  was out of scope.
- **An empty list** declares that no file is expected to change. Only the API
  can express it.
- A later execution reservation without a scope freezes a different Release,
  without the declaration. Read the scope from the Release a decision names.
- `reservation overlaps` compares the scopes of active execution reservations.
  See [Overlapping scopes](#overlapping-scopes).

## Values stored before scopes were checked

Older versions stored any value under `write_scope`. A stored value that is not
a valid scope reads as no declared scope, with a warning: `item show`,
`reservation show`, `authority reserve-status`, `authority reserve-sync` and
`authority sync` print it, and their JSON has `warnings` or `reserve_warnings`.
Such a Release can still be claimed, completed, accepted, archived and restored.
Its effects follow the table below. Its stored bytes and digest are never
changed. Only new Releases and new requests are checked strictly.

An offline reserve request that still holds an invalid scope is refused by the
server and stays pending. It does not hold back the other requests.

## Effects

A declared scope does not block an effect, but the reader of the effect must use
the versions that carry it:

| Operation | Release with `write_scope` |
| --- | --- |
| `work.effect.export-proposal-v2`, `-v3` | Refused: `proposal-export-unsupported-contract` |
| `work.effect.export-proposal-v4` | Returned |
| `work.effect.basis-v1` | Refused: `effect-basis-invalid` |
| `work.effect.basis-v2` | Returned |

The older results are closed and stay byte-identical, so they cannot carry the
field. Leaving it out silently would break the release digest. v4 is v3, and
basis v2 is basis v1, with a new `schema` value and these Release fields:

- `acceptance_contract.write_scope`: the value exactly as stored, when there is
  one. Use it only to recompute the release digest.
- `declared_write_scope`: the scope in canonical form, or null when none is
  declared.
- `warnings`: says when the stored value is not a valid scope.

Both new versions still refuse a stored value that holds a decimal number or an
integer above 2^53−1, because it has no exact JSON form.

**Upgrade order.** Upgrade the server, then every consumer that reads proposal
exports or effect bases, and only then
declare a scope on work that proposes effects. A consumer still on the older
versions refuses such an effect. Work without a scope needs no consumer change.

## Patterns

Patterns are relative to the repository root and use `/`.

| Pattern | Covers |
| --- | --- |
| `src/parser` or `src/parser/` | That path and everything below it; not `src/parser2` |
| `docs/*` | Direct children of `docs` only |
| `docs/**` | Everything below `docs`, and `docs` itself |
| `**/*.py` | Every `.py` file, including at the root |

- `*` matches any characters within one segment, including none and including a
  leading dot. `?` matches one character. `**` matches zero or more whole
  segments and must be a segment by itself.
- A pattern with a wildcard must match the whole path. Only a pattern without
  one also covers what is below it.
- `[`, `]`, `{` and `}` are ordinary characters.
- Matching is case-sensitive on every platform.
- Refused: absolute paths, empty, `.` or `..` segments, `\`, and a leading `!`.
- Patterns are stored sorted, without duplicates or trailing slashes, so the
  same scope always gives the same digest.

## Repository prefix

A pattern may start with a repository id and `//`, for example
`agentops//docs/**`. Without a prefix it belongs to the repository of the
tracker that stores the Release.

- The id starts with a letter or digit and may hold letters, digits, `.`, `_`
  and `-`. It is the rule for `repo#id` references.
- `//` may appear once. An empty id and an empty path are refused.
  `agentops//**` means the whole repository.
- The path part follows the rules above and is normalised in the same way. The
  length limit covers the whole pattern.
- A scope without a prefix keeps the same bytes and release digest as before.
- Versions before 0.38.0 refuse `//`. They read a stored prefixed scope as no
  declared scope, with the warning. `work.effect.export-proposal-v4` and
  `work.effect.basis-v2` carry the string unchanged, so upgrade their consumers
  before using a prefix on work that proposes effects.

## Overlapping scopes

```bash
sprintctl reservation overlaps
sprintctl reservation overlaps --json
```

The report takes every active execution reservation of one tracker repository
and compares the declared scopes of their Releases. It lists:

- each pair of reservations with patterns that can match a common path in the
  same repository, with up to 20 pattern pairs and the total count;
- each reservation whose scope is unknown, with the reason: `none-declared`,
  `invalid-stored-scope` or `no-release`. It was not compared.

`reservations_compared` counts the reservations with a known scope. An empty
list is a known scope that overlaps nothing. Two reservations on one item are
compared and marked `same_item`.

The comparison is exact for the pattern grammar: two patterns are listed if and
only if some path is covered by both. Served mode reads
`work.read.write-scope-overlaps`, which needs `work:read`.

A report has a work limit of 1,000,000 steps, about one second. Reading the
scopes comes on top: a few milliseconds for each different scope of the largest
size, however many reservations share it. Comparing takes
steps, and so does listing an overlap, by the length of its text, so the size
of a report is limited too. It counts steps, not time, so the same scopes give
the same report. Patterns that name different repositories, or different literal
first segments, are not compared and cost little. When the limit is reached,
`pairs_not_compared` counts the reservation pairs that were left, and the text
output says `INCOMPLETE`. Those pairs may overlap. A pair is never listed in
part. A hundred reservations with a few patterns each typically fit. Hundreds of
reservations that overlap each other, long patterns, or scopes with many
wildcard patterns can reach the limit.

The report reads and refuses nothing. Its limits:

- Only reservations of one tracker repository are compared. A reservation in
  another tracker is not seen, even if its scope names the same repository.
- Scopes are declarations. Work may change files outside them.
- Locally, the tracker repository is the current repository identity (marker,
  `SPRINTCTL_REPO_ID` or directory name).

## Comparing a diff

`sprintctl.write_scope.classify` splits a diff's paths into `in_scope` and
`collateral`. Without a declared scope both are null.

Pass `repository`, the repository of the diff, and `home`, the tracker
repository. A pattern applies when its repository, or `home` if unprefixed,
equals `repository`. Give both or neither. A scope with a prefix needs both;
otherwise `classify` raises `ValueError`.

- A rename counts both its old and its new path.
- A symlink is judged by its own path, not by where it points. A write through
  a symlink appears in a Git diff at the real path if that is in the
  repository, and not at all if it is outside.
