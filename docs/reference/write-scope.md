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
- `work.effect` proposal exports refuse a Release that declares a scope
  (`proposal-export-unsupported-contract`).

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

## Comparing a diff

`sprintctl.write_scope.classify` splits a diff's paths into `in_scope` and
`collateral`. Without a declared scope both are null.

- A rename counts both its old and its new path.
- A symlink is judged by its own path, not by where it points. A write through
  a symlink appears in a Git diff at the real path if that is in the
  repository, and not at all if it is outside.
