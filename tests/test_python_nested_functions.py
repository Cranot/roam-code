from __future__ import annotations

import json
import sqlite3
from textwrap import dedent

import pytest

from roam.db.queries import UNREFERENCED_EXPORTS
from tests.conftest import invoke_cli

SOURCE = dedent("""\
    __all__ = ["outer", "Target", "host", "Worker"]

    def Target(value=0):
        return value

    def host(callback):
        return callback

    def outer(flag):
        alias = lambda: Target()
        values = [Target() for value in ()]
        if flag:
            async def middle():
                def deep(value):
                    if value and flag:
                        for item in (value,):
                            Target(item)
                    return value
                return (deep)
            return middle

    class Worker:
        def method(self):
            @host
            def decorated():
                return Target()
            def callback():
                return Target()
            def registered():
                return Target()
            def unused():
                return Target()
            [unused() for unused in ()]
            unused = None
            host(unused)
            host(callback=callback)
            return {"run": registered}

    def other():
        def callback():
            return Target()
        return callback()

    def foreign():
        return callback()

    def compact():
        adjacent = lambda: 1
        def inner(): return 4
        return inner

    def class_factory():
        class Local:
            def run(self):
                return Target()
        return Local
    """)


@pytest.fixture
def nested_project(project_factory, monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("ROAM_DB_DIR", raising=False)
    return project_factory({"nested.py": SOURCE, "unused.py": "def UnusedExport():\n    return 0\n"})


def _json(cli_runner, project, *args):
    result = invoke_cli(cli_runner, list(args), cwd=project, json_mode=True)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _rows(project, sql):
    with sqlite3.connect(project / ".roam" / "index.db") as conn:
        return conn.execute(sql).fetchall()


def test_callers_use_the_innermost_named_function(cli_runner, nested_project):
    payload = _json(cli_runner, nested_project, "uses", "Target", "--full")
    callers = {entry["name"] for entry in payload["consumers"]["call"]}
    assert callers == {
        "outer",
        "outer.middle.deep",
        "Worker.method.decorated",
        "Worker.method.callback",
        "Worker.method.registered",
        "Worker.method.unused",
        "other.callback",
        "run",
    }
    assert _rows(
        nested_project,
        "SELECT s.qualified_name FROM edges e JOIN symbols s ON s.id=e.source_id "
        "JOIN symbols t ON t.id=e.target_id WHERE t.qualified_name='Target' AND s.name='run' AND e.kind='call'",
    ) == [("class_factory.Local.run",)]


def test_local_consumers_keep_nested_functions_referenced(cli_runner, nested_project):
    edges = _rows(
        nested_project,
        "SELECT a.qualified_name, b.qualified_name, e.kind FROM edges e "
        "JOIN symbols a ON a.id = e.source_id JOIN symbols b ON b.id = e.target_id "
        "WHERE b.qualified_name IN ('outer.middle', 'outer.middle.deep', 'Worker.method.callback', "
        "'Worker.method.registered', 'Worker.method.decorated', 'Worker.method.unused', 'other.callback')",
    )
    assert set(edges) == {
        ("outer", "outer.middle", "reference"),
        ("outer.middle", "outer.middle.deep", "reference"),
        ("Worker.method", "Worker.method.callback", "reference"),
        ("Worker.method", "Worker.method.registered", "reference"),
        ("Worker.method", "Worker.method.decorated", "reference"),
        ("other", "other.callback", "call"),
    }
    names = {row[3] for row in _rows(nested_project, UNREFERENCED_EXPORTS)}
    assert "UnusedExport" in names
    assert not names.intersection({target for _, target, _ in edges})
    dead = _json(cli_runner, nested_project, "--detail", "dead", "--all")
    findings = dead.get("high_confidence", []) + dead.get("low_confidence", [])
    reported = {item["value"]["name"] for item in findings}
    assert "UnusedExport" in reported
    assert reported.isdisjoint({"middle", "deep", "callback", "registered", "decorated"})


def test_nested_functions_have_their_own_complexity(nested_project):
    rows = _rows(
        nested_project,
        "SELECT s.qualified_name, m.cognitive_complexity, m.return_count, m.bool_op_count, a.loop_depth "
        "FROM symbols s JOIN symbol_metrics m ON m.symbol_id = s.id "
        "JOIN math_signals a ON a.symbol_id = s.id "
        "WHERE s.qualified_name LIKE 'outer%' OR s.qualified_name LIKE 'compact%'",
    )
    # Complexity contract: outer used to include every descendant's flow,
    # returns, and loops. A named Python function now owns its own body.
    assert set(rows) == {
        ("outer", 1, 1, 0, 0),
        ("outer.middle", 0, 1, 0, 0),
        ("outer.middle.deep", 4, 1, 1, 1),
        ("compact", 0, 1, 0, 0),
        ("compact.inner", 0, 1, 0, 0),
    }


def test_nested_functions_are_resolvable_and_have_skeleton_depth(cli_runner, nested_project):
    name = "outer.middle.deep"
    context = _json(cli_runner, nested_project, "context", name)
    assert context["symbol"] == name
    assert context["definition"]["start"] == SOURCE.splitlines().index("            def deep(value):") + 1
    assert {item["name"] for item in context["callers"]} == {"outer.middle"}
    impact = _json(cli_runner, nested_project, "impact", name)
    assert impact["symbol"] == name
    assert impact["affected_symbols"] >= 1
    target_impact = _json(cli_runner, nested_project, "impact", "Target")
    assert name in {item["name"] for item in target_impact["direct_dependents"]["call"]}
    uses = _json(cli_runner, nested_project, "uses", name, "--full")
    assert {entry["name"] for entry in uses["consumers"]["reference"]} == {"outer.middle"}
    search = _json(cli_runner, nested_project, "search", name)
    assert any(match["qualified_name"] == name for match in search["results"])
    skeleton = _json(cli_runner, nested_project, "file", "nested.py")
    symbols = {item.get("qualified_name", item["name"]): item for item in skeleton["symbols"]}
    assert symbols[name]["depth"] == 2
    assert symbols["Worker.method.decorated"]["depth"] == 2
    assert symbols["outer"]["line_end"] == SOURCE.splitlines().index("        return middle") + 1
    assert skeleton["line_count"] == len(SOURCE.splitlines())
    assert symbols["Local"]["depth"] == 1
    assert _rows(
        nested_project,
        "SELECT s.qualified_name, p.qualified_name, s.is_exported FROM symbols s "
        "JOIN symbols p ON p.id=s.parent_id WHERE s.name='Local'",
    ) == [("class_factory.Local", "class_factory", 0)]


def test_incremental_index_adds_and_removes_nested_functions(cli_runner, nested_project):
    path = nested_project / "nested.py"
    path.write_text(
        SOURCE.replace("def deep(value):", "def replacement(value):").replace("return (deep)", "return (replacement)"),
        encoding="utf-8",
    )
    _json(cli_runner, nested_project, "index")
    callers = _json(cli_runner, nested_project, "uses", "Target", "--full")["consumers"]["call"]
    assert "outer.middle.replacement" in {entry["name"] for entry in callers}
    symbols = _json(cli_runner, nested_project, "file", "nested.py")["symbols"]
    qualified = {item.get("qualified_name") for item in symbols}
    assert "outer.middle.replacement" in qualified
    assert "outer.middle.deep" not in qualified


def test_existing_top_level_symbols_resolve(cli_runner, nested_project):
    assert _json(cli_runner, nested_project, "context", "Target")["symbol"] == "Target"
    assert _json(cli_runner, nested_project, "context", "Worker.method")["symbol"] == "Worker.method"
