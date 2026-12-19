"""Tests for runtime trace ingestion and hotspot analysis."""

from __future__ import annotations

import inspect
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))
from conftest import assert_json_envelope, invoke_cli, parse_json_output

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def runtime_project(project_factory):
    return project_factory(
        {
            "api.py": "from service import process\ndef handle(): return process()\n",
            "service.py": "from utils import helper\ndef process(): return helper()\n",
            "utils.py": "def helper(): return 42\n",
        }
    )


@pytest.fixture
def security_hotspots_project(project_factory):
    return project_factory(
        {
            "app.py": (
                "import os\n"
                "\n"
                "def public_handler(user_input):\n"
                "    return run_eval(user_input)\n"
                "\n"
                "def run_eval(user_input):\n"
                "    return eval(user_input)\n"
                "\n"
                "def _unsafe_shell(cmd):\n"
                "    return os.system(cmd)\n"
            ),
            "ui.js": (
                "export function renderUnsafe(input) {\n"
                "  const out = document.getElementById('out');\n"
                "  out.innerHTML = input;\n"
                "}\n"
            ),
        }
    )


@pytest.fixture
def generic_trace(tmp_path):
    trace = [
        {
            "function": "handle",
            "file": "api.py",
            "call_count": 1000,
            "p50_ms": 10,
            "p99_ms": 100,
            "error_rate": 0.01,
        },
        {
            "function": "process",
            "file": "service.py",
            "call_count": 950,
            "p50_ms": 8,
            "p99_ms": 80,
            "error_rate": 0.0,
        },
        {
            "function": "helper",
            "file": "utils.py",
            "call_count": 900,
            "p50_ms": 2,
            "p99_ms": 5,
            "error_rate": 0.0,
        },
        {
            "function": "unknown_fn",
            "file": "nowhere.py",
            "call_count": 500,
            "p50_ms": 50,
            "p99_ms": 500,
            "error_rate": 0.1,
        },
    ]
    p = tmp_path / "trace.json"
    p.write_text(json.dumps(trace))
    return str(p)


@pytest.fixture
def otel_trace_with_db_attrs(tmp_path):
    trace = {
        "resourceSpans": [
            {
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "name": "process",
                                "startTimeUnixNano": 1_000_000_000,
                                "endTimeUnixNano": 1_150_000_000,
                                "attributes": [
                                    {"key": "db.system", "value": {"stringValue": "postgresql"}},
                                    {"key": "db.operation", "value": {"stringValue": "SELECT"}},
                                    {
                                        "key": "db.statement",
                                        "value": {"stringValue": "SELECT * FROM users"},
                                    },
                                    {
                                        "key": "code.filepath",
                                        "value": {"stringValue": "service.py"},
                                    },
                                ],
                            },
                            {
                                "name": "process",
                                "startTimeUnixNano": 1_200_000_000,
                                "endTimeUnixNano": 1_380_000_000,
                                "attributes": [
                                    {"key": "db.system", "value": {"stringValue": "postgresql"}},
                                    {"key": "db.operation", "value": {"stringValue": "SELECT"}},
                                    {
                                        "key": "db.statement",
                                        "value": {"stringValue": "SELECT id FROM users"},
                                    },
                                    {
                                        "key": "code.filepath",
                                        "value": {"stringValue": "service.py"},
                                    },
                                ],
                            },
                        ]
                    }
                ]
            }
        ]
    }
    p = tmp_path / "otel_trace.json"
    p.write_text(json.dumps(trace))
    return str(p)


@pytest.fixture
def cli_runner():
    return CliRunner()


# ---------------------------------------------------------------------------
# Unit tests: runtime_stats table
# ---------------------------------------------------------------------------


class TestRuntimeStatsTable:
    def test_runtime_stats_table_exists(self, runtime_project):
        """Table created after migration via ensure_schema."""
        from roam.db.connection import open_db

        old_cwd = os.getcwd()
        try:
            os.chdir(str(runtime_project))
            with open_db(readonly=False) as conn:
                # The table should exist after ensure_schema runs
                row = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='runtime_stats'"
                ).fetchone()
                assert row is not None, "runtime_stats table should exist"
        finally:
            os.chdir(old_cwd)


# ---------------------------------------------------------------------------
# Unit tests: trace ingestion
# ---------------------------------------------------------------------------


class TestIngestGenericTrace:
    def test_ingest_generic_trace(self, runtime_project, generic_trace):
        """Stats inserted correctly from generic trace."""
        from roam.db.connection import open_db
        from roam.runtime.trace_ingest import ensure_runtime_table, ingest_generic_trace

        old_cwd = os.getcwd()
        try:
            os.chdir(str(runtime_project))
            with open_db(readonly=False) as conn:
                ensure_runtime_table(conn)
                results = ingest_generic_trace(conn, generic_trace)
                conn.commit()

            assert len(results) == 4
            # Check that call counts are correctly recorded
            names = {r["symbol_name"]: r["call_count"] for r in results}
            assert names["handle"] == 1000
            assert names["process"] == 950
            assert names["helper"] == 900
            assert names["unknown_fn"] == 500
        finally:
            os.chdir(old_cwd)

    def test_ingest_matches_symbols(self, runtime_project, generic_trace):
        """Matched symbol_id populated for known functions."""
        from roam.db.connection import open_db
        from roam.runtime.trace_ingest import ensure_runtime_table, ingest_generic_trace

        old_cwd = os.getcwd()
        try:
            os.chdir(str(runtime_project))
            with open_db(readonly=False) as conn:
                ensure_runtime_table(conn)
                results = ingest_generic_trace(conn, generic_trace)
                conn.commit()

            matched = [r for r in results if r["matched"]]
            # handle, process, helper should be matched
            assert len(matched) >= 3, f"Expected at least 3 matched, got {len(matched)}: {matched}"
        finally:
            os.chdir(old_cwd)

    def test_ingest_unmatched_spans(self, runtime_project, generic_trace):
        """Unmatched spans still recorded."""
        from roam.db.connection import open_db
        from roam.runtime.trace_ingest import ensure_runtime_table, ingest_generic_trace

        old_cwd = os.getcwd()
        try:
            os.chdir(str(runtime_project))
            with open_db(readonly=False) as conn:
                ensure_runtime_table(conn)
                results = ingest_generic_trace(conn, generic_trace)
                conn.commit()

            unmatched = [r for r in results if not r["matched"]]
            assert len(unmatched) >= 1
            assert any(r["symbol_name"] == "unknown_fn" for r in unmatched)
        finally:
            os.chdir(old_cwd)

    def test_ingest_updates_existing(self, runtime_project, generic_trace, tmp_path):
        """Re-ingestion updates stats rather than duplicating."""
        from roam.db.connection import open_db
        from roam.runtime.trace_ingest import ensure_runtime_table, ingest_generic_trace

        old_cwd = os.getcwd()
        try:
            os.chdir(str(runtime_project))
            # First ingest
            with open_db(readonly=False) as conn:
                ensure_runtime_table(conn)
                ingest_generic_trace(conn, generic_trace)
                conn.commit()

            # Second ingest with updated values
            trace2 = [
                {
                    "function": "handle",
                    "file": "api.py",
                    "call_count": 2000,
                    "p50_ms": 15,
                    "p99_ms": 150,
                    "error_rate": 0.05,
                },
            ]
            p2 = tmp_path / "trace2.json"
            p2.write_text(json.dumps(trace2))

            with open_db(readonly=False) as conn:
                ensure_runtime_table(conn)
                ingest_generic_trace(conn, str(p2))
                conn.commit()

            # Should have updated, not duplicated
            with open_db(readonly=True) as conn:
                rows = conn.execute(
                    "SELECT call_count FROM runtime_stats WHERE symbol_name = 'handle' AND trace_source = 'generic'"
                ).fetchall()
                assert len(rows) == 1, f"Expected 1 row for handle, got {len(rows)}"
                assert rows[0][0] == 2000
        finally:
            os.chdir(old_cwd)


class TestIngestOtelTrace:
    def test_ingest_otel_captures_db_semantics(self, runtime_project, otel_trace_with_db_attrs):
        """OTel ingestion should persist DB semantic attributes."""
        from roam.db.connection import open_db
        from roam.runtime.trace_ingest import ensure_runtime_table, ingest_otel_trace

        old_cwd = os.getcwd()
        try:
            os.chdir(str(runtime_project))
            with open_db(readonly=False) as conn:
                ensure_runtime_table(conn)
                results = ingest_otel_trace(conn, otel_trace_with_db_attrs)
                conn.commit()

                assert len(results) >= 1
                row = conn.execute(
                    "SELECT otel_db_system, otel_db_operation, otel_db_statement_type "
                    "FROM runtime_stats "
                    "WHERE symbol_name = 'process' AND trace_source = 'otel' "
                    "LIMIT 1"
                ).fetchone()
                assert row is not None
                assert row["otel_db_system"] == "postgresql"
                assert row["otel_db_operation"] == "SELECT"
                assert row["otel_db_statement_type"] == "SELECT"
        finally:
            os.chdir(old_cwd)


# ---------------------------------------------------------------------------
# Unit tests: symbol matching
# ---------------------------------------------------------------------------


@pytest.fixture
def trace_identities():
    from roam.runtime.trace_ingest import ensure_runtime_table

    conn = sqlite3.connect(":memory:")
    ensure_runtime_table(conn)
    conn.executemany(
        "INSERT INTO files(id, path) VALUES (?, ?)",
        [(1, "a/service.py"), (2, "b/service.py"), (3, "pkg/view.py"), (4, "view.py")],
    )
    conn.executemany(
        "INSERT INTO symbols(id, file_id, name, qualified_name, kind) VALUES (?, ?, ?, ?, 'function')",
        [
            (1, 1, "score", "score"),
            (2, 2, "score", "score"),
            (3, 3, "render", "Card.render"),
            (4, 3, "render", "List.render"),
            (5, 1, "fresh", "fresh"),
            (6, 3, "title", "title"),
            (7, 4, "title", "title"),
        ],
    )
    try:
        yield conn
    finally:
        conn.close()


class TestRuntimeIdentity:
    @pytest.mark.parametrize(
        ("name", "path", "expected"),
        [
            ("score", None, None),
            ("score", "service.py", None),
            ("score", "missing/service.py", None),
            ("score", "a/service.py", 1),
            ("score", r"C:\repo\b\service.py", 2),
            ("score", "/srv/a/service.py", 1),
            ("score", "ba/service.py", None),
            ("score", "%/service.py", None),
            ("score", "_/service.py", None),
            ("fresh", "service.py", 5),
            ("fresh", "b/service.py", None),
            ("fresh", "./a/service.py", 5),
            ("fresh", "/repo/foreign/service.py", None),
            ("render", "pkg/view.py", None),
            ("Card.render", "pkg/view.py", 3),
            ("List.render", None, 4),
            ("rend", None, None),
            ("title", "/srv/pkg/view.py", None),
            ("", None, None),
        ],
    )
    def test_only_unique_literal_bindings(self, trace_identities, name, path, expected):
        from roam.runtime.trace_ingest import match_trace_to_symbol

        assert match_trace_to_symbol(trace_identities, name, path) == expected

    @pytest.mark.parametrize("reverse", [False, True])
    def test_generic_preserves_siblings_and_unassigned_observations(self, trace_identities, tmp_path, reverse):
        from roam.runtime.trace_ingest import ingest_generic_trace

        conn = trace_identities
        path = tmp_path / "trace.json"
        rows = [
            {"function": "score", "file": "a/service.py", "call_count": 8000, "p99_ms": 411},
            {"function": "score", "file": "b/service.py", "call_count": 1, "p99_ms": 1},
            {"function": "score", "call_count": 500},
            {"function": "score", "file": "other/service.py", "call_count": 8},
            {"function": "unseen", "file": "x.py", "call_count": 42},
        ]
        path.write_text(json.dumps(rows[::-1] if reverse else rows), encoding="utf-8")
        results = ingest_generic_trace(conn, str(path))

        def stored():
            return conn.execute(
                "SELECT symbol_id, file_path, call_count FROM runtime_stats ORDER BY call_count DESC"
            ).fetchall()

        expected = [
            (1, "a/service.py", 8000),
            (None, None, 500),
            (None, "x.py", 42),
            (None, "other/service.py", 8),
            (2, "b/service.py", 1),
        ]
        assert stored() == expected
        assert {r["call_count"]: r["resolution"] for r in results} == {
            8000: "file",
            1: "file",
            500: "ambiguous",
            8: "path_mismatch",
            42: "not_found",
        }
        ingest_generic_trace(conn, str(path))
        assert stored() == expected
        # A re-index sets the old symbol FK to NULL. Reuse its exact file slot.
        conn.execute("UPDATE runtime_stats SET symbol_id=NULL WHERE symbol_id=1")
        path.write_text(json.dumps([{**rows[0], "file": r"C:\repo\a\service.py", "call_count": 777}]), encoding="utf-8")
        ingest_generic_trace(conn, str(path))
        assert stored() == [(1, "a/service.py", 777), *expected[1:]]

    @pytest.mark.parametrize("reverse", [False, True])
    def test_otel_resolves_paths_before_aggregating(self, trace_identities, tmp_path, reverse):
        from roam.runtime.trace_ingest import ingest_otel_trace

        def span(file, latency, key="code.filepath"):
            return {
                "name": "score",
                "startTimeUnixNano": 1,
                "endTimeUnixNano": latency * 1_000_000 + 1,
                "attributes": [{"key": key, "value": {"stringValue": file}}] if file else [],
            }

        spans = [
            span("a/service.py", 10),
            span("b/service.py", 200, "code.file.path"),
            span(r"C:\repo\a\service.py", 20, "code.function.file"),
            span(None, 999),
        ]
        path = tmp_path / "otel.json"
        path.write_text(json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": spans[::-1] if reverse else spans}]}]}))
        results = ingest_otel_trace(trace_identities, str(path))
        assert len(results) == 3
        assert {r["symbol_id"]: (r["call_count"], r["p50_latency_ms"], r["resolution"]) for r in results} == {
            1: (2, 15, "file"),
            2: (1, 200, "file"),
            None: (1, 999, "ambiguous"),
        }
        assert trace_identities.execute("SELECT COUNT(*), SUM(call_count) FROM runtime_stats").fetchone() == (3, 4)

    @pytest.mark.parametrize("reverse", [False, True])
    def test_otel_mixed_evidence_cannot_turn_a_conflict_into_a_match(self, trace_identities, tmp_path, reverse):
        from roam.runtime.trace_ingest import ingest_otel_trace

        a = {"key": "code.filepath", "value": {"stringValue": "a/service.py"}}
        b = {"key": "code.file.path", "value": {"stringValue": "b/service.py"}}
        spans = [
            {"name": "fresh", "attributes": [a]},
            {"name": "fresh"},
            {"name": "score", "attributes": [b, a] if reverse else [a, b]},
        ]
        path = tmp_path / "otel.json"
        path.write_text(json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": spans[::-1] if reverse else spans}]}]}))
        results = ingest_otel_trace(trace_identities, str(path))
        assert {r["symbol_name"]: (r["symbol_id"], r["call_count"], r["resolution"]) for r in results} == {
            "fresh": (5, 2, "name"),
            "score": (None, 1, "ambiguous"),
        }


class TestMatchTraceToSymbol:
    def test_match_trace_to_symbol_exact(self, runtime_project):
        """Exact name+file match works."""
        from roam.db.connection import open_db
        from roam.runtime.trace_ingest import match_trace_to_symbol

        old_cwd = os.getcwd()
        try:
            os.chdir(str(runtime_project))
            with open_db(readonly=True) as conn:
                sid = match_trace_to_symbol(conn, "handle", "api.py")
                assert sid is not None
        finally:
            os.chdir(old_cwd)

    def test_match_trace_to_symbol_name_only(self, runtime_project):
        """Name-only match works when unique."""
        from roam.db.connection import open_db
        from roam.runtime.trace_ingest import match_trace_to_symbol

        old_cwd = os.getcwd()
        try:
            os.chdir(str(runtime_project))
            with open_db(readonly=True) as conn:
                sid = match_trace_to_symbol(conn, "helper")
                assert sid is not None
        finally:
            os.chdir(old_cwd)


# ---------------------------------------------------------------------------
# Unit tests: hotspots
# ---------------------------------------------------------------------------


class TestHotspots:
    def test_hotspots_returns_list(self, runtime_project, generic_trace):
        """Hotspots analysis returns results after ingestion."""
        from roam.db.connection import open_db
        from roam.runtime.hotspots import compute_hotspots
        from roam.runtime.trace_ingest import ensure_runtime_table, ingest_generic_trace

        old_cwd = os.getcwd()
        try:
            os.chdir(str(runtime_project))
            with open_db(readonly=False) as conn:
                ensure_runtime_table(conn)
                ingest_generic_trace(conn, generic_trace)
                conn.commit()

            with open_db(readonly=True) as conn:
                hotspots = compute_hotspots(conn)
                assert isinstance(hotspots, list)
                assert len(hotspots) > 0
        finally:
            os.chdir(old_cwd)

    def test_hotspot_classification(self, runtime_project, generic_trace):
        """UPGRADE/CONFIRMED/DOWNGRADE categories are assigned."""
        from roam.db.connection import open_db
        from roam.runtime.hotspots import compute_hotspots
        from roam.runtime.trace_ingest import ensure_runtime_table, ingest_generic_trace

        old_cwd = os.getcwd()
        try:
            os.chdir(str(runtime_project))
            with open_db(readonly=False) as conn:
                ensure_runtime_table(conn)
                ingest_generic_trace(conn, generic_trace)
                conn.commit()

            with open_db(readonly=True) as conn:
                hotspots = compute_hotspots(conn)
                classifications = {h["classification"] for h in hotspots}
                # At least one classification should be assigned
                assert classifications.issubset({"UPGRADE", "CONFIRMED", "DOWNGRADE"})
                assert len(classifications) >= 1
        finally:
            os.chdir(old_cwd)


# ---------------------------------------------------------------------------
# CLI tests: ingest-trace
# ---------------------------------------------------------------------------


class TestCliIngestTrace:
    def test_cli_ingest_trace_callback_name_is_distinct_from_mcp_wrapper(self):
        """CLI bridge name stays distinct from the MCP wrapper function."""
        import roam.mcp_server as mcp_server
        from roam.cli import _COMMANDS
        from roam.commands.cmd_ingest_trace import ingest_trace_cmd

        mcp_function_names = {name for name, obj in inspect.getmembers(mcp_server, inspect.isfunction)}
        assert _COMMANDS["ingest-trace"] == ("roam.commands.cmd_ingest_trace", "ingest_trace_cmd")
        assert ingest_trace_cmd.callback.__name__ == "ingest_trace_cmd"
        assert ingest_trace_cmd.callback.__name__ not in mcp_function_names

    def test_cli_ingest_trace_runs(self, runtime_project, generic_trace, cli_runner):
        """Exit code 0."""
        result = invoke_cli(cli_runner, ["ingest-trace", generic_trace], cwd=runtime_project)
        assert result.exit_code == 0, f"ingest-trace failed:\n{result.output}"
        assert "VERDICT" in result.output

    def test_cli_ingest_trace_json(self, runtime_project, generic_trace, cli_runner):
        """Valid JSON envelope."""
        result = invoke_cli(cli_runner, ["ingest-trace", generic_trace], cwd=runtime_project, json_mode=True)
        data = parse_json_output(result, "ingest-trace")
        assert_json_envelope(data, "ingest-trace")
        assert "total" in data["summary"]
        assert "matched" in data["summary"]
        assert "spans" in data

    def test_cli_ingest_trace_help(self, cli_runner):
        """--help works."""
        from roam.cli import cli

        result = cli_runner.invoke(cli, ["ingest-trace", "--help"])
        assert result.exit_code == 0
        assert "ingest" in result.output.lower() or "trace" in result.output.lower()


# ---------------------------------------------------------------------------
# CLI tests: hotspots
# ---------------------------------------------------------------------------


class TestCliHotspots:
    def test_cli_hotspots_runs(self, runtime_project, generic_trace, cli_runner):
        """Exit code 0 after ingestion."""
        # Ingest first
        invoke_cli(cli_runner, ["ingest-trace", generic_trace], cwd=runtime_project)
        # Then run hotspots
        result = invoke_cli(cli_runner, ["hotspots"], cwd=runtime_project)
        assert result.exit_code == 0, f"hotspots failed:\n{result.output}"

    def test_cli_hotspots_json(self, runtime_project, generic_trace, cli_runner):
        """Valid JSON envelope."""
        invoke_cli(cli_runner, ["ingest-trace", generic_trace], cwd=runtime_project)
        result = invoke_cli(cli_runner, ["--detail", "hotspots"], cwd=runtime_project, json_mode=True)
        data = parse_json_output(result, "hotspots")
        assert_json_envelope(data, "hotspots")
        assert "upgrades" in data["summary"]
        assert "hotspots" in data

    def test_cli_hotspots_verdict(self, runtime_project, generic_trace, cli_runner):
        """Text starts with VERDICT."""
        invoke_cli(cli_runner, ["ingest-trace", generic_trace], cwd=runtime_project)
        result = invoke_cli(cli_runner, ["hotspots"], cwd=runtime_project)
        assert result.exit_code == 0
        assert result.output.strip().startswith("VERDICT:")

    def test_cli_hotspots_help(self, cli_runner):
        """--help works."""
        from roam.cli import cli

        result = cli_runner.invoke(cli, ["hotspots", "--help"])
        assert result.exit_code == 0
        assert "hotspot" in result.output.lower() or "runtime" in result.output.lower()


class TestCliSecurityHotspots:
    def test_cli_hotspots_security_runs(self, security_hotspots_project, cli_runner):
        """Security mode should run without runtime ingestion."""
        result = invoke_cli(
            cli_runner,
            ["hotspots", "--security"],
            cwd=security_hotspots_project,
        )
        assert result.exit_code == 0, f"hotspots --security failed:\n{result.output}"
        assert result.output.strip().startswith("VERDICT:")
        assert "security hotspot" in result.output.lower()

    def test_cli_hotspots_security_json(self, security_hotspots_project, cli_runner):
        """Security mode JSON shape includes reachability metadata."""
        result = invoke_cli(
            cli_runner,
            ["--detail", "hotspots", "--security"],
            cwd=security_hotspots_project,
            json_mode=True,
        )
        data = parse_json_output(result, "hotspots")
        assert_json_envelope(data, "hotspots")
        assert data["mode"] == "security"
        assert data["summary"]["total"] >= 1
        assert "hotspots" in data
        assert isinstance(data["hotspots"], list)
        assert len(data["hotspots"]) >= 1
        required = {
            "file",
            "line",
            "pattern_id",
            "severity",
            "reachable_from_entrypoint",
            "risk_score",
        }
        assert required.issubset(set(data["hotspots"][0].keys()))
        assert any(h.get("reachable_from_entrypoint") for h in data["hotspots"])

    def test_cli_hotspots_security_conflict_flags(self, security_hotspots_project, cli_runner):
        """Runtime-only flags should conflict with security mode."""
        result = invoke_cli(
            cli_runner,
            ["hotspots", "--security", "--runtime"],
            cwd=security_hotspots_project,
        )
        assert result.exit_code != 0
        assert "Cannot combine --security with --runtime or --discrepancy" in result.output


class TestHotspotsEvalExecFalsePositive:
    """py-eval-exec shares the dangerous-eval FP shape — guard mirrors detectors.py."""

    def test_dotted_exec_is_false_positive(self):
        """`<receiver>.exec(` is the safe regex/method API, not a code-exec sink."""
        from roam.commands.cmd_hotspots import _is_eval_exec_false_positive

        assert _is_eval_exec_false_positive("    m = pattern.exec(value)") is True
        assert _is_eval_exec_false_positive("    rx.exec(s)") is True

    def test_def_exec_declaration_is_false_positive(self):
        """`def exec(...)` defines a sink-named wrapper; it is not a call site."""
        from roam.commands.cmd_hotspots import _is_eval_exec_false_positive

        assert _is_eval_exec_false_positive("def exec(self, cmd):") is True
        assert _is_eval_exec_false_positive("    async def eval(self, expr):") is True

    def test_shell_exec_receiver_still_fires(self):
        """`child_process.exec(` / `cp.exec(` is a genuine shell-exec sink — keep firing."""
        from roam.commands.cmd_hotspots import _is_eval_exec_false_positive

        assert _is_eval_exec_false_positive("    child_process.exec(cmd)") is False
        assert _is_eval_exec_false_positive("    cp.exec(userCmd)") is False

    def test_bare_eval_exec_still_fires(self):
        """A bare eval(...) / exec(...) call is NOT suppressed."""
        from roam.commands.cmd_hotspots import _is_eval_exec_false_positive

        assert _is_eval_exec_false_positive("    return eval(expr)") is False
        assert _is_eval_exec_false_positive("    exec(code)") is False

    def test_security_scan_suppresses_regexp_exec(self, project_factory, cli_runner):
        """End-to-end: a Python `obj.exec(x)` regex call must not be a py-eval-exec hit."""
        proj = project_factory(
            {
                "matcher.py": ("import re\nPAT = re.compile(r'^x$')\ndef parse(value):\n    return PAT.exec(value)\n"),
            }
        )
        result = invoke_cli(
            cli_runner,
            ["--detail", "hotspots", "--security"],
            cwd=proj,
            json_mode=True,
        )
        data = parse_json_output(result, "hotspots")
        assert not any(h.get("pattern_id") == "py-eval-exec" for h in data.get("hotspots", [])), (
            "RegExp-style .exec() must not fire py-eval-exec"
        )

    def test_security_scan_still_flags_bare_eval(self, project_factory, cli_runner):
        """End-to-end precision check: a real `eval(user_input)` still fires py-eval-exec."""
        proj = project_factory(
            {
                "danger.py": ("def run(user_input):\n    return eval(user_input)\n"),
            }
        )
        result = invoke_cli(
            cli_runner,
            ["--detail", "hotspots", "--security"],
            cwd=proj,
            json_mode=True,
        )
        data = parse_json_output(result, "hotspots")
        assert any(h.get("pattern_id") == "py-eval-exec" for h in data.get("hotspots", [])), (
            "Bare eval(user_input) must still fire py-eval-exec"
        )


@pytest.mark.parametrize("kind", ["otel", "zipkin", "jaeger"])
def test_duration_ranks_share_one_ordering(monkeypatch, kind):
    from roam.runtime import trace_ingest

    durations = [7, 1, 4, 1, 9, 3]
    if kind == "otel":
        spans = [{"startTimeUnixNano": 1, "endTimeUnixNano": 1 + x * 1_000_000} for x in durations]
        spans.append({})  # no duration, still included in the call count
    else:
        spans = [{"duration": x * 1000} for x in durations]
    orders = []

    def ordered(seq):
        orders.append(tuple(seq))
        return sorted(seq)

    monkeypatch.setattr(trace_ingest, "sorted", ordered, raising=False)
    summarize = getattr(trace_ingest, f"_summarize_{kind}_group_for_stable_upsert")
    result = summarize(spans)
    assert result.call_count == len(spans)
    assert result.p50_latency_ms == 3.5
    assert result.p99_latency_ms == pytest.approx(8.9)
    assert orders == [tuple(durations)]
    assert summarize([]).p50_latency_ms is None
    assert summarize([]).p99_latency_ms is None


def test_otel_preserves_deterministic_metadata_fallbacks():
    from roam.runtime import trace_ingest

    summarize = trace_ingest._summarize_otel_group_for_stable_upsert
    attrs = [
        {"key": k, "value": v}
        for k, v in [
            ("db.system", "postgresql"),
            ("db.system", "mysql"),
            ("db.statement", "select 1"),
            ("db.statement", "delete from events"),
        ]
    ]
    first = summarize([{"attributes": attrs}])
    assert first.db_system == "mysql"
    assert first.db_operation == first.db_statement_type == "DELETE"
    attrs.append({"key": "db.operation", "value": "update"})
    second = summarize([{"attributes": list(reversed(attrs))}])
    assert second.db_operation == "UPDATE"
    assert second.db_statement_type == "DELETE"
    assert summarize([{}]).db_operation is None
    assert summarize([{}]).db_statement_type is None
