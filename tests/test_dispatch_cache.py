"""Dispatch sidecar behaviour through the CLI and through cached reach."""

from __future__ import annotations

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier, Lock, local

import pytest
from click.testing import CliRunner

from roam.commands import cmd_affected_tests as affected
from tests.conftest import index_in_process, invoke_cli

CLI = "src/roam/cli.py"
TEST = "TESTS/test_dispatch.py"
SOURCE = "from roam.cli import R\ndef test_reads_registry():\n    return R['alpha']\n"


def _write(root, path, content):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content.encode("utf-8"))


@pytest.fixture
def indexed_project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    db = tmp_path / "external-db"
    monkeypatch.setenv("ROAM_DB_DIR", str(db))
    monkeypatch.chdir(tmp_path)
    _write(root, "pyproject.toml", "[project]\nname = 'sample'\nversion = '0.1'\n")
    _write(root, "src/roam/__init__.py", "")
    _write(root, "src/roam/commands/__init__.py", "")
    _write(root, "src/roam/commands/cmd_alpha.py", "def alpha_cmd():\n    return 1\n")
    _write(root, CLI, "R = {'alpha': ('roam.commands.cmd_alpha', 'alpha_cmd')}\n")
    _write(root, TEST, SOURCE.replace("\n", "\r\n"))
    out, rc = index_in_process(root)
    assert rc == 0, out
    monkeypatch.chdir(root)
    return root, db / "index.db.dispatch.json"


def _run(command):
    result = invoke_cli(CliRunner(), [command, "alpha_cmd"], json_mode=True)
    assert result.exit_code == 0, result.output or repr(result.exception)
    return json.loads(result.output)


def _assert_reach(command, payload):
    if command == "preflight":
        assert payload["tests"]["cli_possible"] == 1
        assert TEST in payload["tests"]["test_files"]
    else:
        assert any(row["file"] == TEST and row["kind"] == "CLI_POSSIBLE" for row in payload["tests"])


@pytest.mark.parametrize("command", ["affected-tests", "preflight"])
@pytest.mark.parametrize(
    "contents",
    [b"[" * 10_000, b'["truncated",', b'{"foreign": []}', b"null", b"\xff", b'["other", {}]'],
    ids=["deep", "truncated", "foreign", "null", "encoding", "rows"],
)
def test_invalid_sidecar_discloses_fallback_and_refreshes(indexed_project, command, contents):
    _, sidecar = indexed_project
    sidecar.write_bytes(contents)

    result = _run(command)
    _assert_reach(command, result)
    assert result["dispatch_cache"]["state"] == "unusable"
    assert result["dispatch_cache"]["read_error"]
    assert _run(command)["dispatch_cache"]["state"] == "hit"


@pytest.mark.parametrize("command", ["affected-tests", "preflight"])
def test_json_distinguishes_cache_miss_hit_and_write_failure(indexed_project, monkeypatch, command):
    _, sidecar = indexed_project
    miss = _run(command)
    _assert_reach(command, miss)
    assert miss["dispatch_cache"]["state"] == "miss"
    assert miss["dispatch_cache_definition"]
    assert _run(command)["dispatch_cache"]["state"] == "hit"
    sidecar.write_bytes(b"{")
    replace = os.replace

    def deny(src, dst, *args, **kwargs):
        if os.path.normcase(dst) == os.path.normcase(sidecar):
            raise PermissionError("simulated read-only cache directory")
        return replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", deny)
    failure = _run(command)
    _assert_reach(command, failure)
    assert failure["dispatch_cache"]["state"] == "write_failed"
    assert failure["dispatch_cache"]["read_error"]
    assert "PermissionError" in failure["dispatch_cache"]["write_error"]
    assert not list(sidecar.parent.glob(f".{sidecar.name}.*"))


@pytest.fixture
def dispatch_db(tmp_path):
    _write(tmp_path, CLI, "R = {}\nS = {}\n")
    _write(tmp_path, TEST, SOURCE)
    path = tmp_path / "index.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(
            "CREATE TABLE files (id INTEGER, path TEXT, language TEXT);"
            "CREATE TABLE symbols (id INTEGER, name TEXT, file_id INTEGER);"
            "CREATE TABLE edges (source_id INTEGER, target_id INTEGER);"
        )
        conn.executemany("INSERT INTO files VALUES (?, ?, 'python')", [(1, CLI), (2, TEST)])
        conn.execute("INSERT INTO symbols VALUES (1, 'R', 1)")
    return path


def _query(db, *, registry=(CLI, "R", {"alpha"}), exclude=()):
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        return affected._dispatch_relations(conn, db.parent, {1: registry}, [1], {"alpha"}, set(exclude))[2]


def test_read_each_fixture_name_once(monkeypatch):
    functions = affected.ast.parse(
        "@pytest.fixture(name='public')\ndef first(): pass\n"
        "@pytest.fixture(name='public')\nasync def second(): pass\n"
        "def ordinary(): pass\n"
    ).body
    calls = []
    original = affected._fixture_name

    def observe(fn):
        calls.append(fn.name)
        return original(fn)

    monkeypatch.setattr(affected, "_fixture_name", observe)
    assert affected._scope_fixtures(functions) == {"public": functions[:2]}
    assert calls == ["first", "second", "ordinary"]


def test_dispatch_root_walk_collects_binding_parents_once(tmp_path, monkeypatch):
    _write(tmp_path, CLI, "R = {}\n")
    _write(tmp_path, TEST, "from roam.cli import R\ndef test_bind():\n    key = 'alpha'\n    return R[key]\n")
    scope = affected._DispatchScope(tmp_path, {"roam.cli": CLI}, {}, {(CLI, "R")})
    fn = scope.file(TEST)["functions"]["test_bind"][0]
    calls = []
    original = affected.ast.iter_child_nodes

    def observe(node):
        if node is fn:
            calls.append(node.name)
        return original(node)

    monkeypatch.setattr(affected.ast, "iter_child_nodes", observe)
    reach = scope.reach_root(TEST, "test_bind")
    assert "alpha" in reach.may
    assert calls == ["test_bind"]


def test_group_probe_reuses_file_replies_but_retries_read_errors(tmp_path, monkeypatch):
    _write(tmp_path, CLI, "R = {}\n")
    scope = affected._DispatchScope(tmp_path, {}, {(CLI, n): 1 for n in ("a", "b", "c")}, {(CLI, "R")})
    calls = []
    path_type = type(tmp_path)
    original = path_type.read_text

    def observe(path, *args, **kwargs):
        if path == tmp_path / CLI:
            calls.append(path)
            if len(calls) == 1:
                raise OSError("transient read")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(path_type, "read_text", observe)
    assert scope.group_arity() == {}
    assert len(calls) == 2


def test_concurrent_cold_scans_leave_no_staging_files(dispatch_db, monkeypatch):
    from roam import atomic_io

    sidecar = dispatch_db.with_name("index.db.dispatch.json")
    ready = Barrier(2, timeout=120)
    installing = Lock()
    native_install = atomic_io._native_conditional_install
    replace = os.replace

    def competing_native_install(src, dst, **kwargs):
        ready.wait()
        with installing:
            return native_install(src, dst, **kwargs)

    def competing_replace(src, dst, *args, **kwargs):
        if os.path.normcase(dst) == os.path.normcase(sidecar):
            ready.wait()
            with installing:
                return replace(src, dst, *args, **kwargs)
        return replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(atomic_io, "_native_conditional_install", competing_native_install)
    monkeypatch.setattr(os, "replace", competing_replace)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(_query, [dispatch_db, dispatch_db])) == [{TEST: "alpha"}] * 2
    assert not list(dispatch_db.parent.glob(f".{sidecar.name}.*"))
    assert json.loads(sidecar.read_bytes())[1]
    assert _query(dispatch_db) == {TEST: "alpha"}


@pytest.mark.parametrize("module", ["changed_files", "file_roles", "test_conventions"])
def test_analyzer_dependency_edit_invalidates_dispatch_cache(indexed_project, monkeypatch, tmp_path, module):
    import sys

    dependency = next(
        sys.modules[name] for name in (f"roam.commands.{module}", f"roam.index.{module}") if name in sys.modules
    )
    original = os.fspath(dependency.__file__)
    copied = tmp_path / f"{module}.py"
    with open(original, "rb") as handle:
        copied.write_bytes(handle.read())
    monkeypatch.setattr(dependency, "__file__", str(copied))
    _, sidecar = indexed_project
    _run("affected-tests")
    old_key = json.loads(sidecar.read_bytes())[0]
    with copied.open("ab") as handle:
        handle.write(b"\n# analyzer source changed\n")
    data = _run("affected-tests")
    _assert_reach("affected-tests", data)
    assert json.loads(sidecar.read_bytes())[0] != old_key


def test_cache_distinguishes_index_import_mapping(dispatch_db):
    duplicate = "roam/cli.py"
    _write(dispatch_db.parent, duplicate, "R = {}\n")
    with closing(sqlite3.connect(dispatch_db)) as conn, conn:
        conn.execute("INSERT INTO files VALUES (3, ?, 'python')", (duplicate,))
    assert _query(dispatch_db) == {TEST: "alpha"}

    # Move the first candidate to the end of the index scan, with the
    # same file paths, bytes, test roots, flood and registry.
    with closing(sqlite3.connect(dispatch_db)) as conn, conn:
        conn.execute("DELETE FROM files WHERE id = 1")
        conn.execute("INSERT INTO files VALUES (1, ?, 'python')", (CLI,))
    assert _query(dispatch_db) == {}


def test_cache_distinguishes_registry_bindings(dispatch_db):
    # Same reached symbol and flood, but the imported binding is no
    # longer the registry in the dispatch scope.
    assert _query(dispatch_db) == {TEST: "alpha"}
    assert _query(dispatch_db, registry=(CLI, "S", {"alpha"})) == {}


def test_cache_distinguishes_excluded_test_roots(dispatch_db, monkeypatch):
    scans = []
    reach = affected._dispatch_reach

    def counted(scope, paths):
        scans.append(tuple(paths))
        yield from reach(scope, paths)

    monkeypatch.setattr(affected, "_dispatch_reach", counted)
    assert _query(dispatch_db, exclude=[TEST]) == {}
    assert _query(dispatch_db) == {TEST: "alpha"}
    assert _query(dispatch_db, exclude=[TEST]) == {}
    assert scans == [(TEST,)]

    # Excluding a root for the query must not hide a live source edit.
    _write(dispatch_db.parent, TEST, SOURCE.replace("alpha", "other"))
    assert _query(dispatch_db) == {}
    assert len(scans) == 2


def test_excluded_conftest_remains_part_of_dispatch_scope(dispatch_db):
    config = "TESTS/conftest.py"
    _write(dispatch_db.parent, config, "import dispatch_helper\n")
    _write(dispatch_db.parent, "dispatch_helper.py", "import subprocess\nsubprocess.run(args)\n")
    _write(dispatch_db.parent, TEST, "def test_something(): pass\n")
    with closing(sqlite3.connect(dispatch_db)) as conn, conn:
        conn.executemany("INSERT INTO files VALUES (?, ?, 'python')", [(3, config), (4, "dispatch_helper.py")])
    assert TEST in _query(dispatch_db)
    assert TEST not in _query(dispatch_db, exclude=[config])
    assert TEST in _query(dispatch_db)


def test_dispatch_prefers_named_possible_over_earlier_wildcard(dispatch_db, monkeypatch):
    def reach(scope, paths):
        yield TEST, "test_a", False, [], [], True
        yield TEST, "test_b", False, [], ["alpha"], True

    monkeypatch.setattr(affected, "_dispatch_reach", reach)
    assert _query(dispatch_db) == {TEST: "alpha"}
    assert _query(dispatch_db, exclude=[TEST]) == {}
    assert _query(dispatch_db) == {TEST: "alpha"}


def test_file_level_wildcard_is_stored_once_without_losing_named_keys(dispatch_db):
    _write(
        dispatch_db.parent,
        TEST,
        (
            "import subprocess\nfrom roam.cli import R\n"
            "def test_a(): subprocess.run(args)\n"
            "def test_b(): subprocess.run(other)\n"
            "def test_c(): return R['alpha']\n"
        ),
    )
    assert TEST in _query(dispatch_db)
    _, rows, _ = json.loads(dispatch_db.with_name("index.db.dispatch.json").read_bytes())
    assert len([r for r in rows if r[5] and not any(r[2:5])]) == 1
    assert any("alpha" in row[4] for row in rows)


def test_mcp_queries_report_current_dispatch_state(indexed_project):
    from roam import mcp_server

    _, sidecar = indexed_project
    for tool, command in ((mcp_server.roam_preflight, "preflight"), (mcp_server.affected_tests, "affected-tests")):
        for arguments in ({}, {"symbol": ""}):
            refused = tool(**arguments)
            assert refused["isError"]
            assert refused["error_code"] == "USAGE_ERROR"
            if command == "preflight":
                assert refused["summary"]["target"] == ""
                assert refused["summary"]["risk_level"] == "UNKNOWN"
            assert not sidecar.exists()
        for expected in ("miss", "hit", "unusable", "hit"):
            if expected == "unusable":
                sidecar.write_bytes(b"[" * 10_000)
            payload = tool(symbol="alpha_cmd")
            _assert_reach(command, payload)
            assert payload["dispatch_cache"]["state"] == expected
        sidecar.unlink()


def test_dispatch_cache_rejects_rows_outside_the_selected_roots(indexed_project):
    _, sidecar = indexed_project
    _run("affected-tests")
    key, rows, parents = json.loads(sidecar.read_bytes())
    rows.append(["tests/test_foreign.py", "test_foreign", False, ["alpha"], [], False])
    sidecar.write_text(json.dumps([key, rows, parents]), encoding="utf-8")

    updated = _run("affected-tests")
    _assert_reach("affected-tests", updated)
    assert updated["dispatch_cache"]["read_error"]
    assert all(row["file"] != "tests/test_foreign.py" for row in updated["tests"])


def test_dispatch_cache_discloses_source_change_during_scan(indexed_project, monkeypatch):
    root, sidecar = indexed_project
    dispatch_reach = affected._dispatch_reach

    def edit_after_scan(scope, paths):
        yield from dispatch_reach(scope, paths)
        _write(root, TEST, SOURCE.replace("'alpha'", "'bravo'"))

    with monkeypatch.context() as patch:
        patch.setattr(affected, "_dispatch_reach", edit_after_scan)
        first = _run("affected-tests")
    _assert_reach("affected-tests", first)
    assert first["dispatch_cache"]["state"] == "write_failed"
    assert "source changed" in first["dispatch_cache"]["write_error"]
    assert not sidecar.exists()

    out, rc = index_in_process(root)
    assert rc == 0, out
    fresh = _run("affected-tests")
    assert fresh["summary"]["cli_possible"] == 0
    assert fresh["dispatch_cache"]["state"] == "miss"


def test_registry_indexes_bindings_once_with_module_specific_precedence(dispatch_db, monkeypatch):
    _write(
        dispatch_db.parent, CLI, ("R = {'a': ('a', 'run'), 'b': ('b', 'run'), 'alias': ('a', 'run'), 'other': None}\n")
    )
    with closing(sqlite3.connect(dispatch_db)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("ALTER TABLE symbols ADD COLUMN line_start INTEGER DEFAULT 1")
        conn.execute("ALTER TABLE edges ADD COLUMN kind TEXT DEFAULT 'dispatch'")
        conn.executemany("INSERT INTO files VALUES (?, ?, 'python')", [(3, "a.py"), (4, "b.py"), (5, "c.py")])
        conn.executemany("INSERT INTO symbols (id, name, file_id) VALUES (?, 'run', ?)", [(3, 3), (4, 4), (5, 5)])
        conn.executemany("INSERT INTO edges (source_id, target_id) VALUES (1, ?)", [(3,), (4,), (5,)])

        walks = []

        class Values(list):
            def __iter__(self):
                walks.append(len(self))
                return super().__iter__()

        original = affected._registry_dict

        def observe(tree, line):
            node = original(tree, line)
            node.values = Values(node.values)
            return node

        monkeypatch.setattr(affected, "_registry_dict", observe)
        registries, keys = affected._keyed_registries(conn, dispatch_db.parent)
        assert registries[1][2] == {"a", "alias", "b", "other"}
        assert keys == {3: {"a", "alias"}, 4: {"b"}, 5: {"a", "alias", "b"}}
        assert walks == [4]


def test_dispatch_first_discloses_full_unique_file_basis(indexed_project):
    result = invoke_cli(CliRunner(), ["affected-tests", "alpha_cmd", "--first", "1"], json_mode=True)
    assert result.exit_code == 0
    data = json.loads(result.output)
    summary = data["summary"]
    assert summary["candidate_cli_wildcard_files"] == 0
    assert summary["candidate_files_by_kind"]["cli_possible"] == 1
    assert sum(summary["candidate_files_by_kind"].values()) == summary["candidate_files"] == 1
    assert data["tests"][0]["via"] == "alpha"


def test_lazy_conftest_import_follows_fixture_activation_and_settings(tmp_path, monkeypatch):
    """Importing a launcher in one fixture cannot taint every sibling test."""
    from tests.conftest import git_init

    root = tmp_path / "scope"
    root.mkdir()
    monkeypatch.setenv("ROAM_DB_DIR", str(tmp_path / "db"))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    _write(root, CLI, "R = {'alpha': ('roam.commands.cmd_alpha', 'alpha_cmd')}\n")
    _write(root, "src/roam/commands/cmd_alpha.py", "def alpha_cmd(): return 1\n")
    _write(root, "tests/__init__.py", "")
    _write(root, "tests/lazy.py", "import subprocess\nsubprocess.run(['roam', 'alpha'])\n")
    config = "import pytest\n@pytest.fixture\ndef audit():\n    from tests import lazy\n    return lazy\n"
    _write(root, "tests/conftest.py", config)
    quiet = "tests/test_quiet.py"
    _write(root, quiet, "def test_quiet(): pass\n")
    _write(root, "tests/shared.py", "import pytest\n@pytest.fixture\ndef resource(audit): return audit\n")
    _write(root, "tests/base.py", "class Base:\n    def test_from_base(self, audit): pass\n")
    cases = {
        "from_helper": "from tests.shared import resource\ndef test_case(resource): pass\n",
        "base": "from tests.base import Base\nclass TestFeature(Base): pass\n",
        "unwrapped": "from tests.conftest import audit\ndef test_case(): audit.__wrapped__()\n",
        "requested": "def test_case(audit): pass\n",
        "chained": "@pytest.fixture\ndef via(audit): pass\ndef test_case(via): pass\n",
        "autouse": "@pytest.fixture(autouse=True)\ndef via(audit): pass\ndef test_case(): pass\n",
        "marked": "@pytest.mark.usefixtures('audit')\ndef test_case(): pass\n",
        "indirect": "@pytest.mark.parametrize('audit', [0], indirect=True)\ndef test_case(audit): pass\n",
        "dynamic": "def test_case(request): request.getfixturevalue('au' + 'dit')\n",
        "other_load": "from tests import lazy\ndef test_case(): pass\n",
        "class": "class TestSuite:\n    def test_case(self, audit): pass\n",
        "plugin": "pytest_plugins = ['tests.lazy']\ndef test_case(): pass\n",
    }
    for key, body in cases.items():
        _write(root, f"tests/test_{key}.py", "import pytest\n" + body)
    git_init(root)
    out, rc = index_in_process(root)
    assert rc == 0, out
    monkeypatch.chdir(root)

    def check(includes_quiet, cache):
        d = _run("affected-tests")
        files = {r["file"] for r in d["tests"] if r["kind"] == "CLI_POSSIBLE"}
        assert {f"tests/test_{k}.py" for k in cases} <= files
        assert (quiet in files) is includes_quiet
        assert d["dispatch_cache"]["state"] == cache

    check(False, "miss")
    check(False, "hit")
    _write(root, "pytest.ini", "[pytest]\nusefixtures = audit\n")
    check(True, "miss")
    _write(root, "pytest.ini", "[pytest]\n")
    check(False, "miss")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-o usefixtures=audit")
    check(True, "miss")
    monkeypatch.delenv("PYTEST_ADDOPTS")
    check(False, "miss")
    # The same module also imported at top level must remain reachable.
    _write(root, "tests/conftest.py", config + "\nfrom tests import lazy\n")
    check(True, "miss")
    _write(root, "tests/conftest.py", config.replace("@pytest.fixture", "@pytest.fixture(autouse=True)"))
    check(True, "miss")
    _write(root, "tests/conftest.py", config.replace("@pytest.fixture", "@pytest.fixture(**options)"))
    check(True, "miss")


def test_fixture_metadata_reuses_a_single_walk_and_normalizes_identifiers(tmp_path, monkeypatch):
    _write(tmp_path, TEST, "import pytest\n@pytest.mark.ｕsefixtures('shared')\ndef test_ok(): pass\n")
    scope = affected._DispatchScope(tmp_path, {}, {}, {})
    info = scope.file(TEST)
    original = affected.ast.walk
    calls = []

    def counted(node):
        if node is info["module"] or node is info["tree"]:
            calls.append(node)
        return original(node)

    monkeypatch.setattr(affected.ast, "walk", counted)
    scope.fixture_reach(TEST, ())
    assert scope._module_effects(TEST)["marks"]
    assert len(calls) == 1


@pytest.mark.parametrize("edges", [None, [["alpha"]], [["alpha", [1]]], [[None, ["foo"]], [None, []]]])
def test_bad_nested_edges_rebuild_without_losing_test_evidence(indexed_project, edges):
    _, sidecar = indexed_project
    _run("affected-tests")
    key, rows, _ = json.loads(sidecar.read_bytes())
    sidecar.write_text(json.dumps([key, rows, edges]), encoding="utf-8")
    result = _run("affected-tests")
    _assert_reach("affected-tests", result)
    assert result["dispatch_cache"]["state"] == "unusable"
    assert _run("affected-tests")["dispatch_cache"]["state"] == "hit"


def test_overlapping_large_queries_build_dispatch_once(dispatch_db, monkeypatch):
    # Both processes have already observed a miss before either can start.
    # The small-corpus race above still exercises independent atomic writers.
    with closing(sqlite3.connect(dispatch_db)) as conn, conn:
        for i in range(80):
            path = f"tests/test_sibling_{i}.py"
            _write(dispatch_db.parent, path, "def test_sibling(): pass\\n")
            conn.execute("INSERT INTO files VALUES (?, ?, 'python')", (i + 10, path))
    attempts = local()
    misses = Barrier(2, timeout=15)
    read = affected._read_dispatch_cache
    reach = affected._dispatch_reach
    builds = []

    def synchronize(*args):
        try:
            return read(*args)
        except FileNotFoundError:
            if not getattr(attempts, "started", False) and not builds:
                attempts.started = True
                misses.wait()
            raise

    def counted(*args):
        builds.append(1)
        return reach(*args)

    monkeypatch.setattr(affected, "_read_dispatch_cache", synchronize)
    monkeypatch.setattr(affected, "_dispatch_reach", counted)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(_query, [dispatch_db, dispatch_db])) == [{TEST: "alpha"}] * 2
    assert len(builds) == 1
    assert _query(dispatch_db) == {TEST: "alpha"}
    assert len(builds) == 1
    _write(dispatch_db.parent, TEST, SOURCE.replace("'alpha'", "'bravo'"))
    assert TEST not in _query(dispatch_db)
    assert len(builds) == 2


def test_warm_file_plan_reads_each_python_test_once_and_rechecks_edits(indexed_project, monkeypatch):
    root, _ = indexed_project
    target = "src/roam/commands/cmd_alpha.py"
    source = f"from pathlib import Path\ndef test_read(): assert Path('{target}').read_text()\n"
    _write(root, TEST, source.replace("\n", "\r\n"))
    out, rc = index_in_process(root)
    assert rc == 0, out

    def _run_target():
        result = invoke_cli(CliRunner(), ["affected-tests", target], json_mode=True)
        assert result.exit_code == 0, result.output or repr(result.exception)
        return json.loads(result.output)

    assert _run_target()["dispatch_cache"]["state"] == "miss"
    path_type = type(root)
    original = path_type.open
    reads = []

    def counted(path, *args, **kwargs):
        if path == root / TEST:
            reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(path_type, "open", counted)
    warm = _run_target()
    assert warm["dispatch_cache"] == {"state": "hit"}
    assert [(r["file"], r["kind"]) for r in warm["tests"]] == [(TEST, "FILE_INPUT")]
    assert len(reads) == 1

    # A new command has a fresh view even when path, size and mtime agree.
    state = (root / TEST).stat()
    _write(root, TEST, source.replace("cmd_alpha", "cmd_bravo").replace("\n", "\r\n"))
    os.utime(root / TEST, ns=(state.st_atime_ns, state.st_mtime_ns))
    monkeypatch.setenv("ROAM_NO_AUTO_INDEX", "1")
    changed = _run_target()
    assert changed["dispatch_cache"]["state"] == "miss"
    assert not [r for r in changed["tests"] if r["kind"] == "FILE_INPUT"]


def test_waiter_rechecks_source_before_projecting_input_evidence(indexed_project, monkeypatch):
    from contextlib import contextmanager

    root, sidecar = indexed_project
    target = "src/roam/commands/cmd_alpha.py"

    def run_file():
        result = invoke_cli(CliRunner(), ["affected-tests", target], json_mode=True)
        assert result.exit_code == 0, result.output or repr(result.exception)
        return json.loads(result.output)

    assert run_file()["dispatch_cache"]["state"] == "miss"
    payload = sidecar.read_bytes()
    sidecar.unlink()

    @contextmanager
    def changed_while_waiting(path, count):
        path.write_bytes(payload)
        _write(root, TEST, f"from pathlib import Path\ndef test_read(): assert Path('{target}').read_text()\n")
        yield True

    monkeypatch.setattr(affected, "_dispatch_builder", changed_while_waiting)
    result = run_file()
    assert result["dispatch_cache"]["state"] == "write_failed"
    assert "source changed" in result["dispatch_cache"]["write_error"]
    assert [(r["file"], r["kind"]) for r in result["tests"]] == [(TEST, "FILE_INPUT")]
    assert sidecar.read_bytes() == payload


def test_dispatch_contention_is_bounded_and_abandoned_owner_releases(dispatch_db, monkeypatch):
    sidecar = dispatch_db.with_name("index.db.dispatch.json")
    monkeypatch.setattr(affected, "_DISPATCH_JOIN_MIN_FILES", 0)
    monkeypatch.setattr(affected, "_DISPATCH_JOIN_TIMEOUT", 0.0)

    with pytest.raises(RuntimeError, match="interrupted"):
        with affected._dispatch_builder(sidecar, 100) as owner:
            assert owner
            with affected._dispatch_builder(sidecar, 100) as secondary:
                assert not secondary
            assert _query(dispatch_db) == {TEST: "alpha"}
            raise RuntimeError("interrupted")
    with affected._dispatch_builder(sidecar, 100) as owner:
        assert owner


def test_test_source_buffer_is_bounded_and_keeps_strict_decoding(tmp_path):
    sources = affected._TestSources()
    sources.remaining = 4
    (tmp_path / "small.py").write_bytes(b"\xff\r\n")
    (tmp_path / "large.py").write_bytes(b"longer")
    assert sources.text(tmp_path, "small.py", strict=False) == "\ufffd\n"
    with pytest.raises(UnicodeDecodeError):
        sources.text(tmp_path, "small.py", strict=True)
    assert sources.read(tmp_path, "large.py") == b"longer"
    assert set(sources.data) == {"small.py"}
    with pytest.raises(OSError):
        sources.read(tmp_path, "absent.py")
    assert set(sources.data) == {"small.py"}


def test_dispatch_first_byte_contention_retries_once(tmp_path, monkeypatch):
    from roam import guard_log

    attempt = guard_log._lock_file_nonblocking
    calls = []

    def competing_initialization(handle):
        calls.append(handle)
        if len(calls) == 1:
            raise PermissionError("initial byte locked by a competing process")
        return attempt(handle)

    monkeypatch.setattr(guard_log, "_lock_file_nonblocking", competing_initialization)
    with affected._dispatch_builder(tmp_path / "dispatch.json", 100) as owner:
        assert owner
    assert len(calls) == 2
    assert all(handle.closed for handle in calls)
