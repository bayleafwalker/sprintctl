"""Declared write scope on a Release (agentops#2433)."""
import json

import pytest
from click.testing import CliRunner

from sprintctl import db, releases, write_scope
from sprintctl.cli import cli
from tests.test_releases import _item, _reserve


def _in_scope(pattern, path):
    result = write_scope.classify([pattern], [{"path": path}])
    assert sorted(result["in_scope"] + result["collateral"]) == [path]
    return result["in_scope"] == [path]


@pytest.mark.parametrize("pattern, path, covered", [
    ("src", "src/a.py", True),
    ("src/", "src/deep/a.py", True),
    ("src", "src", True),
    ("src", "src2/a.py", False),
    ("src", "lib/src/a.py", False),
    ("src/a.py", "src/a.pyc", False),
    ("SRC", "src/a.py", False),
    ("src", "Src/a.py", False),
    ("SRC/*", "src/a.py", False),
    ("*.py", "a.PY", False),
    ("docs/*", "docs/a.md", True),
    ("docs/*", "docs/.hidden", True),
    ("docs/*", "docs/deep/a.md", False),
    ("docs/*", "docs", False),
    ("docs/**", "docs/deep/a.md", True),
    ("docs/**", "docs", True),
    ("docs/**", "docs2/a.md", False),
    ("**/*.py", "a.py", True),
    ("**/*.py", "a/b/c.py", True),
    ("**/*.py", "a/b/c.pyi", False),
    ("**", "any/thing", True),
    ("a/**/z/*.t", "a/z/z/x.t", True),
    ("a/**/z/*.t", "a/b/x.t", False),
    ("a?.py", "ab.py", True),
    ("a?.py", "a.py", False),
    ("a?b", "a/b", False),
    ("app/[id]*.tsx", "app/[id].tsx", True),
    ("app/[id]*.tsx", "app/i.tsx", False),
    ("app/[id]", "app/[id]/page.tsx", True),
    ("*.{py,md}", "a.py", False),
    ("a.b*", "axb", False),
])
def test_pattern_grammar(pattern, path, covered):
    assert _in_scope(pattern, path) is covered


@pytest.mark.parametrize("pattern", [
    "", "/", "/abs", "./src", "src/./a", "../up", "src/../etc", "src//a//b", "src///a", "src//", "//a", "s c//a", "-src//a", "src//!a", "src//../a", "!src",
    "src\\a", "a\0b", "a**", "src/**.py", "x" * 1025, 3, None,
])
def test_invalid_patterns_are_refused(pattern):
    with pytest.raises(ValueError, match="write_scope"):
        releases.normalize_acceptance_contract({"write_scope": [pattern]})


@pytest.mark.parametrize("value", ["src", None, {"src": 1}, ["a"] * 257])
def test_scope_must_be_a_bounded_list(value):
    with pytest.raises(ValueError, match="write_scope"):
        releases.normalize_acceptance_contract({"write_scope": value})


def test_equivalent_scopes_have_one_canonical_form():
    contract = releases.normalize_acceptance_contract({"write_scope": ["tests/", "src", "tests"]})
    assert contract == {"write_scope": ["src", "tests"]}
    assert releases.normalize_acceptance_contract(contract) == contract


def test_rename_counts_both_paths():
    result = write_scope.classify(["src"], [
        {"path": "src/new.py", "old_path": "lib/old.py"},
        {"path": "lib/new.py", "old_path": "src/old.py"},
        {"path": "src/new.py"},
    ])
    assert result == {
        "declared": True,
        "in_scope": ["src/new.py", "src/old.py"],
        "collateral": ["lib/new.py", "lib/old.py"],
    }


def test_symlink_is_judged_by_its_own_path(tmp_path, monkeypatch):
    (tmp_path / "outside").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "link").symlink_to(tmp_path / "outside")
    monkeypatch.chdir(tmp_path)
    assert write_scope.classify(["src"], [{"path": "src/link"}, {"path": "outside/f"}]) == {
        "declared": True, "in_scope": ["src/link"], "collateral": ["outside/f"]}


def test_missing_scope_is_unknown_and_empty_scope_is_not():
    changes = [{"path": "a"}]
    assert write_scope.classify(None, changes) == {
        "declared": False, "in_scope": None, "collateral": None}
    assert write_scope.classify([], changes) == {
        "declared": True, "in_scope": [], "collateral": ["a"]}


@pytest.mark.parametrize("scope", [None, ["**"]])
@pytest.mark.parametrize("change", [
    {"path": "../x"}, {"path": "/etc/x"}, {"path": "a/"}, {"path": ""}, {"path": None},
    {"path": "a", "old_path": "b/../c"}, {"old_path": "a"}, {"path": "a", "status": "M"}, "a",
])
def test_malformed_change_is_refused_not_classified(scope, change):
    with pytest.raises(ValueError):
        write_scope.classify(scope, [change])


def test_wildcard_matching_does_not_backtrack():
    assert not _in_scope("*a" * 400 + "b", "a" * 5000)
    assert not _in_scope("**/" * 200 + "b", "/".join("a" * 500))


def test_digest_is_unchanged_without_a_scope_and_bound_with_one():
    basis = "item:00000000-0000-4000-8000-000000000000@description:v0@sha256:" + "0" * 64 + "@revise:0"
    uuid = "00000000-0000-4000-8000-000000000000"

    def digest(contract):
        return releases.release_digest(
            uuid, basis, releases.normalize_acceptance_contract(contract), [])

    # Computed by the 0.34.0 release.
    assert digest(None) == "781c75b2c0d446c34b481d30f4b2b250939e8369fd8378001c7ae0c7bee12aa7"
    assert digest({"evidence_obligations": ["review", "ci"]}) == "9a07dab527d31e629f29848143a63eb39fe463d1c6694a0f8418f311d07dfa69"
    declared = {"review_required": True, "write_scope": ["src", "docs"]}
    assert digest(declared) == digest({**declared, "write_scope": ["docs/", "src/"]})
    assert len({digest(None), digest(declared), digest({**declared, "write_scope": []})}) == 3


def _cli(db_path, *args):
    return CliRunner().invoke(cli, ["reservation", "reserve", "--actor", "me", "--session-id", "s", *args])


def test_cli_freezes_the_scope_in_the_release(conn, db_path):
    item_id = _item(conn)
    revision = db.item_release_revision(conn, item_id)
    result = _cli(db_path, "--item-id", str(item_id), "--expected-revision", revision,
                  "--write-scope", "tests/", "--write-scope", "src", "--json")
    assert result.exit_code == 0, result.output
    release = db.get_release(conn, json.loads(result.stdout)["release_digest"])
    assert release["acceptance_contract"] == {"review_required": True, "write_scope": ["src", "tests"]}

    # A later reservation without a scope makes an undeclared Release current;
    # the first one keeps its declaration.
    _reserve(conn, item_id)
    assert "write_scope" not in db.current_release(conn, item_id)["acceptance_contract"]
    assert db.get_release(conn, release["release_digest"]) == release


@pytest.mark.parametrize("extra, message", [
    (["--write-scope", "src"], "requires --expected-revision"),
    (["--write-scope", "src", "--expected-revision", "REV", "--role", "observation"], "execution role"),
    (["--write-scope", "../src", "--expected-revision", "REV"], "'..'"),
    (["--expected-revision", "junk"], "valid item revision"),
    (["--write-scope", "src", "--expected-revision", "STALE"], "revision changed"),
])
def test_cli_refusals_reserve_nothing(conn, db_path, extra, message):
    item_id = _item(conn)
    revision = db.item_release_revision(conn, item_id)
    stale = revision.replace("@revise:0", "@revise:7")
    args = [{"REV": revision, "STALE": stale}.get(value, value) for value in extra]
    result = _cli(db_path, "--item-id", str(item_id), *args)
    assert result.exit_code != 0
    assert message in result.output
    assert not isinstance(result.exception, ValueError)
    assert db.list_reservations(conn, item_id) == []


def test_served_cli_sends_the_canonical_scope_and_leaves_plain_requests_alone(monkeypatch):
    from tests.test_reservations import _served_reservation_cli

    _identity, sent = _served_reservation_cli(monkeypatch)
    basis = "item:00000000-0000-4000-8000-000000000000@description:v0@sha256:" + "0" * 64
    plain = ["--item-id", "1"]
    for args in (plain, [*plain, "--expected-revision", basis, "--write-scope", "src/"]):
        result = _cli(None, *args)
        assert result.exit_code == 0, result.output
    requests = [json.loads(json.dumps(call, default=str)) for call in sent]
    assert "acceptance_contract" not in json.dumps(requests[0])
    assert "expected_revision" not in json.dumps(requests[0])
    assert '"acceptance_contract": {"review_required": true, "write_scope": ["src"]}' in json.dumps(requests[1])
    assert basis in json.dumps(requests[1])


def test_scope_that_is_not_utf8_is_refused_cleanly(conn, db_path):
    item_id = _item(conn)
    result = _cli(db_path, "--item-id", str(item_id), "--expected-revision",
                  db.item_release_revision(conn, item_id), "--write-scope", "src/\udcff")
    assert isinstance(result.exception, SystemExit) and result.exit_code == 1
    assert "must be valid UTF-8 text" in result.output
    assert db.list_reservations(conn, item_id) == []


# -- values stored before the key had a meaning ------------------------------

STORED_INVALID = ["src", ["../up"], [3], {"paths": ["src"]}, None]


def _reserve_as_before(conn, item_id, value, reserve=_reserve):
    """Freeze a Release the way a version that ignored ``write_scope`` did."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(write_scope, "normalize", lambda patterns: patterns)
        return reserve(conn, item_id, acceptance_contract={"review_required": True, "write_scope": value})


def _stored_release(conn, digest):
    return tuple(conn.execute("SELECT * FROM work_release WHERE release_digest=?", (digest,)).fetchone())


@pytest.mark.parametrize("value", STORED_INVALID)
def test_stored_invalid_scope_reads_as_undeclared_with_a_warning(conn, db_path, value):
    from tests.test_work_application import _application, _context

    item_id = _item(conn)
    row = _reserve_as_before(conn, item_id, value)
    digest = row["release_digest"]
    before = _stored_release(conn, digest)
    contract = db.get_release(conn, digest)["acceptance_contract"]
    assert contract["write_scope"] == value
    assert write_scope.declared(contract) == (None, write_scope.INVALID_STORED)
    assert releases.read_acceptance_contract(contract) == contract

    for args in (["item", "show", "--id", str(item_id)], ["reservation", "show", "--id", str(row["id"])]):
        text = CliRunner().invoke(cli, args)
        assert text.exit_code == 0 and write_scope.INVALID_STORED in text.output
        shown = CliRunner().invoke(cli, [*args, "--json"])
        assert write_scope.INVALID_STORED in shown.stdout
        json.loads(shown.stdout)

    app = _application(store=conn, backend=db)
    expected = [write_scope.INVALID_STORED]
    release = app.invoke("work.read.release", {"release_digest": digest}, _context())["release"]
    assert release["warnings"] == expected and release["acceptance_contract"] == contract
    assert app.invoke("work.read.item", {"item_id": item_id}, _context())["active_reservations"][0]["warnings"] == expected
    assert app.invoke("work.read.reservation", {"reservation_id": row["id"]}, _context())["reservation"]["warnings"] == expected

    # Settling and reserving again work; the stored bytes never change.
    db.release_reservation(conn, row["id"], actor="agent")
    _reserve(conn, item_id)
    db.record_decision(conn, item_id, "accept", actor="operator", release_digest=digest)
    assert _stored_release(conn, digest) == before


def test_a_valid_stored_scope_has_no_warning(conn, db_path):
    item_id = _item(conn)
    row = _reserve_as_before(conn, item_id, ["src/", "docs"])
    contract = db.get_release(conn, row["release_digest"])["acceptance_contract"]
    assert write_scope.declared(contract) == (["docs", "src"], None)
    assert write_scope.declared({"review_required": True}) == (None, None)
    shown = CliRunner().invoke(cli, ["item", "show", "--id", str(item_id), "--json"])
    assert "warnings" not in shown.stdout


@pytest.mark.parametrize("value", STORED_INVALID)
def test_a_new_release_is_still_checked_strictly(conn, value):
    item_id = _item(conn)
    with pytest.raises(ValueError, match="write_scope"):
        _reserve(conn, item_id, acceptance_contract={"write_scope": value})
    assert db.list_releases(conn, item_id) == []


def test_scope_carrying_versions_extend_the_published_schemas_only_by_the_scope():
    from sprintctl import effect_basis, effect_verification_export as export

    for old, new, release in (
        (effect_basis.RESULT_SCHEMA, effect_basis.RESULT_SCHEMA_V2, lambda s: s["properties"]["release"]["anyOf"][0]),
        (export.RESULT_SCHEMA_V3, export.RESULT_SCHEMA_V4, lambda s: s["properties"]["release"]),
    ):
        stripped = json.loads(json.dumps(new))
        assert "write_scope" not in json.dumps(old)
        target = release(stripped)
        del target["properties"]["acceptance_contract"]["properties"]["write_scope"]
        for name in ("declared_write_scope", "warnings"):
            del target["properties"][name]
            target["required"].remove(name)
        stripped["properties"]["schema"] = old["properties"]["schema"]
        assert stripped == json.loads(json.dumps(old))
