"""Declared write scope: which repository paths a Release expects to change.

A Release's ``acceptance_contract`` may carry ``write_scope``, a list of
patterns over repository-relative paths (agentops#2433).  A pattern may start
with ``<repo-id>//``; without it the pattern belongs to the tracker repository.
This module owns the pattern grammar, the comparison of a diff's paths with a
scope and of two scopes with each other.  It is pure: it reads no repository or
file system, and no lifecycle transition consults it.
The grammar is documented in ``docs/reference/write-scope.md``.

A contract without ``write_scope`` has an unknown scope, never an empty one.
"""

from __future__ import annotations

import fnmatch
import itertools
import json
import re
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

from .backend import REPO_ID_PATTERN

MAX_PATTERNS = 256
MAX_PATTERN_LENGTH = 1024
#: Overlapping pattern pairs listed for two reservations; all are counted.
MAX_REPORTED_PAIRS = 20
#: Comparison steps one overlap report may take, about a second of work.  It
#: counts steps, not time, so the same input gives the same report.
WORK_BUDGET = 1_000_000
#: Steps for listing one overlapping pair, besides its text.  A served result is
#: validated and encoded as well, so its size needs the same limit.
LISTING_STEPS = 100
#: Shown wherever a stored value is not a scope this module accepts.
INVALID_STORED = "the stored write_scope is not a valid scope and reads as no declared scope"


def _segments(value: Any, label: str) -> list[str]:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string")
    if "\0" in value:
        raise ValueError(f"{label} {value!r} must not contain NUL")
    segments = value.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise ValueError(
            f"{label} {value!r} must be relative to the repository root, "
            "without empty, '.' or '..' segments"
        )
    return segments


def _split(pattern: str) -> tuple[str | None, str]:
    """A normalised pattern's repository, if it names one, and its path pattern."""
    repository, separator, path = pattern.partition("//")
    return (repository, path) if separator else (None, pattern)


def _normalize_pattern(pattern: Any) -> str:
    label = "write_scope pattern"
    prefix = ""
    if isinstance(pattern, str):
        if len(pattern) > MAX_PATTERN_LENGTH:
            raise ValueError(f"{label} must be at most {MAX_PATTERN_LENGTH} characters")
        try:
            pattern.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(f"{label} {pattern!r} must be valid UTF-8 text") from None
        # A second "//" or an empty path fails the segment check below.
        repository, separator, path = pattern.partition("//")
        if separator:
            if not re.fullmatch(REPO_ID_PATTERN, repository):
                raise ValueError(f"{label} {pattern!r}: '//' must follow a repository id")
            prefix, pattern = repository + "//", path
        if pattern.startswith("!"):
            raise ValueError(f"{label} {prefix + pattern!r}: exclusions are not supported")
        if "\\" in pattern:
            raise ValueError(f"{label} {pattern!r} must use '/' and has no escapes")
        if pattern.endswith("/"):
            pattern = pattern[:-1]
    if any("**" in segment and segment != "**" for segment in _segments(pattern, label)):
        raise ValueError(f"{label} {pattern!r}: '**' must be a whole path segment")
    return prefix + pattern


def normalize(patterns: Any) -> list[str]:
    """Validate patterns; return them sorted, unique and without a trailing slash."""
    if not isinstance(patterns, list) or len(patterns) > MAX_PATTERNS:
        raise ValueError(
            f"acceptance_contract.write_scope must be a list of at most {MAX_PATTERNS} path patterns"
        )
    return sorted({_normalize_pattern(pattern) for pattern in patterns})


def declared(contract: Mapping[str, Any]) -> tuple[list[str] | None, str | None]:
    """Read a stored contract's scope as ``(patterns, warning)``.

    Contracts stored before ``write_scope`` had a meaning may hold any value
    under that key.  Such a value is not an error: it declares no scope, and
    the warning says so.  The stored value itself is never changed.
    """
    if "write_scope" not in contract:
        return None, None
    try:
        return normalize(contract["write_scope"]), None
    except ValueError:
        return None, INVALID_STORED


def _covers(pattern: str, path: list[str]) -> bool:
    parts = pattern.split("/")
    if "*" not in pattern and "?" not in pattern:
        return path[: len(parts)] == parts
    # Every path position reachable after consuming each pattern segment.
    positions = {0}
    for part in parts:
        if not positions:
            return False
        if part == "**":
            positions = set(range(min(positions), len(path) + 1))
            continue
        # fnmatch would read '[' as a character class; here it is literal.
        matches = re.compile(fnmatch.translate(part.replace("[", "[[]"))).match
        positions = {at + 1 for at in positions if at < len(path) and matches(path[at])}
    return len(path) in positions


def classify(
    write_scope: list[str] | None,
    changes: Iterable[Mapping[str, str]],
    *,
    repository: str | None = None,
    home: str | None = None,
) -> dict[str, Any]:
    """Split a diff's changed paths into in-scope and collateral ones.

    ``write_scope`` is the Release's declared list, or ``None`` when the
    contract has none.  Each change is ``{"path": ...}``, plus ``"old_path"``
    for a rename, whose two paths both count.  A path is compared as the diff
    names it: case-sensitively, and a symlink by its own path, not its target.
    A malformed path raises ``ValueError`` rather than counting as either.

    ``repository`` is the repository the diff is from and ``home`` the tracker
    repository, which unprefixed patterns belong to.  Give both or neither; a
    scope that names a repository needs both, else this raises ``ValueError``.
    """
    paths: dict[str, list[str]] = {}
    for change in changes:
        if not isinstance(change, Mapping) or "path" not in change or set(change) - {"path", "old_path"}:
            raise ValueError("a change must have 'path' and optionally 'old_path'")
        for path in change.values():
            paths[path] = _segments(path, "changed path")
    if write_scope is None:
        return {"declared": False, "in_scope": None, "collateral": None}
    scope = [_split(pattern) for pattern in normalize(write_scope)]
    if (repository is None) != (home is None) or (
        repository is None and any(named is not None for named, _ in scope)
    ):
        raise ValueError("comparing this scope needs both the diff's repository and the tracker's")
    applying = [path for named, path in scope if (named or home) == repository]
    in_scope = {
        path for path, segments in paths.items()
        if any(_covers(pattern, segments) for pattern in applying)
    }
    return {
        "declared": True,
        "in_scope": sorted(in_scope),
        "collateral": sorted(set(paths) - in_scope),
    }


class _BudgetSpent(Exception):
    pass


class _Work:
    """The steps one comparison may still take, and its segment results."""

    def __init__(self, budget: float):
        self.left = budget
        # Per comparison, so that what is charged depends only on the input.
        self.segments: dict[tuple[str, str], bool] = {}

    def spend(self, steps: int = 1) -> None:
        self.left -= steps
        if self.left < 0:
            raise _BudgetSpent


def _intersects(
    first: Sequence[str], second: Sequence[str], run: str,
    take: Callable[[str | None, str | None, int], int | None], accept: int, work: _Work,
) -> bool:
    """Whether two wildcard sequences can match one common sequence.

    ``run`` is the token that matches any number of elements, at either level:
    ``*`` over characters, ``**`` over segments.  ``take`` consumes one element
    that both current tokens match (None stands for ``run``, which matches any)
    and returns the new state of the common sequence, or None if there is none.
    Each (position, position, state) is visited once, so this is polynomial.
    """
    todo = [(0, 0, 0)]
    seen = set(todo)
    while todo:
        work.spend()
        i, j, state = todo.pop()
        if i == len(first) and j == len(second) and state == accept:
            return True
        a = first[i] if i < len(first) else None
        b = second[j] if j < len(second) else None
        following = []
        if a == run:
            following.append((i + 1, j, state))
        if b == run:
            following.append((i, j + 1, state))
        if a is not None and b is not None:
            taken = take(None if a == run else a, None if b == run else b, state)
            if taken is not None:
                following.append((i if a == run else i + 1, j if b == run else j + 1, taken))
        for node in following:
            if node not in seen:
                seen.add(node)
                todo.append(node)
    return False


def _take_character(a: str | None, b: str | None, state: int) -> int | None:
    # State: 0 nothing yet, 1 ".", 2 "..", 3 a name a path segment may have.
    a, b = (None if token == "?" else token for token in (a, b))
    if a is not None and b is not None and a != b:
        return None
    # Where both sides accept any character, a letter is always the best choice.
    return min(state + 1, 3) if (a or b) == "." else 3


def _ends_agree(a: str, b: str) -> bool:
    return all(x == y or "?" in (x, y) for x, y in zip(a, b))


def _segments_meet(a: str, b: str, work: _Work) -> bool:
    """Whether some path segment matches both segment patterns."""
    meet = work.segments.get((a, b))
    if meet is None:
        work.spend(1 + (len(a) + len(b)) // 64)
        if not any(token in a or token in b for token in "*?"):
            meet = a == b
        elif "*" in a and "*" in b:
            # Each star absorbs the other's middle, so only the two ends can clash.
            meet = (_ends_agree(a[: a.index("*")], b[: b.index("*")])
                    and _ends_agree(a[::-1][: a[::-1].index("*")], b[::-1][: b[::-1].index("*")]))
        else:
            meet = _intersects(a, b, "*", _take_character, 3, work)
        work.segments[a, b] = meet
    return meet


class _Pattern(NamedTuple):
    text: str
    parts: list[str]
    #: The path of a pattern without a wildcard, else None.
    literal: str | None


#: repository -> first segment (None if it has a wildcard) -> patterns
_Scope = dict[str, dict[str | None, list[_Pattern]]]


def _prepare(patterns: list[str], home: str) -> _Scope:
    """Group normalised patterns so that those that cannot meet are never paired."""
    scope: _Scope = {}
    for text in patterns:
        named, path = _split(text)
        parts = path.split("/")
        first = None if "*" in parts[0] or "?" in parts[0] else parts[0]
        literal = None if "*" in path or "?" in path else path
        if literal is not None:
            # A pattern without a wildcard also covers everything below it.
            parts.append("**")
        scope.setdefault(named or home, {}).setdefault(first, []).append(_Pattern(text, parts, literal))
    return scope


def _meeting_pairs(first: _Scope, second: _Scope, work: _Work) -> list[list[str]]:
    def take_segment(a: str | None, b: str | None, _state: int) -> int | None:
        # Every valid segment pattern matches some segment, so ``**`` accepts any.
        return 1 if a is None or b is None or _segments_meet(a, b, work) else None

    found = []
    work.spend()
    for repository in first.keys() & second.keys():
        ours, theirs = first[repository], second[repository]
        work.spend(1 + min(len(ours), len(theirs)) // 32)
        groups = [(ours[key], theirs[key]) for key in ours.keys() & theirs.keys() if key is not None]
        if None in theirs:
            groups += [(patterns, theirs[None]) for key, patterns in ours.items() if key is not None]
        if None in ours:
            groups += [(ours[None], patterns) for patterns in theirs.values()]
        for left, right in groups:
            for a in left:
                for b in right:
                    work.spend()
                    if a.literal is not None and b.literal is not None:
                        meet = (a.literal + "/").startswith(b.literal + "/") or (
                            b.literal + "/").startswith(a.literal + "/")
                    else:
                        meet = _intersects(a.parts, b.parts, "**", take_segment, 1, work)
                    if meet:
                        found.append([a.text, b.text])
    return sorted(found)


def overlaps(
    first: list[str], second: list[str], *, first_home: str, second_home: str
) -> list[list[str]]:
    """The pattern pairs of two scopes that can match one path in one repository.

    Exact for the pattern grammar: a pair is listed if and only if some path is
    covered by both.  Each ``home`` is the tracker repository of that scope.
    """
    return _meeting_pairs(
        _prepare(normalize(first), first_home), _prepare(normalize(second), second_home), _Work(float("inf")))


def overlap_report(rows: Iterable[Mapping[str, Any]], *, home: str) -> dict[str, Any]:
    """Compare the declared scopes of active execution reservations.

    Each row has ``id``, ``item_id``, ``actor`` and ``acceptance_contract``
    (the bound Release's, or None without one).  A reservation whose scope is
    unknown is listed, never treated as overlapping nothing.  Comparing and
    listing stop after ``WORK_BUDGET`` steps; ``pairs_not_compared`` counts the reservation
    pairs left, none of which is reported in part.
    """
    compared, unknown = [], []
    read: dict[str, tuple[list[str] | None, str | None]] = {}  # many reservations can share one scope
    for row in sorted(rows, key=lambda row: row["id"]):
        holder = {key: row[key] for key in ("id", "item_id", "actor")}
        contract = row["acceptance_contract"]
        if contract is None:
            unknown.append({**holder, "reason": "no-release"})
            continue
        key = json.dumps(contract["write_scope"]) if "write_scope" in contract else ""
        if key not in read:
            read[key] = declared(contract)
        scope, warning = read[key]
        if scope is None:
            unknown.append({**holder, "reason": "invalid-stored-scope" if warning else "none-declared"})
        else:
            compared.append((holder, scope))
    work = _Work(WORK_BUDGET)
    prepared: dict[int, _Scope] = {}

    def scope_of(index: int) -> _Scope:
        if index not in prepared:
            work.spend(len(compared[index][1]))
            prepared[index] = _prepare(compared[index][1], home)
        return prepared[index]

    found, done = [], 0
    try:
        for i, j in itertools.combinations(range(len(compared)), 2):
            pairs = _meeting_pairs(scope_of(i), scope_of(j), work)
            if pairs:
                a, b = compared[i][0], compared[j][0]
                listed = pairs[:MAX_REPORTED_PAIRS]
                encoded = json.dumps([a["actor"], b["actor"], listed])
                work.spend(LISTING_STEPS + len(encoded) // 2)
                found.append({
                    "reservations": [a, b],
                    "same_item": a["item_id"] == b["item_id"],
                    "patterns": listed,
                    "pattern_pairs": len(pairs),
                })
            done += 1
    except _BudgetSpent:
        pass
    return {
        "reservations_compared": len(compared),
        "overlaps": found,
        "unknown_scope": unknown,
        "pairs_not_compared": len(compared) * (len(compared) - 1) // 2 - done,
    }
