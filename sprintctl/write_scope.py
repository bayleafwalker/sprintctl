"""Declared write scope: which repository paths a Release expects to change.

A Release's ``acceptance_contract`` may carry ``write_scope``, a list of
patterns over repository-relative paths (agentops#2433).  This module owns the
pattern grammar and the comparison of a diff's paths with it.  It is pure: it
reads no repository or file system, and no lifecycle transition consults it.
The grammar is documented in ``docs/reference/write-scope.md``.

A contract without ``write_scope`` has an unknown scope, never an empty one.
"""

from __future__ import annotations

import fnmatch
import re
from typing import Any, Iterable, Mapping

MAX_PATTERNS = 256
MAX_PATTERN_LENGTH = 1024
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


def _normalize_pattern(pattern: Any) -> str:
    label = "write_scope pattern"
    if isinstance(pattern, str):
        if len(pattern) > MAX_PATTERN_LENGTH:
            raise ValueError(f"{label} must be at most {MAX_PATTERN_LENGTH} characters")
        try:
            pattern.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(f"{label} {pattern!r} must be valid UTF-8 text") from None
        if pattern.startswith("!"):
            raise ValueError(f"{label} {pattern!r}: exclusions are not supported")
        if "\\" in pattern:
            raise ValueError(f"{label} {pattern!r} must use '/' and has no escapes")
        if pattern.endswith("/"):
            pattern = pattern[:-1]
    if any("**" in segment and segment != "**" for segment in _segments(pattern, label)):
        raise ValueError(f"{label} {pattern!r}: '**' must be a whole path segment")
    return pattern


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
    write_scope: list[str] | None, changes: Iterable[Mapping[str, str]]
) -> dict[str, Any]:
    """Split a diff's changed paths into in-scope and collateral ones.

    ``write_scope`` is the Release's declared list, or ``None`` when the
    contract has none.  Each change is ``{"path": ...}``, plus ``"old_path"``
    for a rename, whose two paths both count.  A path is compared as the diff
    names it: case-sensitively, and a symlink by its own path, not its target.
    A malformed path raises ``ValueError`` rather than counting as either.
    """
    paths: dict[str, list[str]] = {}
    for change in changes:
        if not isinstance(change, Mapping) or "path" not in change or set(change) - {"path", "old_path"}:
            raise ValueError("a change must have 'path' and optionally 'old_path'")
        for path in change.values():
            paths[path] = _segments(path, "changed path")
    if write_scope is None:
        return {"declared": False, "in_scope": None, "collateral": None}
    scope = normalize(write_scope)
    in_scope = {
        path for path, segments in paths.items()
        if any(_covers(pattern, segments) for pattern in scope)
    }
    return {
        "declared": True,
        "in_scope": sorted(in_scope),
        "collateral": sorted(set(paths) - in_scope),
    }
