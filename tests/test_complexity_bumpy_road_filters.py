"""Bumpy-road rankings must apply the same role filters as complexity."""

import json
import sqlite3
from contextlib import contextmanager

import pytest
from click.testing import CliRunner

from roam.commands import cmd_complexity


@pytest.fixture
def invoke(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT);
        CREATE TABLE symbols (id INTEGER PRIMARY KEY, file_id INTEGER, name TEXT, kind TEXT,
                              qualified_name TEXT, line_start INTEGER, line_end INTEGER);
        CREATE TABLE symbol_metrics (symbol_id INTEGER, cognitive_complexity REAL, nesting_depth INTEGER,
                                     param_count INTEGER, line_count INTEGER, return_count INTEGER,
                                     bool_op_count INTEGER, callback_depth INTEGER);
    """)

    def add_file(path, specs):
        file_id = conn.execute("INSERT INTO files(path) VALUES (?)", (path,)).lastrowid
        for name, kind, score in specs:
            symbol_id = conn.execute(
                "INSERT INTO symbols(file_id, name, kind) VALUES (?, ?, ?)",
                (file_id, name, kind),
            ).lastrowid
            conn.execute(
                "INSERT INTO symbol_metrics(symbol_id, cognitive_complexity, nesting_depth) VALUES (?, ?, ?)",
                (symbol_id, score, 2),
            )

    regular = [("alpha", "function", 6), ("beta", "function", 7), ("gamma", "function", 8)]
    add_file("src/core.py", regular)
    for path in (".github/ci.py", "examples/demo.py", "vendor/lib.py", "generated/client.py"):
        add_file(path, [(name, kind, score + 40) for name, kind, score in regular])
    add_file("src/lifecycle.py", regular[:2] + [("render", "method", 40)])
    add_file("src/imports.py", regular[:2] + [("bridge", "import", 40)])
    add_file("src/interop.py", regular[:2] + [("importBridge", "function", 40)])
    add_file("src/module_imports.py", regular[:2] + [("bridge", "module_import", 40)])
    # Still qualifies after either symbol filter, but its aggregates must change.
    add_file("src/mixed.py", regular + [("render", "method", 40), ("bridge", "import", 30)])

    add_file("src/zero_case.py", [("tiny", "function", n) for n in (0, 1, 2)])
    add_file("src/zeroXcase.py", [("other", "function", n) for n in (1, 1, 1)])

    @contextmanager
    def open_db(**kwargs):
        yield conn

    monkeypatch.setattr(cmd_complexity, "open_db", open_db)
    monkeypatch.setattr(cmd_complexity, "ensure_index", lambda: None)

    def run(*args, bumpy=True, sarif=False, text=False):
        flags = ["--bumpy-road"] if bumpy else []
        result = CliRunner().invoke(cmd_complexity.complexity, [*flags, *args], obj={"json": not text, "sarif": sarif})
        assert result.exit_code == 0, (result.output, result.exception)
        return result.output if text else json.loads(result.output)

    yield run
    conn.close()


TOOLING = {".github/ci.py", "examples/demo.py", "vendor/lib.py", "generated/client.py"}
SOURCE = {
    "src/core.py",
    "src/lifecycle.py",
    "src/imports.py",
    "src/interop.py",
    "src/module_imports.py",
    "src/mixed.py",
}


def test_bumpy_road_excludes_tooling_before_display_limit(invoke):
    result = invoke("--top", "1")
    assert [row["file"] for row in result["files"]] == ["src/mixed.py"]
    assert {row["file"] for row in invoke()["files"]} == SOURCE


def test_bumpy_road_include_tooling_opt_in(invoke):
    assert {row["file"] for row in invoke("--include-tooling")["files"]} == SOURCE | TOOLING


@pytest.mark.parametrize(
    "flags, removed, count, total",
    [
        (["--no-framework"], {"src/lifecycle.py"}, 4, 51),
        (["--no-imports"], {"src/imports.py", "src/interop.py", "src/module_imports.py"}, 4, 61),
        (["--no-framework", "--no-imports"], SOURCE - {"src/core.py", "src/mixed.py"}, 3, 21),
    ],
)
def test_bumpy_road_filters_symbols_before_qualification_and_aggregation(invoke, flags, removed, count, total):
    # Opt in to tooling to isolate symbol filtering from the default path filter.
    rows = {row["file"]: row for row in invoke("--include-tooling", *flags)["files"]}
    assert set(rows) == (SOURCE - removed) | TOOLING
    assert rows["src/mixed.py"]["complex_functions"] == count
    assert rows["src/mixed.py"]["total_complexity"] == total
    assert rows["src/mixed.py"]["avg_complexity"] == round(total / count, 1)
    assert rows["src/mixed.py"]["bumpy_score"] == total


def test_bumpy_scope_uses_target_and_zero_threshold(invoke):
    assert [r["file"] for r in invoke("src/core.py")["files"]] == ["src/core.py"]
    assert invoke("src/zero_case.py")["bumpy_road"] == []
    data = invoke("src/zero_case.py", "--threshold", "0")
    assert data["summary"]["threshold"] == 0
    assert [(r["file"], r["complex_functions"]) for r in data["files"]] == [("src/zero_case.py", 3)]
    assert invoke("tiny", "-t", "0")["files"] == data["files"]
    assert invoke("src/zero_case.py", bumpy=False)["summary"]["total_analyzed"] == 3
    assert invoke("%", bumpy=False)["summary"]["state"] == "not_found"


def test_bumpy_scope_counts_files_before_top(invoke):
    summary = invoke("--top", "1")["summary"]
    assert summary["files_found"] == len(SOURCE)
    assert summary["showing"] == 1


def test_by_file_ranks_complete_groups_before_display_slice(invoke):
    # mixed.py has five symbols. Three tied functions in other files have
    # identical individual scores, so ranking one function loses the totals.
    data = invoke("--by-file", "-n", "1", bumpy=False)
    assert data["files"] == [
        dict(file="src/mixed.py", symbol_count=5, total_complexity=91, avg_complexity=18.2, max_complexity=40)
    ]
    assert data["summary"]["files"] == len(SOURCE) + 2
    assert data["summary"]["showing"] == 1
    assert invoke("--by-file", "-n", "20", bumpy=False)["files"][0] == data["files"][0]
    scoped = invoke("src/mixed.py", "--by-file", "-n", "1", "-t", "8", "--no-framework", bumpy=False)
    assert scoped["files"] == [
        dict(file="src/mixed.py", symbol_count=2, total_complexity=38, avg_complexity=19, max_complexity=30)
    ]


def test_rank_refills_after_excluded_prefix_and_filters_distribution(invoke):
    # Twelve tooling symbols outrank all source symbols.
    data = invoke("--top", "1", "--no-framework", "--no-imports", bumpy=False)
    assert data["summary"]["total_analyzed"] == 20
    assert data["summary"]["critical_count"] == 0
    assert data["summary"]["high_count"] == 0
    assert data["summary"]["showing"] == 1
    assert data["symbols"][0]["value"]["file"] == "src/core.py"
    assert data["symbols"][0]["value"]["cognitive_complexity"] == 8
    whole = invoke("--top", "80", "--no-framework", "--no-imports", bumpy=False)
    assert len(whole["symbols"]) == data["summary"]["total_analyzed"]
    assert whole["symbols"][0] == data["symbols"][0]
    incl = invoke("--top", "1", "--include-tooling", "--no-framework", "--no-imports", bumpy=False)
    assert incl["summary"]["critical_count"] == 12
    assert incl["summary"]["total_analyzed"] == data["summary"]["total_analyzed"] + 12


def test_sarif_includes_exact_denominator_when_include_tooling_binds(invoke):
    data = invoke("-n", "1", "--include-tooling", "--no-framework", "--no-imports", bumpy=False, sarif=True)
    run = data["runs"][0]
    assert len(run["results"]) == 1
    notices = run["invocations"][0]["toolExecutionNotifications"]
    assert "top 1 of 32 qualifying symbols" in notices[0]["message"]["text"]


def test_no_imports_keeps_domain_logic_and_removes_only_wrappers():
    # Include real names from Roam itself. Do not lose the actual import
    # analyzer or symbols discussing importance to a substring heuristic.
    specs = [
        ("importBridge", "function"),
        ("__importStar", "function"),
        ("_interopRequireDefault", "function"),
        ("bridge", "module_import"),
        ("_scan_file_imports", "function"),
        ("_sort_by_importance", "function"),
        ("_impact_importance_level", "function"),
    ]
    rows = [{"name": name, "kind": kind, "file_path": "src/wrap.py"} for name, kind in specs]
    kept = cmd_complexity._apply_role_filters(rows, include_tooling=True, no_framework=False, no_imports=True)
    assert kept == rows[-3:]
    assert cmd_complexity._apply_role_filters(rows, include_tooling=True, no_framework=False, no_imports=False) == rows


def test_by_file_text_bounds_details_without_truncating_the_totals(invoke):
    text = invoke("src/mixed.py", "--by-file", "-n", "1", bumpy=False, text=True)
    assert "5 functions" in text and "total=91" in text
    assert "showing 1 of 5" in text
    assert "render" in text and "bridge" not in text


@pytest.mark.parametrize("value", ["0", "-1"])
def test_top_rejects_empty_or_negative_slices(invoke, value):
    result = CliRunner().invoke(cmd_complexity.complexity, ["--top", value], obj={"json": True})
    assert result.exit_code == 2
    assert "--top" in result.output
