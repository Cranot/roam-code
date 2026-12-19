"""W1242 — Pattern-2 variant-D: ``roam impact`` resolution-state disclosure.

W1233 audit flagged ``impact`` as the flagship for the silent-success-on-
degraded-resolution anti-pattern: a fuzzy-LIKE-match success was
indistinguishable from an exact-symbol-match success even though the
blast-radius numbers reported are for the fuzzy target, not the symbol the
agent meant.

This file locks in the three tier outcomes:

* exact symbol match  -> ``resolution: "symbol"``,    partial_success: False
* fuzzy LIKE match    -> ``resolution: "fuzzy"``,     partial_success: True,
                         verdict carries the ``[fuzzy resolution ...]`` suffix
* unresolved (missing)-> ``resolution: "unresolved"``, partial_success: True

The W1241 substrate (``roam.output.formatter.resolution_disclosure``) drives
the shape; this test pins the cmd_impact wiring.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


sys.path.insert(0, str(Path(__file__).parent))
from conftest import (  # noqa: E402 — relative-to-tests-dir import after sys.path mutation
    git_init,
    index_in_process,
    invoke_cli,
    parse_json_output,
)

# ---------------------------------------------------------------------------
# Fixture — tiny project with one distinctive symbol to exercise all 3 tiers.
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_runner():
    return CliRunner()


@pytest.fixture
def resolution_project(tmp_path):
    """Project with a single distinctively-named symbol + one caller.

    The exact symbol name (``handle_payment_event``) supports the exact-match
    tier; a substring (``payment_event``) drives the fuzzy LIKE fallback;
    a name that doesn't appear anywhere drives the unresolved branch.
    """
    proj = tmp_path / "resolution"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")
    src = proj / "src"
    src.mkdir()

    (src / "core.py").write_text(
        "def handle_payment_event(event):\n"
        "    return event.id\n"
        "\n"
        "def caller():\n"
        "    return handle_payment_event(None)\n"
    )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"index failed:\n{out}"
    return proj


# ---------------------------------------------------------------------------
# Tier 1 — exact symbol match.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("catalog", "partial"),
    [(b"\xde\x12\x04\x95" + bytes(24), False), (b"\x95\x04\x12\xde" + bytes(24), False), (b"\xff", True)],
)
def test_impact_keeps_indirect_refs_around_unreadable_files(cli_runner, tmp_path, catalog, partial):
    (tmp_path / ".gitignore").write_text(".roam/\n")
    (tmp_path / "core.py").write_text("def payment_event(): pass\ndef run(): payment_event()\n")
    (tmp_path / "registry.py").write_text("EVENT = 'payment_event'\n")
    (tmp_path / "django.mo").write_bytes(catalog)
    git_init(tmp_path)
    output, status = index_in_process(tmp_path)
    assert status == 0, output
    result = invoke_cli(cli_runner, ["--json", "impact", "payment_event"], cwd=tmp_path)
    assert result.exit_code == 0, result.output
    data = parse_json_output(result)
    assert data["direct_dependents"]["call"][0]["name"] == "run"
    assert [(row["file"], row["line"]) for row in data["indirect_refs"]] == [("registry.py", 1)]
    assert data["summary"]["partial_success"] is data["partial_success"] is partial
    if partial:
        assert any("django.mo" in message for message in data["warnings_out"])


def test_impact_uses_read_only_reverse_view_with_same_capped_order(cli_runner, project_factory, monkeypatch):
    """The first caller and full total must survive skipping the graph copy."""
    from copy import deepcopy

    import networkx as nx

    from roam.commands import cmd_impact

    project = project_factory(
        {"api.py": "def pay(): pass\ndef zebra(): pay()\ndef alpha(): pay()\ndef outer(): alpha()\n"}
    )
    observed = []
    collect = cmd_impact._collect_dependents

    def observe(graph, reverse, target, *args, **kwargs):
        observed.append((graph, reverse, target, deepcopy(graph)))
        return collect(graph, reverse, target, *args, **kwargs)

    monkeypatch.setattr(cmd_impact, "_collect_dependents", observe)
    result = invoke_cli(cli_runner, ["impact", "pay", "--max-callers", "1"], cwd=project, json_mode=True)
    data = parse_json_output(result, "impact")
    ((graph, reverse, target, before),) = observed
    copied = before.reverse()
    first = next(copied.successors(target))
    assert data["direct_dependents"]["call"][0]["name"] == before.nodes[first]["name"]
    assert data["displayed"] == 1 and data["total"] == 3 and data["cap_applied"]
    assert data["summary"]["state"] == "caller_cap"
    assert list(reverse.edges) == list(copied.edges)
    assert nx.utils.graphs_equal(graph, before)
    assert nx.is_frozen(reverse)


def test_impact_partial_flags_agree_without_a_git_commit(cli_runner, tmp_path):
    """A usable direct edge can coexist with unknown index freshness."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "lib.py").write_text("def actual(): pass\ndef use(): actual()\n", encoding="utf-8")
    subprocess.run(["git", "add", "lib.py"], cwd=tmp_path, check=True)
    output, status = index_in_process(tmp_path)
    assert status == 0, output
    result = invoke_cli(cli_runner, ["--json", "impact", "actual"], cwd=tmp_path)
    assert result.exit_code == 0, result.output
    data = parse_json_output(result)
    assert data["direct_dependents"]["call"][0]["name"] == "use"
    assert data["_meta"]["index_state"] == "unknown"
    assert data["summary"]["partial_success"] is True
    assert data["partial_success"] is True


@pytest.fixture(scope="module")
def typed_callers(tmp_path_factory):
    root = tmp_path_factory.mktemp("impact_typed_callers")
    (root / ".gitignore").write_text(".roam/\n")
    (root / "Worker.php").write_text(r"<?php namespace Lib; class Worker { function process() {} }")
    (root / "Clients.php").write_text(
        r"""<?php namespace App;
use Lib\Worker;
class First {
    private Worker $worker;
    function run() { $this->worker->process(); }
}
class Second {
    function __construct(private Worker $worker) {}
    function run() { $this->worker->process(); }
}
class processTest {}
"""
    )
    (root / "runTest.cls").write_text("public class runTest {}")
    git_init(root)
    output, status = index_in_process(root)
    assert status == 0, output
    return root


def test_impact_php_method_callers_retain_exact_followup_targets(cli_runner, typed_callers):
    def impact(target):
        result = invoke_cli(cli_runner, ["impact", target], cwd=typed_callers, json_mode=True)
        assert result.exit_code == 0, result.output
        return parse_json_output(result, "impact")

    data = impact(r"Worker.php:Lib\Worker\process")
    rows = data["direct_dependents"]["call"]
    assert sorted(row["name"] for row in rows) == [r"App\First\run", r"App\Second\run"]
    for row in rows:
        followup = impact(f"{row['file']}:{row['name']}")
        assert followup["resolution"] == "symbol"
        assert followup["symbol"] == row["name"]
    assert impact("Clients.php:run")["summary"]["state"] == "ambiguous"


def test_impact_php_methods_do_not_suggest_salesforce_tests(cli_runner, typed_callers):
    result = invoke_cli(cli_runner, ["impact", r"Worker.php:Lib\Worker\process"], cwd=typed_callers, json_mode=True)
    data = parse_json_output(result, "impact")
    assert data["sf_convention_tests"] == []
    assert data["summary"]["sf_convention_tests"] == 0


def test_impact_salesforce_test_lookup_uses_owners_and_batches_queries():
    import sqlite3
    from contextlib import closing

    import networkx as nx

    from roam.commands.cmd_impact import _collect_dependents

    graph = nx.DiGraph()
    graph.add_node(0, kind="class", name="Job", file_path="Job.cls")
    for i in range(1, 21):
        graph.add_node(i, kind="method", name="run", qualified_name=f"Runner{i}.run", file_path=f"Runner{i}.cls")
        graph.add_edge(i, 0, kind="call")

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE files (id INTEGER, path TEXT, language TEXT);
            CREATE TABLE symbols (file_id INTEGER, name TEXT, kind TEXT);
            INSERT INTO files VALUES (1, 'JobTest.cls', 'apex'), (2, 'Runner1_Test.cls', 'apex'),
                                     (3, 'runTest.cls', 'apex'), (4, 'Runner2Test.php', 'php');
            INSERT INTO symbols VALUES (1, 'JobTest', 'class'), (2, 'Runner1_Test', 'class'),
                                       (3, 'runTest', 'class'), (4, 'Runner2Test', 'class');
            """
        )
        statements = []
        conn.set_trace_callback(statements.append)
        _, _, _, _, tests, _ = _collect_dependents(graph, graph.reverse(), 0, conn)
    assert tests == {"JobTest.cls", "Runner1_Test.cls"}
    assert len(statements) == 1


@pytest.fixture(scope="module")
def duplicate_types(tmp_path_factory):
    root = tmp_path_factory.mktemp("impact_duplicates")
    (root / ".gitignore").write_text(".roam/\n")
    for path, code in {
        "src/models.ts": "export interface Row { code: string }\nexport function render(row: Row) {}\n",
        "other/src/models.ts": (
            "export interface Row { active: boolean }\n"
            "export function archive(row: Row) {}\n"
            "export function suspend(row: Row) {}\n"
        ),
        "src/overloads.py": "class Left:\n    def run(self): pass\nclass Right:\n    def run(self): pass\n",
    }.items():
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(code, encoding="utf-8")
    git_init(root)
    output, status = index_in_process(root)
    assert status == 0, output
    return root


@pytest.mark.parametrize("target", ["src/missing.ts:Row", "src/models.ts:Ro", "src/overloads.py:Row"])
def test_impact_never_widens_file_or_symbol(cli_runner, duplicate_types, target):
    result = invoke_cli(cli_runner, ["impact", target], cwd=duplicate_types, json_mode=True)
    assert result.exit_code == 0, result.output
    data = parse_json_output(result, "impact")
    assert data["resolution"] == "unresolved"
    assert data["summary"]["partial_success"] is data["partial_success"] is True
    assert "risk_level low" not in data["summary"]["verdict"]
    assert data["summary"]["risk_classification"] == "unknown"
    assert "affected_symbols" not in data


def test_impact_exact_definition_ignores_more_popular_suffix(cli_runner, duplicate_types):
    for query in ("src/models.ts:Row", r"src\models.ts:Row"):
        result = invoke_cli(cli_runner, ["impact", query], cwd=duplicate_types, json_mode=True)
        assert result.exit_code == 0, result.output
        data = parse_json_output(result, "impact")
        assert [x["name"] for x in data["direct_dependents"]["type_ref"]] == ["render"]
        assert data["summary"]["target_location"] == "src/models.ts:1"
        assert data["partial_success"] is False


@pytest.mark.parametrize(
    ("target", "candidates"),
    [
        ("Row", {"src/models.ts:Row", "other/src/models.ts:Row"}),
        ("src/overloads.py:run", {"src/overloads.py:Left.run", "src/overloads.py:Right.run"}),
    ],
)
def test_impact_asks_for_one_definition_before_computing_risk(cli_runner, duplicate_types, target, candidates):
    result = invoke_cli(cli_runner, ["impact", target], cwd=duplicate_types, json_mode=True)
    assert result.exit_code == 0, result.output
    data = parse_json_output(result, "impact")
    assert data["resolution"] == "unresolved"
    assert data["summary"]["state"] == "ambiguous"
    assert data["summary"]["risk_classification"] == data["risk_classification"] == "unknown"
    assert data["summary"]["partial_success"] is data["partial_success"] is True
    assert data["summary"]["candidate_count"] == 2
    assert {row["symbol"] for row in data["candidates"]} == candidates
    assert "affected_symbols" not in data
    assert "risk_level" not in data["summary"]["verdict"]
    text = invoke_cli(cli_runner, ["impact", target], cwd=duplicate_types)
    assert all(candidate in text.output for candidate in candidates)


def test_impact_leaf_text_keeps_resolution_and_limits(cli_runner, duplicate_types):
    result = invoke_cli(cli_runner, ["impact", "rende"], cwd=duplicate_types)
    assert result.exit_code == 0, result.output
    assert "safe to change" not in result.output
    assert "fuzzy resolution" in result.output and "render" in result.output


def test_impact_ambiguity_survives_sarif(cli_runner, duplicate_types):
    import json

    result = invoke_cli(cli_runner, ["--sarif", "impact", "Row"], cwd=duplicate_types)
    assert result.exit_code == 0, result.output
    run = json.loads(result.stdout)["runs"][0]
    assert not run["results"]
    notes = run["invocations"][0]["toolExecutionNotifications"]
    assert any("ambiguous" in note["message"]["text"].lower() for note in notes)


def test_impact_timeout_before_first_row_keeps_uncapped_total(cli_runner, resolution_project):
    cmd = ["impact", "handle_payment_event", "--timeout", "0.000000001"]
    result = invoke_cli(cli_runner, cmd, cwd=resolution_project, json_mode=True)
    assert result.exit_code == 0, result.output
    data = parse_json_output(result, "impact")
    assert data["summary"]["state"] == "timeout"
    assert data["partial_success"] is data["summary"]["partial_success"] is True
    assert data["affected_symbols"] == 1
    assert data["direct_dependents"] == {}
    assert "timeout" in data["summary"]["verdict"].lower()


def test_exact_match_sets_resolution_symbol(cli_runner, resolution_project, monkeypatch):
    """An exact name match must yield ``resolution=symbol`` + ``partial_success=False``.

    Crucially the partial_success flag must remain False even though there is
    only one dependent: degradation comes from the resolver tier, NOT from
    blast-radius truncation.
    """
    monkeypatch.chdir(resolution_project)
    result = invoke_cli(
        cli_runner,
        ["impact", "handle_payment_event"],
        cwd=resolution_project,
        json_mode=True,
    )
    data = parse_json_output(result, "impact")
    summary = data["summary"]

    assert summary["resolution"] == "symbol"
    assert summary["partial_success"] is False
    # Top-level mirror also disclosed.
    assert data.get("resolution") == "symbol"
    assert data.get("partial_success") is False
    # Exact match -> verdict carries NO fuzzy suffix.
    assert "fuzzy resolution" not in summary["verdict"]
    # Sanity: the fixture really did find a dependent (the caller).
    assert summary["affected_symbols"] >= 1


# ---------------------------------------------------------------------------
# Tier 3 — fuzzy LIKE fallback.
# ---------------------------------------------------------------------------


def test_fuzzy_match_sets_resolution_fuzzy_and_partial(cli_runner, resolution_project, monkeypatch):
    """A bare substring must trigger the LIKE-tier fallback.

    The fixture has no symbol literally named ``payment_event``; ``find_symbol``
    only lands on ``handle_payment_event`` via the LIKE ``%payment_event%``
    branch. The envelope must reflect that degradation: ``resolution=fuzzy``,
    ``partial_success=True``, and the verdict must carry the disambiguating
    suffix so text-only consumers see it.
    """
    monkeypatch.chdir(resolution_project)
    result = invoke_cli(
        cli_runner,
        ["impact", "payment_event"],
        cwd=resolution_project,
        json_mode=True,
    )
    data = parse_json_output(result, "impact")
    summary = data["summary"]

    assert summary["resolution"] == "fuzzy"
    assert summary["partial_success"] is True
    assert data.get("resolution") == "fuzzy"
    assert data.get("partial_success") is True
    # Verdict must name the degradation + the actual target found.
    assert "fuzzy resolution" in summary["verdict"]
    assert "handle_payment_event" in summary["verdict"]
    # Resolver landed on a real symbol -> target reflects the resolved name.
    assert summary.get("target") in (
        "handle_payment_event",
        "core.handle_payment_event",
    ) or summary.get("target", "").endswith("handle_payment_event")


# ---------------------------------------------------------------------------
# Tier 4 — unresolved.
# ---------------------------------------------------------------------------


def test_unresolved_sets_resolution_unresolved(cli_runner, resolution_project, monkeypatch):
    """A truly missing name exits 0 (Pattern-2c Convention (c), W1272)
    AND the envelope surfaces ``resolution=unresolved`` +
    ``partial_success=True``.

    Pre-W1272 the not-found branch echoed ``symbol_not_found(...)`` to
    stdout AND raised ``SystemExit(1)``. The W1268 audit collapsed the
    5-way exit-convention divergence onto Convention (c): structured
    envelope + exit 0 so CI gating can distinguish a name-typo
    (recoverable, agent retries with a hint) from a tool/IO failure
    (non-recoverable). The envelope MUST still mark the outcome as
    partial_success so downstream consumers don't conflate it with a
    fully-resolved success.
    """
    import json as _json

    monkeypatch.chdir(resolution_project)
    result = invoke_cli(
        cli_runner,
        ["impact", "definitely_not_a_real_symbol_xyz"],
        cwd=resolution_project,
        json_mode=True,
    )
    # W1272 — Convention (c): unresolved is a successful "nothing-to-
    # analyze" envelope, not a tool failure.
    assert result.exit_code == 0, result.output
    data = _json.loads(result.output)
    # The envelope discloses the degraded resolution state explicitly.
    assert data["resolution"] == "unresolved"
    assert data["partial_success"] is True
    assert data["summary"]["resolution"] == "unresolved"
    assert "not found" in data["summary"]["verdict"].lower()


def test_indirect_refs_filter_literals_and_count_each_prefix_once(tmp_path, monkeypatch):
    from sqlite3 import Row, connect

    from roam.commands.cmd_impact import _find_indirect_refs

    monkeypatch.chdir(tmp_path)
    checked = []
    counted = []

    class Source(str):
        def __contains__(self, value):
            checked.append(value)
            return super().__contains__(value)

        def count(self, sub, start, end):
            counted.append((start, end))
            return super().count(sub, start, end)

    text = {
        "miss.py": "'unrelated'\n",
        "bare.py": "unquoted\n'foo+bar'\n'foobar'\n\"foo+bar\" 'foo+bar'\n",
        "qualified.py": "\n'pkg.other'\n",
    }
    for path in text:
        Path(path).touch()
    monkeypatch.setattr(Path, "read_text", lambda self, **kwargs: Source(text[self.name]))
    conn = connect(":memory:")
    try:
        conn.row_factory = Row
        conn.execute("CREATE TABLE files (path TEXT, file_role TEXT)")
        conn.executemany("INSERT INTO files VALUES (?, 'source')", [(p,) for p in text])
        sym = {"name": "foo+bar", "qualified_name": "pkg.other", "file_path": "own.py"}
        refs = _find_indirect_refs(conn, sym, set())
        assert [(r["file"], r["line"]) for r in refs] == [
            ("bare.py", 2),
            ("bare.py", 4),
            ("bare.py", 4),
            ("qualified.py", 2),
        ]
        assert set(checked) == {"foo+bar", "pkg.other"}
        assert counted[1][0] == counted[0][1] > 0
        assert counted[2][0] == counted[1][1]
        assert counted[3][0] == 0
        assert _find_indirect_refs(conn, sym, set(), limit=2) == refs[:2]
        assert _find_indirect_refs(conn, sym, {"bare.py"}) == refs[3:]
        sym["name"] = "id"
        assert _find_indirect_refs(conn, sym, set()) == refs[3:]
        sym["qualified_name"] = ""
        assert _find_indirect_refs(conn, sym, set()) == []
    finally:
        conn.close()


@pytest.mark.parametrize("size", [50, 51])
def test_impact_indirect_scan_uses_repo_root_and_reports_omitted_matches(cli_runner, project_factory, size):
    project = project_factory(
        {
            "src/core.py": "def payment_event(): pass\ndef run(): payment_event()\n",
            "registry.py": "EVENTS = [\n" + "    'payment_event',\n" * size + "]\n",
        }
    )
    for cwd in (project / "src", project):
        data = parse_json_output(invoke_cli(cli_runner, ["impact", "payment_event"], cwd=cwd, json_mode=True))
        assert [(r["file"], r["line"]) for r in data["indirect_refs"]] == [("registry.py", i) for i in range(2, 52)]
        assert "warnings_out" not in data
        for result in (data, data["summary"]):
            assert result["total"] == result["displayed"] == 1
            assert result["cap_applied"] is False
            assert result["partial_success"] is result["truncated"] is (size > 50)
            assert result["indirect_refs_truncated"] is (size > 50)
        if size > 50:
            assert "50" in data["summary"]["verdict"]
            assert data["summary"]["state"] == "indirect_ref_cap"


def test_impact_indirect_scan_ignores_short_unqualified_and_mismatched_quotes(tmp_path, monkeypatch):
    from sqlite3 import Row, connect

    from roam.commands.cmd_impact import _find_indirect_refs

    monkeypatch.chdir(tmp_path)
    (tmp_path / "registry.py").write_text("""'id' 'event_name" "event_name' "event_name" 'Pkg.id'""")
    conn = connect(":memory:")
    try:
        conn.row_factory = Row
        conn.executescript(
            "CREATE TABLE files (path TEXT, file_role TEXT); INSERT INTO files VALUES ('registry.py','source');"
        )
        sym = {"name": "id", "qualified_name": "id", "file_path": "own.py"}
        assert not _find_indirect_refs(conn, sym, set())
        sym["qualified_name"] = "Pkg.id"
        assert [r["match"] for r in _find_indirect_refs(conn, sym, set())] == ["'Pkg.id'"]
        sym.update(name="event_name", qualified_name="event_name")
        assert [r["match"] for r in _find_indirect_refs(conn, sym, set())] == ['"event_name"']
    finally:
        conn.close()


def test_impact_leaf_keeps_string_dispatch_candidates_without_graph_edges(cli_runner, project_factory):
    import json

    project = project_factory(
        {
            "handler.py": "def dispatch_invoice(): pass\n",
            "registry.py": "COMMANDS = {\n    'invoice': ('handler', 'dispatch_invoice'),\n}\n",
        }
    )
    cmd = ["impact", "handler.py:dispatch_invoice"]
    data = parse_json_output(invoke_cli(cli_runner, cmd, cwd=project, json_mode=True))
    assert data["affected_symbols"] == data["affected_files"] == 0
    assert data["direct_dependents"] == {}
    assert data["indirect_refs"] == [{"file": "registry.py", "line": 2, "match": "'dispatch_invoice'"}]
    assert data["summary"]["state"] == "indirect_only"
    assert "1 indirect" in data["summary"]["verdict"]
    assert not data["partial_success"]
    text = invoke_cli(cli_runner, cmd, cwd=project).output
    assert "1 indirect" in text
    sarif = invoke_cli(cli_runner, ["--sarif", *cmd], cwd=project)
    findings = json.loads(sarif.stdout)["runs"][0]["results"]
    assert [row["ruleId"] for row in findings] == ["impact/indirect-ref"]
    assert findings[0]["locations"][0]["physicalLocation"]["region"]["startLine"] == 2


def test_impact_leaf_keeps_its_salesforce_convention_tests(cli_runner, project_factory):
    project = project_factory(
        {
            "BatchJob.cls": "public class BatchJob {}",
            "BatchJobTest.cls": "@isTest private class BatchJobTest {}",
        }
    )
    data = parse_json_output(invoke_cli(cli_runner, ["impact", "BatchJob"], cwd=project, json_mode=True))
    assert data["affected_symbols"] == data["affected_files"] == 0
    assert data["sf_convention_tests"] == ["BatchJobTest.cls"]
    assert data["summary"]["sf_convention_tests"] == 1


@pytest.mark.parametrize("failure", ["unreadable", "failed", "none"])
def test_leaf_impact_discloses_incomplete_registry_scan(cli_runner, project_factory, monkeypatch, failure):
    from roam.commands import cmd_impact

    project = project_factory(
        {
            "core.py": "def dispatch_invoice(): pass\n",
            "unrelated.py": "def helper(): pass\n",
        }
    )
    if failure == "unreadable":
        read = Path.read_text

        def guarded(self, *args, **kwargs):
            if self.name == "unrelated.py":
                raise OSError("fixture unreadable")
            return read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", guarded)
    elif failure == "failed":

        def unavailable(*args, **kwargs):
            raise RuntimeError("fixture scan failed")

        monkeypatch.setattr(cmd_impact, "_find_indirect_refs", unavailable)

    cmd = ["impact", "dispatch_invoice"]
    data = parse_json_output(invoke_cli(cli_runner, cmd, cwd=project, json_mode=True))
    text = invoke_cli(cli_runner, cmd, cwd=project)
    summary = data["summary"]
    assert summary["affected_symbols"] == 0
    assert summary["partial_success"] is data["partial_success"] is (failure != "none")
    if failure != "none":
        import json

        report = invoke_cli(cli_runner, ["--sarif", *cmd], cwd=project)
        notes = json.loads(report.stdout)["runs"][0]["invocations"][0]["toolExecutionNotifications"]
        assert any("indirect reference scan incomplete" in note["message"]["text"].lower() for note in notes)
    if failure == "none":
        assert "no dependents" in summary["verdict"]
        assert "incomplete" not in text.stdout.lower()
        assert "impact_indirect_refs_failed" not in text.stderr
    else:
        assert "indirect reference scan incomplete" in summary["verdict"].lower()
        assert "risk_level low" not in summary["verdict"]
        assert "indirect reference scan incomplete" in text.stdout.lower()
        assert "impact_indirect_refs_failed" in text.stderr
        assert data["warnings_out"] == summary["warnings_out"]
