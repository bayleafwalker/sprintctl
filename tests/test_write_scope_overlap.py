"""Repository-prefixed write scopes and the overlap report between active reservations."""
import itertools
import json
import random
import time

import pytest

import sprintctl.cli as cli_module
from sprintctl import backend, db, releases, served, write_scope
from sprintctl.cli import cli
from tests.test_served_decisions import Env, _application, _context
from tests.test_served_routes import _configure_served_repo
from tests.test_write_scope import _reserve_as_before

OPERATION = "work.read.write-scope-overlaps"
HOME = "served-guard-test"


# --- grammar ----------------------------------------------------------------


@pytest.mark.parametrize("given, stored", [
    ("agentops//docs/**", "agentops//docs/**"),
    ("a.b_c-1//src/", "a.b_c-1//src"),
    ("x//**", "x//**"),
    ("x//**/*.py", "x//**/*.py"),
])
def test_a_repository_prefix_is_kept_and_the_path_normalised(given, stored):
    assert write_scope.normalize([given]) == [stored]


@pytest.mark.parametrize("pattern", [
    "r//", "r///", "//a", "r//a//b", "r///a", "r//a//", ".r//a", "_r//a", "r r//a", "r/s//a",
    "r//./a", "r//a/../b", "r//!a", "r//a**", "r//a\\b", "!r//a",
])
def test_a_malformed_prefix_is_refused(pattern):
    with pytest.raises(ValueError, match="write_scope"):
        write_scope.normalize([pattern])


def test_a_contract_without_a_prefix_keeps_its_bytes_and_digest():
    contract = releases.normalize_acceptance_contract(
        {"review_required": True, "write_scope": ["src/", "docs/*", "a b/**"]})
    assert json.dumps(contract) == '{"review_required": true, "write_scope": ["a b/**", "docs/*", "src"]}'
    # Recorded from the version before prefixes existed.
    revision = f"item:00000000-0000-4000-8000-000000000001@description:v1@sha256:{'0' * 64}@revise:0"
    assert releases.release_digest("00000000-0000-4000-8000-000000000001", revision, contract, []) == GOLDEN


GOLDEN = "a6b7f46886cfb2ff6e5d5d59ee1c14667173c2b9be9b96a8fc93f30b15a31f7c"


# --- a diff against a scope -------------------------------------------------


def test_classify_applies_a_pattern_to_its_own_repository_only():
    scope = ["docs", "other//src"]
    changes = [{"path": "docs/a"}, {"path": "src/b"}]
    home = write_scope.classify(scope, changes, repository="home", home="home")
    assert home["in_scope"] == ["docs/a"] and home["collateral"] == ["src/b"]
    other = write_scope.classify(scope, changes, repository="other", home="home")
    assert other["in_scope"] == ["src/b"] and other["collateral"] == ["docs/a"]
    third = write_scope.classify(scope, changes, repository="third", home="home")
    assert third["in_scope"] == [] and third["collateral"] == ["docs/a", "src/b"]
    named_home = write_scope.classify(["home//docs"], changes, repository="home", home="home")
    assert named_home["in_scope"] == ["docs/a"]


@pytest.mark.parametrize("scope, arguments", [
    (["other//src"], {}),
    (["other//src"], {"repository": "other"}),
    (["other//src"], {"home": "home"}),
    (["src"], {"repository": "other"}),
    (["src"], {"home": "home"}),
])
def test_classify_refuses_to_guess_a_repository(scope, arguments):
    with pytest.raises(ValueError, match="repository"):
        write_scope.classify(scope, [{"path": "src/a"}], **arguments)


# --- two scopes against each other ------------------------------------------


def _meet(first, second, first_home="h", second_home="h"):
    found = write_scope.overlaps(first, second, first_home=first_home, second_home=second_home)
    reverse = write_scope.overlaps(second, first, first_home=second_home, second_home=first_home)
    assert sorted(found) == sorted([a, b] for b, a in reverse)
    return found


@pytest.mark.parametrize("first, second, meet", [
    ("src", "src/a.py", True),
    ("src", "src2", False),
    ("src/a", "src/b", False),
    ("docs/*", "docs", True),
    ("docs/*", "docs/a", True),
    ("docs/*", "docs/a/b", False),
    ("docs/*", "docs/a/*", False),
    ("docs/**", "docs2/**", False),
    ("**/*.py", "src/**", True),
    ("**/*.py", "src/*.md", False),
    ("*.py", "*.md", False),
    ("a*", "*b", True),
    ("a*c", "a*d", False),
    ("a?c", "ab?", True),
    ("?", "??", False),
    (".?", "?.", False),
    (".*", "*.", True),
    ("a/[b]", "a/b", False),
    ("a/*.{py}", "a/x.py", False),
    ("Src/*", "src/*", False),
    ("**", "**/z", True),
])
def test_overlap_examples(first, second, meet):
    assert _meet([first], [second]) == ([[first, second]] if meet else [])


def test_overlap_needs_the_same_repository():
    assert _meet(["r//src"], ["src"]) == []
    assert _meet(["r//src"], ["src"], second_home="r") == [["r//src", "src"]]
    assert _meet(["src"], ["src"], first_home="a", second_home="b") == []
    assert _meet(["a//src"], ["a//src/x"], first_home="b", second_home="c") == [["a//src", "a//src/x"]]
    assert _meet([], ["**"]) == []


def _covered(pattern, paths):
    return frozenset(path for path in paths if write_scope._covers(pattern, path.split("/")))


def _check_against_enumeration(patterns, paths):
    covered = {pattern: _covered(pattern, paths) for pattern in patterns}
    wrong = [
        (a, b) for a, b in itertools.combinations_with_replacement(patterns, 2)
        if bool(write_scope.overlaps([a], [b], first_home="h", second_home="h")) != bool(covered[a] & covered[b])
    ]
    assert not wrong, wrong[:10]


def _words(alphabet, longest):
    return ["".join(w) for n in range(1, longest + 1) for w in itertools.product(alphabet, repeat=n)]


def test_segment_overlap_agrees_with_enumeration():
    patterns = [p for p in _words("a.*?", 3) if p not in (".", "..") and "**" not in p]
    paths = [p for p in _words("ab.", 6) if p not in (".", "..")]
    _check_against_enumeration(patterns, paths)


def test_path_overlap_agrees_with_enumeration():
    segments = ["a", "b", "*", "?", "a*", ".?", "**"]
    patterns = ["/".join(p) for n in (1, 2, 3) for p in itertools.product(segments, repeat=n)]
    names = ["a", "b", "aa", ".a"]
    paths = ["/".join(p) for n in range(1, 6) for p in itertools.product(names, repeat=n)]
    _check_against_enumeration(patterns, paths)


def test_adversarial_patterns_stay_polynomial():
    started = time.monotonic()
    stars = ["*a" * 511 + "b", "*a" * 511 + "c"]
    assert write_scope.overlaps(stars[:1], stars[1:], first_home="h", second_home="h") == []
    globstars = ["/".join(["**", "a"] * 100) + "/b", "/".join(["a", "**"] * 100) + "/c"]
    assert write_scope.overlaps(globstars[:1], globstars[1:], first_home="h", second_home="h") == []
    assert write_scope.overlaps(globstars[:1], [globstars[1][:-1] + "b"], first_home="h", second_home="h")
    assert write_scope.overlaps([stars[0]], ["?" * 200], first_home="h", second_home="h") == []
    assert time.monotonic() - started < 20


# --- the whole report -------------------------------------------------------


def _rows(scopes):
    return [{"id": n, "item_id": n % 3, "actor": "a", "acceptance_contract": {"write_scope": scope}}
            for n, scope in enumerate(scopes, 1)]


def test_the_report_agrees_with_enumeration():
    """Grouping may only skip pattern pairs that cannot meet."""
    segments = ["a", "b", "*", "?", "a*", ".?", "**"]
    names = ["a", "b", "aa", ".a"]
    paths = ["/".join(p) for n in range(1, 5) for p in itertools.product(names, repeat=n)]
    pool = ["/".join(p) for n in (1, 2) for p in itertools.product(segments, repeat=n)]
    covered = {pattern: _covered(pattern, paths) for pattern in pool}
    pool += [f"{repository}//{pattern}" for repository in ("h", "o") for pattern in pool]
    chosen = random.Random(1)
    for _ in range(150):
        scopes = [sorted(set(chosen.sample(pool, chosen.randint(0, 6)))) for _ in range(5)]
        expected = []
        for (i, first), (j, second) in itertools.combinations(enumerate(scopes, 1), 2):
            pairs = []
            for a, b in itertools.product(first, second):
                (ra, pa), (rb, pb) = (p.split("//") if "//" in p else ("h", p) for p in (a, b))
                if ra == rb and covered[pa] & covered[pb]:
                    pairs.append([a, b])
            if pairs:
                expected.append(([i, j], pairs[:20], len(pairs)))
        report = write_scope.overlap_report(_rows(scopes), home="h")
        assert report["pairs_not_compared"] == 0
        assert [([r["id"] for r in found["reservations"]], found["patterns"], found["pattern_pairs"])
                for found in report["overlaps"]] == expected, scopes


def test_the_work_limit_counts_what_was_left_out(monkeypatch):
    rows = _rows([["a*/x", f"m{n}/*"] for n in range(6)])
    full = write_scope.overlap_report(rows, home="h")
    assert full["pairs_not_compared"] == 0 and len(full["overlaps"]) == 15
    seen = []
    for budget in range(0, 2400, 40):
        monkeypatch.setattr(write_scope, "WORK_BUDGET", budget)
        report = write_scope.overlap_report(rows, home="h")
        assert report == write_scope.overlap_report(rows, home="h")
        done = 15 - report["pairs_not_compared"]
        # A reservation pair is reported in full or counted as not compared.
        assert report["overlaps"] == full["overlaps"][:done]
        assert report["reservations_compared"] == 6 and report["unknown_scope"] == []
        seen.append(done)
    assert seen == sorted(seen) and seen[0] == 0 and seen[-1] == 15 and 0 < seen[len(seen) // 4] < 15


@pytest.mark.parametrize("pattern", [
    lambda n, i: f"**/x{n}_{i}/**",
    lambda n, i: "**/a/" * 200 + f"x{n}_{i}",
    lambda n, i: ("?" * 900 if n % 2 else "*a" * 450) + f"b{n}_{i}",
])
def test_large_scopes_stop_at_the_work_limit(pattern):
    rows = _rows([[pattern(n, i) for i in range(256)] for n in range(20)])
    started = time.monotonic()
    report = write_scope.overlap_report(rows, home="h")
    assert report["pairs_not_compared"] > 0
    assert time.monotonic() - started < 20


@pytest.mark.parametrize("scope,actor", [
    (["src"], "a"),
    (["/".join(["x"] * n) for n in range(496, 501)], "a"),
    (["src"], "a" * 5000),
    (["\U0001d11e" * 500 + f"{n}/**" for n in range(5)], "a"),
], ids=["many-pairs", "long-patterns", "long-names", "escaped-text"])
def test_the_size_of_a_report_is_limited_too(scope, actor):
    rows = [{**row, "actor": actor} for row in _rows([scope] * 600)]
    report = write_scope.overlap_report(rows, home="h")
    listed = len(report["overlaps"])
    assert listed and listed + report["pairs_not_compared"] == 600 * 599 // 2
    assert len(json.dumps(report)) < 3_000_000


def test_a_shared_scope_is_read_once(monkeypatch):
    calls, real = [], write_scope.declared
    monkeypatch.setattr(write_scope, "declared", lambda contract: calls.append(contract) or real(contract))
    rows = _rows([["src"], ["src"], ["docs"], ["src"]])
    rows += [{**rows[0], "id": 90 + n, "acceptance_contract": contract}
             for n, contract in enumerate([{}, {"write_scope": None}, {"write_scope": ""}, {}])]
    report = write_scope.overlap_report(rows, home="h")
    assert len(calls) == 5
    assert report["reservations_compared"] == 4 and len(report["overlaps"]) == 3
    assert [entry["reason"] for entry in report["unknown_scope"]] == [
        "none-declared", "invalid-stored-scope", "invalid-stored-scope", "none-declared"]


def test_a_hundred_reservations_that_all_overlap_fit():
    report = write_scope.overlap_report(
        _rows([["src/**", f"docs/{n}.md", "tests/**"] for n in range(100)]), home="h")
    assert len(report["overlaps"]) == 4950 and report["pairs_not_compared"] == 0


def test_scopes_that_cannot_meet_cost_next_to_nothing():
    rows = _rows([[f"r{n}d{i}/**" for i in range(256)] + [f"o{n}//**"] for n in range(100)])
    report = write_scope.overlap_report(rows, home="h")
    assert report["pairs_not_compared"] == 0 and report["overlaps"] == []


# --- the report on a store --------------------------------------------------


def _report(env):
    return env.invoke(OPERATION, {})


def _holder(row, item, actor):
    return {"id": row["id"], "item_id": item, "actor": actor}


class OverlapReportContract:
    """Run once per backend; ``env.app.repo_id`` is the tracker repository."""

    def _reserve(self, env, item, actor="a", role="execution", scope=None, **kwargs):
        if scope is not None:
            kwargs["acceptance_contract"] = {"review_required": True, "write_scope": scope}
        return env.backend.reserve(env.store, item, actor=actor, role=role,
                                   session_id=f"secret-session-{item}-{actor}", **kwargs)

    def test_active_execution_reservations_are_compared(self, env):
        items = [env.new_item() for _ in range(9)]
        one = self._reserve(env, items[0], "one", scope=["src", "docs/*.md"],
                            correlation_ref="secret-correlation")
        two = self._reserve(env, items[1], "two", scope=["src/parser/**", "other//lib"])
        unscoped = self._reserve(env, items[2], "three")
        invalid = _reserve_as_before(
            env.store, items[3], ["/secret-invalid"],
            reserve=lambda _store, item, **kwargs: self._reserve(env, item, "four", **kwargs))
        self._reserve(env, items[4], "five", scope=[])
        gone = self._reserve(env, items[5], "six", scope=["src"])
        env.backend.release_reservation(env.store, gone["id"], actor="six")
        self._reserve(env, items[6], "seven", scope=["src"])
        replacement = self._reserve(env, items[6], "eight", scope=["elsewhere"], interrupt_existing=True)
        self._reserve(env, items[7], "watcher", role="observation")
        self._reserve(env, items[7], "verifier", role="verification")
        again = self._reserve(env, items[0], "nine", scope=[f"{env.app.repo_id}//docs"])
        far = self._reserve(env, items[8], "ten", scope=["other//lib/x", "third//src"])

        result = _report(env)

        assert replacement["state"] == "active"
        assert result == {
            "reservations_compared": 6,
            "pairs_not_compared": 0,
            "overlaps": [
                {"reservations": [_holder(one, items[0], "one"), _holder(two, items[1], "two")],
                 "same_item": False, "patterns": [["src", "src/parser/**"]], "pattern_pairs": 1},
                {"reservations": [_holder(one, items[0], "one"), _holder(again, items[0], "nine")],
                 "same_item": True, "patterns": [["docs/*.md", f"{env.app.repo_id}//docs"]], "pattern_pairs": 1},
                {"reservations": [_holder(two, items[1], "two"), _holder(far, items[8], "ten")],
                 "same_item": False, "patterns": [["other//lib", "other//lib/x"]], "pattern_pairs": 1},
            ],
            "unknown_scope": [
                {**_holder(unscoped, items[2], "three"), "reason": "none-declared"},
                {**_holder(invalid, items[3], "four"), "reason": "invalid-stored-scope"},
            ],
        }
        assert "secret" not in json.dumps(result)

    def test_a_reservation_from_before_releases_is_listed_as_unknown(self, env):
        before = _report(env)
        item = env.new_item()
        self._insert_without_release(env, item)
        (row,) = env.backend.list_reservations(env.store, item)
        after = _report(env)
        assert [found for found in after["unknown_scope"] if found not in before["unknown_scope"]] == [
            {**_holder(row, item, "old"), "reason": "no-release"}]
        assert after["reservations_compared"] == before["reservations_compared"]

    def test_listed_pairs_are_capped_and_all_counted(self, env):
        many = [f"capped/{n:02}" for n in range(25)]
        self._reserve(env, env.new_item(), scope=["capped"])
        self._reserve(env, env.new_item(), scope=many)
        (found,) = [row for row in _report(env)["overlaps"] if row["pattern_pairs"] == 25]
        assert found["patterns"] == [["capped", pattern] for pattern in many[:20]]


@pytest.fixture
def env(conn):
    def new_item(status="active"):
        sprint = db.create_sprint(conn, "S", status="active")
        item = db.create_work_item(conn, sprint, db.get_or_create_track(conn, sprint, "main"), "Ship")
        db.set_work_item_status(conn, item, status)
        return item

    return Env(app=_application(store=conn, backend=db, repo_id=HOME), backend=db, store=conn,
               new_item=new_item, legacy_item=None)


class TestSqliteOverlapReport(OverlapReportContract):
    def _insert_without_release(self, env, item):
        with db.legacy_import_gate(env.store):
            env.store.execute("INSERT INTO reservation(work_item_id, session_id, actor, role) "
                              "VALUES (?, 'old-session', 'old', 'execution')", (item,))
        env.store.commit()

    def test_the_report_is_one_query_and_writes_nothing(self, env):
        for n in range(3):
            self._reserve(env, env.new_item(), scope=["src"])
        statements, changes = [], env.store.total_changes
        env.store.set_trace_callback(statements.append)
        try:
            assert len(db.write_scope_overlaps(env.store, home=HOME)["overlaps"]) == 3
        finally:
            env.store.set_trace_callback(None)
        assert len(statements) == 1 and statements[0].startswith("SELECT")
        assert env.store.total_changes == changes


def test_a_reservation_without_a_release_is_unknown():
    rows = [{"id": 2, "item_id": 1, "actor": "b", "acceptance_contract": None},
            {"id": 1, "item_id": 1, "actor": "a", "acceptance_contract": None}]
    assert write_scope.overlap_report(rows, home="h") == {
        "reservations_compared": 0, "overlaps": [], "pairs_not_compared": 0,
        "unknown_scope": [{"id": n, "item_id": 1, "actor": a, "reason": "no-release"}
                          for n, a in ((1, "a"), (2, "b"))],
    }


# --- CLI --------------------------------------------------------------------


def _two_reservations(env):
    contract = OverlapReportContract()
    first, second, third = env.new_item(), env.new_item(), env.new_item()
    one = contract._reserve(env, first, "alice", scope=["src"])
    two = contract._reserve(env, second, "bob", scope=[f"{HOME}//src/a.py"])
    three = contract._reserve(env, third, "carol")
    return (first, second, third), (one, two, three)


def _expected_text(items, rows):
    (first, second, third), (one, two, three) = items, rows
    return (
        "Declared write scopes compared: 2 active execution reservation(s), 1 overlapping pair(s).\n"
        f"  reservation #{one['id']} (item #{first}, alice) and reservation #{two['id']} (item #{second}, bob)\n"
        f"    src  <>  {HOME}//src/a.py\n"
        "Scope unknown, so not compared:\n"
        f"  reservation #{three['id']} (item #{third}, carol): none-declared\n"
        "This reports declarations. It refuses nothing.\n"
    )


def test_cli_reports_locally_for_the_current_repository(env, runner, monkeypatch):
    monkeypatch.setenv("SPRINTCTL_REPO_ID", HOME)
    items, rows = _two_reservations(env)
    text = runner.invoke(cli, ["reservation", "overlaps"])
    assert text.exit_code == 0, text.output
    assert text.output == _expected_text(items, rows)
    shown = runner.invoke(cli, ["reservation", "overlaps", "--json"])
    assert json.loads(shown.output) == _report(env)


@pytest.fixture
def served_cli(env, runner, tmp_path, monkeypatch):
    """Run the CLI in served mode, answering each call from ``env``'s application."""
    # No client runs here, so its minimum Python does not apply (the PostgreSQL job uses 3.11).
    monkeypatch.setattr(backend, "SERVED_MIN_PYTHON", (3, 11))
    _configure_served_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(cli_module, "_get_store", lambda _obj: pytest.fail("a served read opened a store"))
    monkeypatch.setattr(db, "get_connection", lambda *a, **k: pytest.fail("a served read opened SQLite"))

    def go(*args, fail=None):
        async def invoke(_profile, operation, arguments, *, repo_id, **_kwargs):
            assert (operation, arguments, repo_id) == (OPERATION, {}, HOME)
            if fail is not None:
                raise fail
            return json.loads(json.dumps(env.app.invoke(operation, arguments, _context("alice"))))

        monkeypatch.setattr(served, "_invoke_operation", invoke)
        return runner.invoke(cli, ["reservation", "overlaps", *args])

    return go


def test_cli_reports_through_the_served_application(env, served_cli):
    items, rows = _two_reservations(env)
    text = served_cli()
    assert text.exit_code == 0, text.output
    assert text.output == _expected_text(items, rows)
    shown = served_cli("--json")
    assert json.loads(shown.output) == _report(env)


def test_cli_names_the_pairs_it_did_not_compare(env, served_cli, monkeypatch):
    _two_reservations(env)
    monkeypatch.setattr(write_scope, "WORK_BUDGET", 0)
    text = served_cli()
    assert text.exit_code == 0, text.output
    assert "INCOMPLETE: 1 reservation pair(s) were not compared" in text.output
    assert "<>" not in text.output
    assert json.loads(served_cli("--json").output)["pairs_not_compared"] == 1


def test_cli_says_when_the_server_is_older(served_cli):
    errors = pytest.importorskip("vuoro_client.errors")
    result = served_cli(fail=errors.OperationNotFoundError(OPERATION))
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
    assert "served-operation-unavailable" in result.output and "older than this command" in result.output
    assert "Traceback" not in result.output


def test_cli_keeps_any_other_served_failure_an_error(served_cli):
    result = served_cli(fail=RuntimeError("boom"))
    assert result.exit_code == 1 and "served reservation overlaps failed" in result.output
    assert "older than this command" not in result.output


def test_doctor_does_not_require_the_operation():
    from sprintctl.served_routes import doctor_probe_operations

    assert OPERATION not in doctor_probe_operations()
