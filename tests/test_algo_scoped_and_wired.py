"""`roam algo --path` scoping + its two default consumers.

The algorithm catalog was a rich island: 30 impact-ranked findings with
Current/Better/Tip/Fix on this repo, consumed by NOTHING by default (verify
only behind opt-in --deep, compiler never). Three seams wire it in:

1. ``roam algo --path <p>`` — scoped runs (~1.8s vs 18s whole-project),
   summary disclosure (`scoped_paths` / `scope_file_count`), misses warned.
2. Compiler: perf-shaped freeform tasks ("optimize X", "fix the n+1 in Y")
   embed the scoped findings via ``_probe_algo_findings``.
3. Verify: ``--auto`` implies the advisory ``--deep`` patterns sweep
   (ROAM_VERIFY_NO_DEEP=1 opts out).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))
from conftest import git_init, index_in_process, invoke_cli  # noqa: E402

NPLUS1 = """\
import sqlite3


def load_items(conn, items):
    out = []
    for item in items:
        row = conn.execute("SELECT * FROM t WHERE id=?", (item,)).fetchone()
        out.append(row)
    return out


def join_names(names):
    s = ""
    for n in names:
        s += n + ","
    return s
"""

CLEAN = "def add(a, b):\n    return a + b\n"


def _repo(tmp_path: Path) -> Path:
    proj = tmp_path / "algo_repo"
    (proj / "src").mkdir(parents=True)
    (proj / ".gitignore").write_text(".roam/\n")
    (proj / "src" / "loader.py").write_text(NPLUS1)
    (proj / "src" / "calc.py").write_text(CLEAN)
    git_init(proj)
    index_in_process(proj)
    return proj


def test_path_scopes_findings_to_named_file(tmp_path, monkeypatch):
    proj = _repo(tmp_path)
    monkeypatch.chdir(proj)
    runner = CliRunner()
    res = invoke_cli(runner, ["--json", "algo", "--path", "src/loader.py"], cwd=proj)
    assert res.exit_code == 0, res.output
    d = json.loads(res.output)
    locs = [f.get("location") or "" for f in d.get("findings") or []]
    assert locs, "scoped run on an anti-pattern file must find something"
    assert all("loader.py" in loc for loc in locs), locs
    assert d["summary"]["scoped_paths"] == ["src/loader.py"]
    assert d["summary"]["scope_file_count"] == 1


def test_path_directory_prefix_matches(tmp_path, monkeypatch):
    proj = _repo(tmp_path)
    monkeypatch.chdir(proj)
    runner = CliRunner()
    res = invoke_cli(runner, ["--json", "algo", "--path", "src"], cwd=proj)
    assert res.exit_code == 0, res.output
    d = json.loads(res.output)
    assert d["summary"]["scope_file_count"] == 2


def test_path_miss_is_disclosed_not_silent(tmp_path, monkeypatch):
    proj = _repo(tmp_path)
    monkeypatch.chdir(proj)
    runner = CliRunner()
    res = invoke_cli(runner, ["--json", "algo", "--path", "no/such/file.py"], cwd=proj)
    assert res.exit_code == 0, res.output
    assert "matched no indexed files" in res.output


def test_unscoped_summary_has_null_scope_fields(tmp_path, monkeypatch):
    proj = _repo(tmp_path)
    monkeypatch.chdir(proj)
    runner = CliRunner()
    res = invoke_cli(runner, ["--json", "algo"], cwd=proj)
    d = json.loads(res.output)
    assert d["summary"]["scoped_paths"] is None
    assert d["summary"]["scope_file_count"] is None


class TestCompilerAlgoProbe:
    def test_perf_shape_triggers(self):
        from roam.plan.compiler import _compile_algo_perf_re

        pat = _compile_algo_perf_re()
        for t in (
            "optimize the loop in cmd_fan.py",
            "fix the n+1 query in loader.py",
            "make load_items faster",
            "find algorithmic improvements in src/",
        ):
            assert pat.search(t), t

    def test_non_perf_shape_does_not_trigger(self):
        from roam.plan.compiler import _compile_algo_perf_re

        pat = _compile_algo_perf_re()
        for t in ("who calls load_items", "explain src/loader.py", "what changed recently"):
            assert not pat.search(t), t

    def test_probe_embeds_scoped_findings(self, tmp_path, monkeypatch):
        proj = _repo(tmp_path)
        monkeypatch.chdir(proj)
        from roam.plan.compiler import _probe_algo_findings

        facts = _probe_algo_findings("fix the n+1 query in src/loader.py", ["src/loader.py"], str(proj))
        assert facts.get("algo_findings"), facts
        assert all("loader.py" in (f.get("location") or "") for f in facts["algo_findings"])
        assert "do not re-derive" in facts["algo_findings_definition"]

    def test_probe_silent_on_non_perf_task(self, tmp_path, monkeypatch):
        proj = _repo(tmp_path)
        monkeypatch.chdir(proj)
        from roam.plan.compiler import _probe_algo_findings

        assert _probe_algo_findings("who calls load_items", ["src/loader.py"], str(proj)) == {}


class TestAutoImpliesDeep:
    def test_auto_runs_patterns_sweep(self, tmp_path, monkeypatch):
        proj = _repo(tmp_path)
        monkeypatch.chdir(proj)
        monkeypatch.delenv("ROAM_VERIFY_NO_DEEP", raising=False)
        runner = CliRunner()
        res = invoke_cli(runner, ["--json", "verify", "src/loader.py", "--auto"], cwd=proj)
        assert res.exit_code == 0, res.output
        d = json.loads(res.output)
        assert "patterns" in (d.get("categories") or {}), list((d.get("categories") or {}).keys())

    def test_env_opt_out(self, tmp_path, monkeypatch):
        proj = _repo(tmp_path)
        monkeypatch.chdir(proj)
        monkeypatch.setenv("ROAM_VERIFY_NO_DEEP", "1")
        runner = CliRunner()
        res = invoke_cli(runner, ["--json", "verify", "src/loader.py", "--auto"], cwd=proj)
        assert res.exit_code == 0, res.output
        d = json.loads(res.output)
        assert "patterns" not in (d.get("categories") or {})


def test_path_root_and_non_aliases(tmp_path, monkeypatch):
    proj = _repo(tmp_path)
    monkeypatch.chdir(proj)
    runner = CliRunner()

    def scan(*names):
        args = ["--json", "algo"]
        for name in names:
            args.extend(["--path", name])
        res = invoke_cli(runner, args, cwd=proj)
        assert res.exit_code == 0, res.output
        return json.loads(res.output)

    for name in ("", ".src", "../src", "/src", "src_fake", "src/../src"):
        result = scan(name)
        summary = result["summary"]
        assert summary["scope_file_count"] == 0 and not result["findings"], name
        assert summary["partial_success"] and "no indexed files" in summary["verdict"], name
        assert summary["unmatched_paths"] == [name] and "ran cleanly" not in summary["verdict"]
    mixed = scan(r".\src\loader.py", "src/loader.py", "absent")
    assert mixed["findings"] and mixed["summary"]["scope_file_count"] == 1
    assert "Incomplete" in mixed["summary"]["verdict"] and mixed["summary"]["unmatched_paths"] == ["absent"]
    root = scan(".")
    assert root["findings"] and root["summary"]["scope_file_count"] >= 2
    assert not root["summary"]["partial_success"]
    assert {f["location"] for f in root["findings"]} == {f["location"] for f in scan()["findings"]}
    text = invoke_cli(runner, ["algo", "--path", "absent"], cwd=proj)
    assert "VERDICT: " in text.output and "no indexed files" in text.output and "ran cleanly" not in text.output
    sarif = invoke_cli(runner, ["--sarif", "algo", "--path", "absent"], cwd=proj)
    assert sarif.exit_code == 0
    invocation = json.loads(sarif.stdout)["runs"][0]["invocations"][0]
    assert "no indexed files" in invocation["toolExecutionNotifications"][0]["message"]["text"]


def test_scope_preserves_literal_path_components():
    import sqlite3

    from roam.commands.cmd_math import _resolve_scope_file_ids

    paths = [".src/data.py", "src/data.py", "src_/a.py", "src%/a.py", "src0/a.py", "src2/q.py", "src/δ/a.py"]
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT UNIQUE)")
        conn.executemany("INSERT INTO files VALUES (?,?)", enumerate(paths))
        assert _resolve_scope_file_ids(conn, [".src"]) == ({0}, [])
        assert _resolve_scope_file_ids(conn, ["./src/", "src/data.py"]) == ({1, 6}, [])
        assert _resolve_scope_file_ids(conn, ["src_", "src%"]) == ({2, 3}, [])
    finally:
        conn.close()


def test_catalog_prunes_work_before_source_reads(monkeypatch):
    import sqlite3

    from roam.catalog import detectors

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE files(id, path, language);
        INSERT INTO files VALUES (1, 'kept.py', 'python'), (2, 'other.py', 'python');
        CREATE TABLE symbols(id, file_id, name, qualified_name, kind, line_start, line_end);
        INSERT INTO symbols VALUES (1, 1, 'skip', 'skip', 'function', 1, 4),
            (2, 1, 'keep', 'keep', 'function', 5, 8), (3, 2, 'other', 'other', 'function', 9, 12);
        CREATE TABLE math_signals(symbol_id, loop_depth, loop_invariant_calls, calls_in_loops, calls_in_loops_qualified);
        INSERT INTO math_signals VALUES (1, 1, '["log","xs.append"]', '[]', '[]'),
            (2, 1, '["xs.append","load_config"]', '[]', '[]'),
            (3, 1, '["load_config"]', '["query"]', '["db.query"]');
    """)
    reads = []

    def source(path, start, end):
        reads.append((path, start))
        return "def keep():\n    for x in xs:\n        xs.append(x)\n        y = load_config()"

    monkeypatch.setattr(detectors, "_DETECTOR_SCOPE_PATHS", {"kept.py"})
    monkeypatch.setattr(detectors, "_read_symbol_source", source)
    try:
        hits = detectors.detect_loop_invariant_call(conn)
        assert [hit["symbol_id"] for hit in hits] == [2]
        assert reads == [("kept.py", 5)]
        reads.clear()
        assert detectors.detect_io_in_loop(conn) == []
        assert reads == []
        detectors.detect_broad_except_swallow(conn)
        detectors.detect_sort_to_select(conn)
        assert reads == [("kept.py", 1), ("kept.py", 5)] * 2
    finally:
        conn.close()


def test_catalog_cache_lifetime_on_success_and_interruption(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    import pytest

    from roam.catalog import detectors
    from roam.catalog import python_idioms as idioms

    path = tmp_path / "source.py"
    path.write_text("value = 1", encoding="utf-8")

    def read_once(*args):
        assert detectors._read_symbol_source(str(path), 1, 1) == "value = 1"
        assert detectors._FILE_LINES_CACHE
        idioms._strip_strings_and_comments("value = 1")
        if interrupt:
            raise RuntimeError("interrupted scan")
        return [], [], [], []

    monkeypatch.setattr(detectors, "_execute_detectors", read_once)
    with closing(sqlite3.connect(":memory:")) as conn:
        for interrupt in (True, False):
            if interrupt:
                with pytest.raises(RuntimeError, match="interrupted scan"):
                    detectors.run_detectors(conn)
            else:
                assert detectors.run_detectors(conn) == []
            assert not detectors._FILE_LINES_CACHE
            assert idioms._STRIP_CACHE.get() is None
