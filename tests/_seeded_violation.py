"""Run one test against a product source with an ADR invariant deliberately broken.

``assert_detected`` starts pytest in a child process whose import of one module
is compiled from edited source. Nothing on disk changes. The edit must match
exactly, so a refactoring makes the seed fail instead of silently passing.
"""
from __future__ import annotations

from dataclasses import dataclass
import importlib.machinery
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
_ENV = "SPRINTCTL_TEST_SEEDED_VIOLATION"


@dataclass(frozen=True)
class Seed:
    invariant: int
    module: str
    edits: tuple[tuple[str, str], ...]
    test: str


class _SeededLoader(importlib.machinery.SourceFileLoader):
    edits: list[list[str]]

    def get_code(self, fullname):
        source = Path(self.path).read_text(encoding="utf-8")
        for old, new in self.edits:
            if source.count(old) != 1:
                raise RuntimeError(f"seed does not match {fullname} exactly once: {old!r}")
            source = source.replace(old, new)
        return compile(source, self.path, "exec")


class _SeededFinder:
    def __init__(self, module, edits):
        self.module, self.edits = module, edits

    def find_spec(self, fullname, path=None, target=None):
        if fullname != self.module:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        assert spec is not None and spec.origin is not None
        loader = _SeededLoader(fullname, spec.origin)
        loader.edits = self.edits
        spec.loader = loader
        return spec


if os.environ.get(_ENV):
    _seed = json.loads(os.environ[_ENV])
    sys.meta_path.insert(0, _SeededFinder(_seed["module"], _seed["edits"]))


def _run(tests, seed, tmp_path):
    env = {key: value for key, value in os.environ.items() if key != _ENV}
    # The child's fixture cleanup is its own; the parent suite's report counts its own fixtures.
    env.pop("SPRINTCTL_TEST_PG_CLEANUP_REPORT", None)
    if seed is not None:
        env[_ENV] = json.dumps({"module": seed.module, "edits": seed.edits})
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests._seeded_violation", "-p", "no:cacheprovider",
         f"--basetemp={tmp_path / 'child'}", *tests],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=120,
    )


def assert_detected(seed: Seed, tmp_path) -> None:
    result = _run([seed.test], seed, tmp_path)
    assert result.returncode == 1 and "1 failed" in result.stdout, (
        f"a broken invariant {seed.invariant} was not detected by {seed.test}:\n{result.stdout}\n{result.stderr}"
    )
    assert "seed does not match" not in result.stdout


def assert_unseeded_passes(seeds, tmp_path) -> None:
    # In the given order: tests of one pg module share a store and some need it empty.
    tests = list(dict.fromkeys(seed.test for seed in seeds))
    result = _run(tests, None, tmp_path)
    assert result.returncode == 0 and f"{len(tests)} passed" in result.stdout, result.stdout + result.stderr
