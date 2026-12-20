"""Tests for the MCP server module.

Tests cover:
- _classify_error() error pattern matching
- _ensure_fresh_index() with mocked subprocess
- _run_roam() structured error responses
- _tool() decorator lite-mode filtering
- mcp_cmd CLI command
- Tool wrapper argument construction
"""

from __future__ import annotations

import asyncio
import inspect
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

_MCP_WRAPPER_TRUTH_RULES = {
    "roam_api_drift": {
        "required_terms": ("laravel", "php", "typescript"),
        "forbidden_terms": (
            "django",
            "serializer",
            "type mismatch",
            "type mismatches",
            "backend/frontend types",
        ),
        "default_params": {"confidence": "all"},
    }
}

# ---------------------------------------------------------------------------
# _classify_error tests
# ---------------------------------------------------------------------------


class TestClassifyError:
    """Test error classification returns correct codes, hints, and retryable flag."""

    def _classify(self, stderr, exit_code=1):
        from roam.mcp_server import _classify_error

        return _classify_error(stderr, exit_code)

    def test_index_not_found_no_roam(self):
        code, hint, retryable = self._classify("Error: No .roam directory found")
        assert code == "INDEX_NOT_FOUND"
        assert "roam init" in hint
        assert retryable is False

    def test_index_not_found_in_index(self):
        code, hint, retryable = self._classify("symbol 'foo' not found in index")
        assert code == "INDEX_NOT_FOUND"
        assert retryable is False

    def test_index_not_found_db(self):
        code, hint, retryable = self._classify("cannot open index.db")
        assert code == "INDEX_NOT_FOUND"
        assert retryable is False

    def test_index_stale(self):
        code, hint, retryable = self._classify("warning: index is stale, run roam index")
        assert code == "INDEX_STALE"
        assert "roam index" in hint
        assert retryable is True

    def test_not_git_repo(self):
        code, hint, retryable = self._classify("fatal: not a git repository")
        assert code == "NOT_GIT_REPO"
        assert "git init" in hint
        assert retryable is False

    def test_db_locked(self):
        code, hint, retryable = self._classify("sqlite3.OperationalError: database is locked")
        assert code == "DB_LOCKED"
        assert retryable is True

    def test_permission_denied(self):
        code, hint, retryable = self._classify("OSError: Permission denied: '/foo/bar'")
        assert code == "PERMISSION_DENIED"
        assert retryable is False

    def test_no_results_symbol(self):
        code, hint, retryable = self._classify("symbol not found: 'bazqux'")
        assert code == "NO_RESULTS"
        assert "search term" in hint
        assert retryable is False

    def test_no_matches(self):
        code, hint, retryable = self._classify("no matches for pattern 'xyz'")
        assert code == "NO_RESULTS"
        assert retryable is False

    def test_generic_failure(self):
        code, hint, retryable = self._classify("something went wrong", exit_code=1)
        assert code == "COMMAND_FAILED"
        assert retryable is False

    def test_unknown_success(self):
        code, hint, retryable = self._classify("", exit_code=0)
        assert code == "UNKNOWN"
        assert retryable is False

    def test_patterns_ordered_specific_first(self):
        # "not found in index" should match INDEX_NOT_FOUND, not a more generic pattern
        code, _, _r = self._classify("Error: symbol 'x' not found in index database")
        assert code == "INDEX_NOT_FOUND"

    def test_permission_on_index_gets_permission_denied(self):
        # "permission denied" is more specific than generic index errors
        code, _, _r = self._classify("index.db: Permission denied")
        assert code == "PERMISSION_DENIED"

    def test_case_insensitive(self):
        code, _, _r = self._classify("PERMISSION DENIED for path /etc/shadow")
        assert code == "PERMISSION_DENIED"


# ---------------------------------------------------------------------------
# _ensure_fresh_index tests
# ---------------------------------------------------------------------------


class TestEnsureFreshIndex:
    """Test index freshness checking."""

    def test_success(self):
        from roam.mcp_server import _ensure_fresh_index

        with patch("roam.mcp_server._run_roam") as mock:
            mock.return_value = {"summary": {"files": 10}}
            result = _ensure_fresh_index(".")
            assert result is None
            mock.assert_called_once_with(["index"], ".")

    def test_failure(self):
        from roam.mcp_server import _ensure_fresh_index

        with patch("roam.mcp_server._run_roam") as mock:
            mock.return_value = {"error": "permission denied"}
            result = _ensure_fresh_index(".")
            assert result is not None
            assert "error" in result
            assert "permission denied" in result["error"]


# ---------------------------------------------------------------------------
# _run_roam tests
# ---------------------------------------------------------------------------


class TestRunRoam:
    """Test the roam CLI runner wrapper."""

    @pytest.fixture(autouse=True)
    def _clear_result_cache(self):
        """Pass 21 introduced a process-wide MCP result cache; Pass 87
        added a process-wide storm-rate-limit counter. Reset both so
        tests don't poison each other."""
        from roam.mcp_server import _ROAM_RESULT_CACHE, _reset_error_storm

        _ROAM_RESULT_CACHE.clear()
        _reset_error_storm()
        yield
        _ROAM_RESULT_CACHE.clear()
        _reset_error_storm()

    def test_inprocess_success(self):
        """In-process path (root='.') parses CliRunner JSON output."""
        from roam.mcp_server import _run_roam

        payload = {"summary": {"health_score": 85}}
        mock_result = MagicMock()
        mock_result.exit_code = 0
        mock_result.output = json.dumps(payload)
        mock_result.exception = None
        with patch("click.testing.CliRunner.invoke", return_value=mock_result):
            result = _run_roam(["health"], ".")
            assert result == payload

    def test_inprocess_failure(self):
        """In-process path classifies errors from CliRunner output."""
        from roam.mcp_server import _run_roam

        mock_result = MagicMock()
        mock_result.exit_code = 1
        mock_result.output = "Error: No .roam directory found"
        mock_result.exception = None
        with patch("click.testing.CliRunner.invoke", return_value=mock_result):
            result = _run_roam(["health"], ".")
            assert "error" in result
            assert result["error_code"] == "INDEX_NOT_FOUND"
            assert "hint" in result
            assert result["exit_code"] == 1

    def test_inprocess_json_decode_error(self):
        """In-process path handles non-JSON output gracefully."""
        from roam.mcp_server import _run_roam

        mock_result = MagicMock()
        mock_result.exit_code = 0
        mock_result.output = "not json {{{"
        mock_result.exception = None
        with patch("click.testing.CliRunner.invoke", return_value=mock_result):
            result = _run_roam(["health"], ".")
            assert "error" in result
            assert "JSON" in result["error"]

    def test_subprocess_fallback_for_remote_root(self):
        """Non-'.' root falls back to subprocess."""
        from roam.mcp_server import _run_roam

        payload = {"summary": {"health_score": 85}}
        with patch("subprocess.run") as mock:
            mock.return_value = MagicMock(
                returncode=0,
                stdout=json.dumps(payload),
                stderr="",
            )
            result = _run_roam(["health"], "/other/project")
            assert result == payload
            mock.assert_called_once()

    def test_subprocess_timeout(self):
        """Subprocess path handles timeout."""
        import subprocess

        from roam.mcp_server import _run_roam

        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="roam", timeout=60)):
            result = _run_roam(["health"], "/other/project")
            assert "error" in result
            assert "timed out" in result["error"]

    def test_inprocess_exception(self):
        """In-process path handles unexpected exceptions."""
        from roam.mcp_server import _run_roam

        mock_result = MagicMock()
        mock_result.exit_code = 1
        mock_result.output = ""
        mock_result.exception = RuntimeError("something broke")
        with patch("click.testing.CliRunner.invoke", return_value=mock_result):
            result = _run_roam(["health"], ".")
            assert "error" in result


# ---------------------------------------------------------------------------
# _tool decorator tests
# ---------------------------------------------------------------------------


class TestToolDecorator:
    """Test the MCP tool registration decorator."""

    def test_default_preset_filters_non_core(self):
        """Non-core tools should be plain functions in core preset (default)."""
        import roam.mcp_server as mod

        # In core preset (default), non-core tool functions are not registered
        # They should still be callable as regular functions
        assert callable(mod.visualize)

    def test_core_tools_set_has_expected_members(self):
        """Core tools set should contain the documented 15 dogfood-firing tools.

        Shrunk from 57 to 15 in the dogfood wave per
        the dogfood-next-interventions design Intervention A. The 42
        tools that left core remain accessible via ``_WORKFLOW_TOOLS``
        (covered by the specialised presets and via
        ``roam_expand_toolset``).
        """
        from roam.mcp_server import _CORE_TOOLS

        expected = {
            # Flagship offensive tools (7) — targeted for selection lift
            "roam_ask",
            "roam_understand",
            "roam_search_symbol",
            "roam_uses",
            "roam_prepare_change",
            "roam_diagnose_issue",
            "roam_batch_search",
            "roam_coupling",
            "roam_deps",
            "roam_grep",
            "roam_fetch_handle",
            "roam_alerts",
            "roam_dead_code",
            "roam_taint",
            "roam_file_info",
            "roam_metrics",
        }
        assert _CORE_TOOLS == expected

    def test_core_tools_count(self):
        from roam.mcp_server import _CORE_TOOLS

        # dogfood wave: 57 -> 16. The empirical-winners 7 +
        # verified-firing tools = 16 (the dogfood-firing surface).
        # Dropped roam_critique + roam_complexity_report after 3/3
        # variance losses; added roam_batch_search, roam_coupling,
        # roam_deps (biggest token wins). The specialised presets
        # (review/refactor/debug/architecture) keep their full surface
        # via the _WORKFLOW_TOOLS union.
        assert len(_CORE_TOOLS) == 16

    def test_understand_tool_uses_boundary_specific_binding(self):
        """The MCP wrapper keeps the public tool name without a generic binding."""
        import roam.mcp_server as mod

        assert callable(mod.roam_understand)
        assert "roam_understand" in mod._TOOL_METADATA
        assert not hasattr(mod, "understand")

    def test_workflow_tools_disjoint_from_core(self):
        """_WORKFLOW_TOOLS holds the tools that left core in the 2026-05-24
        shrink. Must be set-disjoint from _CORE_TOOLS so the union
        semantics in _PRESETS don't double-count."""
        from roam.mcp_server import _CORE_TOOLS, _WORKFLOW_TOOLS

        assert len(_WORKFLOW_TOOLS) == 43
        assert _CORE_TOOLS & _WORKFLOW_TOOLS == set()

    def test_required_task_tools_declared(self):
        from roam.mcp_server import _TASK_REQUIRED_TOOLS

        assert {"roam_init", "roam_reindex"}.issubset(_TASK_REQUIRED_TOOLS)

    def test_init_and_reindex_are_non_read_only(self):
        from roam.mcp_server import _NON_READ_ONLY_TOOLS

        assert "roam_init" in _NON_READ_ONLY_TOOLS
        assert "roam_reindex" in _NON_READ_ONLY_TOOLS

    def test_presets_all_defined(self):
        """All 8 presets should be defined (v12.2 added 'compliance';
        the wiring pass added 'compile-curated')."""
        from roam.mcp_server import _PRESETS

        assert set(_PRESETS.keys()) == {
            "core",
            "review",
            "refactor",
            "debug",
            "architecture",
            "compliance",  # v12.2 — EU AI Act / NIS2 audit subset
            "compile-curated",  # compile-code wire --mcp pre-approved surface
            "full",
        }

    def test_presets_are_supersets_of_core(self):
        """Named presets should include all core tools.

        Exception 1: ``full`` is the empty set sentinel (no filtering).
        Exception 2 (v12.2): ``compliance`` is a focused, narrow subset
        for regulated buyers — not a core++ shape — by design.
        """
        from roam.mcp_server import _CORE_TOOLS, _PRESETS

        for name, tools in _PRESETS.items():
            if name == "full":
                assert tools == set(), "full preset should be empty set (no filtering)"
            elif name == "compliance":
                # Must be NON-empty and stay tight (≤ 20 tools) to match the
                # narrow "audit-only" framing.
                assert len(tools) > 0
                assert len(tools) <= 20, f"compliance preset too wide: {len(tools)} tools"
            elif name == "compile-curated":
                # compile-code's pre-approved graph surface — a focused
                # subset (like compliance), not a core++ superset. Stays tight.
                assert len(tools) > 0
                assert len(tools) <= 12, f"compile-curated preset too wide: {len(tools)} tools"
            else:
                assert _CORE_TOOLS.issubset(tools), f"{name} preset missing core tools"

    def test_meta_tool_is_callable(self):
        """expand_toolset should be a callable function regardless of FastMCP."""
        from roam.mcp_server import expand_toolset

        assert callable(expand_toolset)

    def test_resolve_preset_default(self, monkeypatch):
        """Default preset should be 'core'."""
        from roam.mcp_server import _resolve_preset

        # On Windows, restoring all of os.environ can drop empty Git
        # configuration values from later subprocesses.
        monkeypatch.delenv("ROAM_MCP_PRESET", raising=False)
        monkeypatch.delenv("ROAM_MCP_LITE", raising=False)
        assert _resolve_preset() == "core"

    def test_resolve_preset_explicit(self, monkeypatch):
        """Explicit ROAM_MCP_PRESET should override default."""
        from roam.mcp_server import _resolve_preset

        monkeypatch.setenv("ROAM_MCP_PRESET", "review")
        assert _resolve_preset() == "review"

    def test_resolve_preset_legacy_lite_off(self, monkeypatch):
        """ROAM_MCP_LITE=0 should map to 'full' preset."""
        from roam.mcp_server import _resolve_preset

        monkeypatch.delenv("ROAM_MCP_PRESET", raising=False)
        monkeypatch.setenv("ROAM_MCP_LITE", "0")
        assert _resolve_preset() == "full"


# ---------------------------------------------------------------------------
# expand_toolset meta-tool tests
# ---------------------------------------------------------------------------


class TestExpandToolset:
    """Test the expand_toolset meta-tool."""

    def test_list_all_presets(self):
        from roam.mcp_server import expand_toolset

        result = expand_toolset()
        assert "active_preset" in result
        assert "presets" in result
        assert set(result["presets"].keys()) == {
            "core",
            "review",
            "refactor",
            "debug",
            "architecture",
            "compliance",  # v12.2 — EU AI Act / NIS2 audit subset
            "compile-curated",  # compile-code wire --mcp pre-approved surface
            "full",
        }

    def test_inspect_specific_preset(self):
        from roam.mcp_server import expand_toolset

        result = expand_toolset(preset="review")
        assert result["requested_preset"] == "review"
        assert "tools" in result
        assert isinstance(result["tools"], list)
        assert len(result["tools"]) > 20  # review has more than core
        assert "switch_instructions" in result

    def test_inspect_core_preset(self):
        from roam.mcp_server import expand_toolset

        result = expand_toolset(preset="core")
        # v12.0=27, v12.1=33 (+5 oracles +taint_classify), v12.6=35
        # (+py-pivot 2), v12.16=36 (+roam_catalog), v12.19=41
        # (+5 agent wrappers), v12.28=49 (+8 Agent Review v2 tools),
        # v12.51=51 (+roam_ask, +roam_session_metrics),
        # R8=57 (+roam_validate_plan, +4 roam_for_*, +roam_fetch_handle).
        # dogfood wave: 57 -> 16 (Intervention A of the
        # dogfood-next-interventions design memo; empirical-winners
        # 7 flagships + 9 verified-firing tools, after adding
        # roam_batch_search, roam_coupling, roam_deps in 2026-05-26).
        assert result["tool_count"] == 17
        assert "roam_expand_toolset" in result["tools"]

    def test_every_reported_preset_matches_authoritative_surface_counts(self):
        from roam.mcp_server import expand_toolset
        from roam.surface_counts import mcp_preset_counts

        expected = mcp_preset_counts()
        listed = expand_toolset()["presets"]
        assert {name: row["tool_count"] for name, row in listed.items()} == expected
        for name, count in expected.items():
            detail = expand_toolset(preset=name)
            assert detail["tool_count"] == count
            assert len(detail["tools"]) == count
            assert "roam_expand_toolset" in detail["tools"]

    def test_invalid_preset(self):
        from roam.mcp_server import expand_toolset

        result = expand_toolset(preset="nonexistent")
        # Falls through to list-all-presets path
        assert "presets" in result


# ---------------------------------------------------------------------------
# mcp_cmd CLI tests
# ---------------------------------------------------------------------------


class TestMcpCmd:
    """Test the roam mcp CLI command."""

    def test_help(self):
        from roam.mcp_server import mcp_cmd

        runner = CliRunner()
        result = runner.invoke(mcp_cmd, ["--help"])
        assert result.exit_code == 0
        assert "roam mcp" in result.output
        assert "--transport" in result.output
        assert "streamable-http" in result.output
        assert "--no-auto-index" in result.output
        assert "--list-tools-json" in result.output
        assert "--compat-profile" in result.output

    def test_compat_profile_all_without_fastmcp(self):
        """--compat-profile should work even when fastmcp is unavailable."""
        from roam.mcp_server import mcp_cmd

        runner = CliRunner()
        with patch("roam.mcp_server.mcp", None):
            result = runner.invoke(mcp_cmd, ["--compat-profile", "all"])
            assert result.exit_code == 0, result.output
            data = json.loads(result.output)
            assert data["server"] == "roam-code"
            assert "profiles" in data
            assert "copilot" in data["profiles"]
            assert data["profiles"]["copilot"]["mcp_capabilities"]["prompts"] == "unsupported"
            assert "tools-only" in data["profiles"]["copilot"]["constraints"]

    def test_compat_profile_precedence_selection(self):
        """Selected instruction file should follow profile precedence and existing files."""
        from roam.mcp_server import mcp_cmd

        runner = CliRunner()

        with runner.isolated_filesystem():
            with open("AGENTS.md", "w", encoding="utf-8") as f:
                f.write("# Agent Guide\n")
            with open("CLAUDE.md", "w", encoding="utf-8") as f:
                f.write("# Claude\n")

            result = runner.invoke(mcp_cmd, ["--compat-profile", "codex"])
            assert result.exit_code == 0, result.output
            data = json.loads(result.output)
            assert data["profile"] == "codex"
            assert data["selected_instruction_file"] == "AGENTS.md"
            assert data["preferred_instruction_missing"] is False

    def test_compat_profile_reports_missing_preferred_file(self):
        """When no preferred file exists, payload should flag fallback as missing."""
        from roam.mcp_server import mcp_cmd

        runner = CliRunner()

        with runner.isolated_filesystem():
            result = runner.invoke(mcp_cmd, ["--compat-profile", "claude"])
            assert result.exit_code == 0, result.output
            data = json.loads(result.output)
            assert data["selected_instruction_file"] == "AGENTS.md"
            assert data["preferred_instruction_missing"] is True

    def test_missing_fastmcp(self):
        """When fastmcp isn't installed, should fail with clear message."""
        from roam.mcp_server import mcp_cmd

        runner = CliRunner()
        with patch("roam.mcp_server.mcp", None):
            result = runner.invoke(mcp_cmd, ["--no-auto-index"])
            assert result.exit_code == 1
            assert "roam-code[mcp]" in result.output

    @pytest.mark.parametrize("error", ["No module named 'fastmcp'", "ImportError: incompatible transport"])
    def test_transport_recovery_for_pip_and_uvx(self, monkeypatch, error):
        import roam
        from roam.mcp_server import mcp_cmd

        version = "1.2.3"
        # Preserve the absence of the lazy version attribute on teardown.
        monkeypatch.setitem(vars(roam), "__version__", version)
        monkeypatch.setattr("roam.mcp_server.mcp", None)
        monkeypatch.setattr("roam.mcp_server._FASTMCP_IMPORT_ERROR", error)
        result = CliRunner().invoke(mcp_cmd, ["--no-auto-index"])
        assert result.exit_code == 1
        assert 'python -m pip install "roam-code[mcp]"' in result.output
        assert f'uvx --from "roam-code[mcp]=={version}" roam mcp' in result.output

    def test_broken_fastmcp_reports_import_error(self):
        """Installed-but-broken FastMCP should surface the import failure."""
        from roam.mcp_server import mcp_cmd

        runner = CliRunner()
        with (
            patch("roam.mcp_server.mcp", None),
            patch(
                "roam.mcp_server._FASTMCP_IMPORT_ERROR",
                "ImportError: cannot import name '_coerce_tool_transform_configs' from 'fastmcp.mcp_config'",
            ),
        ):
            result = runner.invoke(mcp_cmd, ["--no-auto-index"])
            assert result.exit_code == 1
            assert "fastmcp transport unavailable" in result.output.lower()
            assert "_coerce_tool_transform_configs" in result.output
            assert "roam-code[mcp]" in result.output

    def test_list_tools_flag(self):
        """--list-tools should print registered tools without starting server."""
        from roam.mcp_server import mcp_cmd

        runner = CliRunner()
        # Even without fastmcp, --list-tools should fail gracefully
        # (it checks mcp is None first)
        with patch("roam.mcp_server.mcp", None):
            result = runner.invoke(mcp_cmd, ["--list-tools"])
            assert result.exit_code == 1  # mcp is None check fires first

    def test_list_tools_json_flag_missing_fastmcp(self):
        """--list-tools-json should fail gracefully without fastmcp."""
        from roam.mcp_server import mcp_cmd

        runner = CliRunner()
        with patch("roam.mcp_server.mcp", None):
            result = runner.invoke(mcp_cmd, ["--list-tools-json"])
            assert result.exit_code == 1

    def test_streamable_http_transport(self):
        """--transport streamable-http should call mcp.run with streamable-http."""
        from roam.mcp_server import mcp_cmd

        runner = CliRunner()
        with (
            patch("roam.mcp_server._ensure_fresh_index") as mock_idx,
            patch("roam.mcp_server.mcp") as mock_mcp,
        ):
            mock_idx.return_value = None
            result = runner.invoke(
                mcp_cmd,
                ["--transport", "streamable-http", "--host", "127.0.0.1", "--port", "8001"],
            )
            assert result.exit_code == 0, result.output
            mock_mcp.run.assert_called_once_with(transport="streamable-http", host="127.0.0.1", port=8001)

    def test_list_tools_json_outputs_json(self):
        """--list-tools-json should emit parseable JSON metadata."""
        from roam.mcp_server import mcp_cmd

        runner = CliRunner()

        class _Ann:
            def model_dump(self, exclude_none=True):
                return {"readOnlyHint": True}

        class _Exec:
            def model_dump(self, exclude_none=True):
                return {"taskSupport": "optional"}

        class _Tool:
            def __init__(self):
                self.name = "roam_demo"
                self.title = "Demo"
                self.description = "demo tool"
                self.annotations = _Ann()
                self.execution = _Exec()
                self.meta = {"taskSupport": "optional"}

        async def _list_tools():
            return [_Tool()]

        with patch("roam.mcp_server.mcp") as mock_mcp:
            mock_mcp.list_tools = _list_tools
            result = runner.invoke(mcp_cmd, ["--list-tools-json"])
            assert result.exit_code == 0, result.output
            data = json.loads(result.output)
            assert data["server"] == "roam-code"
            assert data["tool_count"] == 1
            assert data["tools"][0]["name"] == "roam_demo"
            assert data["tools"][0]["task_support"] == "optional"

    def test_mcp_card_flag_emits_canonical_json(self):
        """``roam mcp --card`` should emit parseable JSON with the canonical schema URL.

        W695 drive-by: W642 dropped the triple-parent fallback from the
        ``--card`` handler, leaving the CLI path itself uncovered. Only
        ``test_mcp_server_card_hash.py`` pins the bundled file's bytes;
        this test pins the CLI surface that ships the file to agents.
        """
        from roam.mcp_server import mcp_cmd

        runner = CliRunner()
        result = runner.invoke(mcp_cmd, ["--card"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["$schema"] == "https://schemas.modelcontextprotocol.io/server-card/v1"
        assert data["name"] == "roam-code"

    def test_mcp_card_flag_matches_bundled_file(self):
        """``roam mcp --card`` output must equal the bundled file byte-for-byte.

        W695 drive-by: guards against the handler accidentally re-encoding
        or pretty-printing the JSON. The handler ``rstrip()``s before
        ``click.echo`` (which re-adds a trailing newline), so we compare
        against the bundled file's content with the same rstrip.
        """
        from roam.mcp_server import mcp_cmd
        from tests._helpers.repo_root import repo_root

        bundled = (repo_root() / "src" / "roam" / "mcp-server-card.json").read_text(encoding="utf-8")

        runner = CliRunner()
        result = runner.invoke(mcp_cmd, ["--card"])
        assert result.exit_code == 0, result.output
        # click.echo appends a trailing newline to whatever it prints;
        # the handler echoed ``rstrip()``ed bytes, so output without the
        # trailing newline equals the bundled file's rstrip()ed content.
        assert result.output.rstrip("\n") == bundled.rstrip()


# ---------------------------------------------------------------------------
# Tool wrapper argument construction tests
# ---------------------------------------------------------------------------


class TestToolWrappers:
    """Test that tool wrappers construct correct CLI arguments."""

    @pytest.fixture(autouse=True)
    def _bypass_cold_start_guard(self, monkeypatch):
        """Bypass runtime policy layers so this class tests argv only.

        Without this, an index guard or the checkout's real constitution can
        short-circuit before the mocked ``_run_roam`` call, producing the
        ``Expected '_run_roam' to have been called once. Called 0 times``
        failure shape. Dedicated mode-enforcement suites exercise the default-on
        policy path; these tests isolate literal argument construction.
        """
        monkeypatch.setenv("ROAM_MCP_DISABLE_COLD_START_GUARD", "1")
        monkeypatch.setenv("ROAM_MODE_ENFORCEMENT", "0")

    def _check_args(self, fn, kwargs, expected_args):
        """Call a tool function with mocked _run_roam and verify args."""
        with patch("roam.mcp_server._run_roam") as mock:
            mock.return_value = {"ok": True}
            fn(**kwargs)
            mock.assert_called_once()
            actual_args = mock.call_args[0][0]
            assert actual_args == expected_args

    def test_roam_diff_default(self):
        from roam.mcp_server import roam_diff

        self._check_args(roam_diff, {}, ["diff"])

    def test_roam_diff_with_range(self):
        from roam.mcp_server import roam_diff

        self._check_args(
            roam_diff,
            {"commit_range": "HEAD~3..HEAD", "staged": False},
            ["diff", "HEAD~3..HEAD"],
        )

    def test_roam_diff_staged(self):
        from roam.mcp_server import roam_diff

        self._check_args(roam_diff, {"staged": True}, ["diff", "--staged"])

    def test_roam_symbol(self):
        from roam.mcp_server import roam_symbol

        # Fix D: canonical kwarg is ``symbol`` (legacy ``name`` still
        # accepted via the alias wrapper when registered through @_tool).
        self._check_args(roam_symbol, {"symbol": "foo"}, ["symbol", "foo"])

    def test_roam_symbol_full(self):
        from roam.mcp_server import roam_symbol

        self._check_args(
            roam_symbol,
            {"symbol": "foo", "full": True},
            ["symbol", "foo", "--full"],
        )

    def test_roam_deps(self):
        from roam.mcp_server import roam_deps

        self._check_args(roam_deps, {"path": "src/cli.py"}, ["deps", "src/cli.py"])

    def test_roam_uses(self):
        from roam.mcp_server import roam_uses

        self._check_args(roam_uses, {"symbol": "open_db"}, ["uses", "open_db"])

    def test_context_with_personalization(self):
        from roam.mcp_server import context

        self._check_args(
            context,
            {
                "symbol": "open_db",
                "task": "debug",
                "session_hint": "auth failure stacktrace",
                "recent_symbols": "AuthService,User",
            },
            [
                "context",
                "open_db",
                "--task",
                "debug",
                "--session-hint",
                "auth failure stacktrace",
                "--recent-symbol",
                "AuthService",
                "--recent-symbol",
                "User",
            ],
        )

    def test_roam_weather(self):
        from roam.mcp_server import roam_weather

        self._check_args(roam_weather, {"count": 10}, ["weather", "-n", "10"])

    def test_roam_debt(self):
        from roam.mcp_server import roam_debt

        self._check_args(roam_debt, {}, ["debt", "-n", "20"])

    def test_roam_debt_full(self):
        from roam.mcp_server import roam_debt

        self._check_args(
            roam_debt,
            {"limit": 5, "by_kind": True, "threshold": 10.0},
            ["debt", "-n", "5", "--by-kind", "--threshold", "10.0"],
        )

    def test_roam_debt_with_roi(self):
        from roam.mcp_server import roam_debt

        self._check_args(
            roam_debt,
            {"limit": 5, "roi": True},
            ["debt", "-n", "5", "--roi"],
        )

    def test_roam_docs_coverage(self):
        from roam.mcp_server import roam_docs_coverage

        self._check_args(
            roam_docs_coverage,
            {},
            ["docs-coverage", "--limit", "20", "--days", "90"],
        )

    def test_roam_docs_coverage_with_gate(self):
        from roam.mcp_server import roam_docs_coverage

        self._check_args(
            roam_docs_coverage,
            {"limit": 10, "days": 30, "threshold": 80},
            ["docs-coverage", "--limit", "10", "--days", "30", "--threshold", "80"],
        )

    def test_roam_suggest_refactoring(self):
        from roam.mcp_server import roam_suggest_refactoring

        self._check_args(
            roam_suggest_refactoring,
            {},
            ["suggest-refactoring", "--limit", "20", "--min-score", "45"],
        )

    def test_roam_suggest_refactoring_with_threshold(self):
        from roam.mcp_server import roam_suggest_refactoring

        self._check_args(
            roam_suggest_refactoring,
            {"limit": 10, "min_score": 60},
            ["suggest-refactoring", "--limit", "10", "--min-score", "60"],
        )

    def test_roam_plan_refactor_default(self):
        from roam.mcp_server import roam_plan_refactor

        self._check_args(
            roam_plan_refactor,
            {"symbol": "User"},
            ["plan-refactor", "User", "--operation", "auto", "--max-steps", "7"],
        )

    def test_roam_plan_refactor_with_options(self):
        from roam.mcp_server import roam_plan_refactor

        self._check_args(
            roam_plan_refactor,
            {
                "symbol": "User",
                "operation": "extract",
                "target_file": "src/user_refactor.py",
                "max_steps": 5,
            },
            [
                "plan-refactor",
                "User",
                "--operation",
                "extract",
                "--max-steps",
                "5",
                "--target-file",
                "src/user_refactor.py",
            ],
        )

    def test_roam_n1(self):
        from roam.mcp_server import roam_n1

        self._check_args(roam_n1, {}, ["n1"])

    def test_roam_n1_with_options(self):
        from roam.mcp_server import roam_n1

        self._check_args(
            roam_n1,
            {"confidence": "high", "verbose": True},
            ["n1", "--confidence", "high", "--verbose"],
        )

    def test_roam_auth_gaps(self):
        from roam.mcp_server import roam_auth_gaps

        self._check_args(roam_auth_gaps, {}, ["auth-gaps"])

    def test_roam_auth_gaps_routes_only(self):
        from roam.mcp_server import roam_auth_gaps

        self._check_args(
            roam_auth_gaps,
            {"routes_only": True},
            ["auth-gaps", "--routes-only"],
        )

    def test_roam_over_fetch(self):
        from roam.mcp_server import roam_over_fetch

        self._check_args(roam_over_fetch, {}, ["over-fetch", "--threshold", "10"])

    def test_roam_missing_index(self):
        from roam.mcp_server import roam_missing_index

        self._check_args(roam_missing_index, {}, ["missing-index"])

    def test_roam_orphan_routes(self):
        from roam.mcp_server import roam_orphan_routes

        self._check_args(roam_orphan_routes, {}, ["orphan-routes", "-n", "50"])

    def test_roam_migration_safety(self):
        from roam.mcp_server import roam_migration_safety

        self._check_args(roam_migration_safety, {}, ["migration-safety", "-n", "50"])

    def test_roam_api_drift(self):
        from roam.mcp_server import roam_api_drift

        self._check_args(roam_api_drift, {}, ["api-drift"])

    def test_roam_api_drift_explicit_medium_confidence(self):
        from roam.mcp_server import roam_api_drift

        self._check_args(
            roam_api_drift,
            {"confidence": "medium"},
            ["api-drift", "--confidence", "medium"],
        )

    def test_roam_api_drift_with_model(self):
        from roam.mcp_server import roam_api_drift

        self._check_args(
            roam_api_drift,
            {"model": "User", "confidence": "high"},
            ["api-drift", "--model", "User", "--confidence", "high"],
        )

    def test_roam_api_drift_default_confidence_matches_cli_all(self):
        from roam.mcp_server import roam_api_drift

        sig = inspect.signature(roam_api_drift)
        assert sig.parameters["confidence"].default == "all"

    def test_roam_api_drift_description_matches_php_ts_scope(self):
        from roam.mcp_server import _TOOL_METADATA, roam_api_drift

        desc = _TOOL_METADATA["roam_api_drift"]["description"].lower()
        doc = (roam_api_drift.__doc__ or "").lower()

        assert "php" in desc or "laravel" in desc
        assert "typescript" in desc
        assert "django" not in desc
        assert "serializer" not in desc
        assert "type mismatch" not in doc
        assert "backend/frontend types" not in doc

    @pytest.mark.parametrize("tool_name,rule", _MCP_WRAPPER_TRUTH_RULES.items())
    def test_mcp_wrapper_truth_rules(self, tool_name, rule):
        import roam.mcp_server as mcp_server

        fn = getattr(mcp_server, tool_name)
        desc = mcp_server._TOOL_METADATA[tool_name].get("description", "").lower()
        doc = (fn.__doc__ or "").lower()
        combined = f"{desc}\n{doc}"

        for term in rule["required_terms"]:
            assert term in combined, f"{tool_name} missing truthful scope term {term!r}"
        for term in rule["forbidden_terms"]:
            assert term not in combined, f"{tool_name} still advertises stale term {term!r}"

        sig = inspect.signature(fn)
        for param_name, expected in rule["default_params"].items():
            assert sig.parameters[param_name].default == expected

    def test_roam_init_default_args(self):
        from roam.mcp_server import roam_init

        with patch("roam.mcp_server._run_roam") as mock:
            mock.return_value = {"ok": True}
            asyncio.run(roam_init())
            mock.assert_called_once_with(["init", "--yes"], ".")

    def test_roam_init_with_root_no_yes(self):
        from roam.mcp_server import roam_init

        with patch("roam.mcp_server._run_roam") as mock:
            mock.return_value = {"ok": True}
            asyncio.run(roam_init(root="repo", yes=False))
            mock.assert_called_once_with(["init", "--root", "repo"], "repo")

    def test_roam_reindex_default_args(self):
        from roam.mcp_server import roam_reindex

        with patch("roam.mcp_server._run_roam") as mock:
            mock.return_value = {"ok": True}
            asyncio.run(roam_reindex())
            mock.assert_called_once_with(["index"], ".")

    def test_roam_reindex_with_flags(self):
        from roam.mcp_server import roam_reindex

        with patch("roam.mcp_server._run_roam") as mock:
            mock.return_value = {"ok": True}
            asyncio.run(roam_reindex(force=True, verbose=True, confirm_force=True, root="repo"))
            mock.assert_called_once_with(["index", "--force", "--verbose"], "repo")

    def test_roam_reindex_force_requires_elicitation_when_unavailable(self):
        from roam.mcp_server import roam_reindex

        result = asyncio.run(roam_reindex(force=True))
        assert result["isError"] is True
        assert result["error_code"] == "ELICITATION_REQUIRED"

    def test_roam_reindex_force_cancelled_by_elicitation(self):
        from roam.mcp_server import roam_reindex

        class _Ctx:
            async def elicit(self, _message, _response_type):
                return SimpleNamespace(action="decline")

        result = asyncio.run(roam_reindex(force=True, ctx=_Ctx()))
        assert result["cancelled"] is True
        assert "cancelled" in result["summary"]["verdict"]

    def test_roam_reindex_force_accepts_elicitation(self):
        from roam.mcp_server import roam_reindex

        class _Ctx:
            async def elicit(self, _message, _response_type):
                return SimpleNamespace(action="accept", data="continue")

            async def report_progress(self, **kwargs):
                return None

            async def info(self, _message):
                return None

        # When a Context with progress hooks is supplied, reindex now
        # uses the phase-progress subprocess path. Patch that so we can
        # assert on the reindex args without spawning a real subprocess.
        async def fake_phase_progress(args, ctx=None, cwd=None, initial_message=""):
            return 0, json.dumps({"summary": {"verdict": "ok"}}), ""

        with patch(
            "roam.mcp_extras.progress.run_with_phase_progress",
            side_effect=fake_phase_progress,
        ) as mock:
            result = asyncio.run(roam_reindex(force=True, ctx=_Ctx()))
            mock.assert_called_once()
            args = mock.call_args[0][0]
            assert args == ["index", "--force"]
            assert result.get("force") is True


# ---------------------------------------------------------------------------
# Error pattern table tests
# ---------------------------------------------------------------------------


class TestErrorPatterns:
    """Test the _ERROR_PATTERNS table structure."""

    def test_patterns_are_lowercase(self):
        from roam.mcp_server import _ERROR_PATTERNS

        for pattern, code, hint in _ERROR_PATTERNS:
            assert pattern == pattern.lower(), f"pattern '{pattern}' should be lowercase"

    def test_codes_are_uppercase(self):
        from roam.mcp_server import _ERROR_PATTERNS

        for pattern, code, hint in _ERROR_PATTERNS:
            assert code == code.upper(), f"code '{code}' should be uppercase"

    def test_hints_end_with_period(self):
        from roam.mcp_server import _ERROR_PATTERNS

        for pattern, code, hint in _ERROR_PATTERNS:
            assert hint.endswith("."), f"hint for {code} should end with period"

    def test_no_duplicate_patterns(self):
        from roam.mcp_server import _ERROR_PATTERNS

        patterns = [p for p, _, _ in _ERROR_PATTERNS]
        assert len(patterns) == len(set(patterns)), "duplicate patterns found"


# ---------------------------------------------------------------------------
# _compound_envelope tests
# ---------------------------------------------------------------------------


class TestCompoundEnvelope:
    """Test the compound envelope builder."""

    def test_all_sections_succeed(self):
        from roam.mcp_server import _compound_envelope

        result = _compound_envelope(
            "test-op",
            [
                ("alpha", {"summary": {"verdict": "ok alpha"}, "data": [1, 2]}),
                ("beta", {"summary": {"verdict": "ok beta"}, "extra": "hi"}),
            ],
        )
        assert result["command"] == "test-op"
        assert "alpha" in result
        assert "beta" in result
        assert result["summary"]["sections"] == ["alpha", "beta"]
        assert result["summary"]["errors"] == 0
        assert "alpha: ok alpha" in result["summary"]["verdict"]
        assert "beta: ok beta" in result["summary"]["verdict"]
        assert "_errors" not in result

    def test_one_section_fails(self):
        from roam.mcp_server import _compound_envelope

        result = _compound_envelope(
            "test-op",
            [
                ("alpha", {"summary": {"verdict": "good"}, "val": 1}),
                ("beta", {"error": "something broke"}),
            ],
        )
        assert result["summary"]["errors"] == 1
        assert "alpha" in result
        assert "beta" not in result  # failed section not in top-level
        assert "_errors" in result
        assert result["_errors"][0]["command"] == "beta"

    def test_all_sections_fail(self):
        from roam.mcp_server import _compound_envelope

        result = _compound_envelope(
            "test-op",
            [
                ("alpha", {"error": "err1"}),
                ("beta", {"error": "err2"}),
            ],
        )
        assert result["summary"]["errors"] == 2
        assert result["summary"]["sections"] == []
        assert len(result["_errors"]) == 2

    def test_empty_dict_treated_as_error(self):
        from roam.mcp_server import _compound_envelope

        result = _compound_envelope(
            "test-op",
            [
                ("alpha", {}),
            ],
        )
        assert result["summary"]["errors"] == 1

    def test_meta_kwargs_in_summary(self):
        from roam.mcp_server import _compound_envelope

        result = _compound_envelope(
            "test-op",
            [
                ("alpha", {"summary": {"verdict": "ok"}}),
            ],
            target="my_func",
        )
        assert result["summary"]["target"] == "my_func"

    def test_compound_workflow_metadata(self):
        from roam.mcp_server import _compound_envelope

        result = _compound_envelope(
            "explore",
            [
                ("understand", {"summary": {"verdict": "ok"}}),
            ],
        )
        assert result["workflow"]["recipe"] == "onboard"
        assert result["summary"]["workflow_phase"] == "discover"
        assert result["summary"]["workflow_recipe"] == "onboard"

    def test_verdict_without_sub_verdicts(self):
        from roam.mcp_server import _compound_envelope

        result = _compound_envelope(
            "test-op",
            [
                ("alpha", {"data": 1}),  # no summary.verdict
            ],
        )
        assert result["summary"]["verdict"] == "compound operation completed"


# ---------------------------------------------------------------------------
# Compound operation tests
# ---------------------------------------------------------------------------


class TestCompoundOperations:
    """Test compound MCP operations."""

    @pytest.fixture(autouse=True)
    def _bypass_cold_start_guard(self, monkeypatch):
        """W843: bypass the W296 cold-start guard so each sub-command in
        a compound recipe reaches ``_run_roam``. See the matching fixture
        on ``TestToolWrappers`` for the full rationale.
        """
        monkeypatch.setenv("ROAM_MCP_DISABLE_COLD_START_GUARD", "1")

    def test_explore_without_symbol(self):
        from roam.mcp_server import explore

        overview = {"summary": {"verdict": "Python codebase, 85/100"}, "stack": ["python"]}
        with patch("roam.mcp_server._run_roam") as mock:
            mock.return_value = overview
            result = asyncio.run(explore())
            mock.assert_called_once_with(["understand"], ".")
        assert result["command"] == "explore"
        assert "understand" in result
        assert result["understand"] == overview

    def test_explore_with_symbol(self):
        from roam.mcp_server import explore

        overview = {"summary": {"verdict": "Python codebase"}}
        ctx = {"summary": {"verdict": "open_db context"}, "callers": []}
        with patch("roam.mcp_server._run_roam") as mock:
            mock.side_effect = [overview, ctx]
            result = asyncio.run(explore(symbol="open_db"))
            assert mock.call_count == 2
            assert mock.call_args_list[0][0][0] == ["understand"]
            assert mock.call_args_list[1][0][0] == ["context", "open_db", "--task", "understand"]
        assert "understand" in result
        assert "context" in result
        assert result["summary"]["target"] == "open_db"

    def test_explore_with_personalization(self):
        from roam.mcp_server import explore

        overview = {"summary": {"verdict": "Python codebase"}}
        ctx = {"summary": {"verdict": "open_db context"}, "callers": []}
        with patch("roam.mcp_server._run_roam") as mock:
            mock.side_effect = [overview, ctx]
            asyncio.run(
                explore(
                    symbol="open_db",
                    session_hint="auth token refresh flow",
                    recent_symbols="AuthService,User",
                )
            )
            assert mock.call_count == 2
            assert mock.call_args_list[1][0][0] == [
                "context",
                "open_db",
                "--task",
                "understand",
                "--session-hint",
                "auth token refresh flow",
                "--recent-symbol",
                "AuthService",
                "--recent-symbol",
                "User",
            ]

    def test_prepare_change(self):
        from roam.mcp_server import prepare_change

        pf = {"summary": {"verdict": "LOW risk"}, "blast_radius": {}}
        ctx = {"summary": {"verdict": "3 files to read"}, "files": []}
        eff = {"summary": {"verdict": "2 effects"}, "effects": []}
        with patch("roam.mcp_server._run_roam") as mock:
            mock.side_effect = [pf, ctx, eff]
            result = prepare_change(symbol="my_func")
            assert mock.call_count == 3
            assert mock.call_args_list[0][0][0] == ["preflight", "my_func"]
            assert mock.call_args_list[1][0][0] == ["context", "my_func", "--task", "refactor"]
            assert mock.call_args_list[2][0][0] == ["effects", "my_func"]
        assert "preflight" in result
        assert "context" in result
        assert "effects" in result
        # W430: ``prepare_change`` now forwards ``symbol=symbol`` to
        # ``_compound_envelope``, so the meta-kwarg surfaces under the
        # canonical name in summary.
        assert result["summary"]["symbol"] == "my_func"

    def test_prepare_change_with_personalization(self):
        from roam.mcp_server import prepare_change

        pf = {"summary": {"verdict": "ok"}}
        ctx = {"summary": {"verdict": "ok"}}
        eff = {"summary": {"verdict": "ok"}}
        with patch("roam.mcp_server._run_roam") as mock:
            mock.side_effect = [pf, ctx, eff]
            prepare_change(
                symbol="my_func",
                session_hint="refactor billing domain",
                recent_symbols="Invoice,Payment",
            )
            assert mock.call_args_list[1][0][0] == [
                "context",
                "my_func",
                "--task",
                "refactor",
                "--session-hint",
                "refactor billing domain",
                "--recent-symbol",
                "Invoice",
                "--recent-symbol",
                "Payment",
            ]

    @pytest.mark.parametrize(
        ("preflight", "partial", "failed"),
        [
            ({"summary": {"verdict": "LOW risk"}}, False, []),
            ({"summary": {"verdict": "incomplete coverage", "partial_success": True}}, True, []),
            ({"error": "Git failed"}, True, ["preflight"]),
        ],
    )
    def test_prepare_change_staged_only(self, preflight, partial, failed):
        from roam.mcp_server import prepare_change

        with patch("roam.mcp_server._run_roam", return_value=preflight) as run:
            result = prepare_change(symbol="", staged=True)
        run.assert_called_once_with(["preflight", "--staged"], ".")
        summary = result["summary"]
        assert summary["failed_subcommands"] == failed
        assert summary["errors"] == len(failed)
        assert summary["partial_success"] is partial
        assert summary["skipped_subcommands"] == {"context": "requires_symbol", "effects": "requires_symbol"}
        if failed:
            assert result["_errors"] == [{"command": "preflight", "error": "Git failed"}]
        else:
            assert summary["sections"] == ["preflight"]
            assert result["preflight"] == preflight
            assert "_errors" not in result

    def test_prepare_change_symbol_preserves_partial_staged_scope(self):
        from roam.mcp_server import prepare_change

        preflight = {"summary": {"verdict": "Incomplete staged preflight", "partial_success": True}}
        with patch("roam.mcp_server._run_roam") as run:
            run.side_effect = [
                preflight,
                {"summary": {"verdict": "context ok"}},
                {"summary": {"verdict": "effects ok"}},
            ]
            result = prepare_change(symbol="delivery_cost", staged=True)
        assert result["summary"]["sections"] == ["preflight", "context", "effects"]
        assert result["summary"]["failed_subcommands"] == []
        assert result["summary"]["partial_success"] is True
        assert "skipped_subcommands" not in result["summary"]

    def test_prepare_change_staged(self):
        from roam.mcp_server import prepare_change

        pf = {"summary": {"verdict": "ok"}}
        ctx = {"summary": {"verdict": "ok"}}
        eff = {"summary": {"verdict": "ok"}}
        with patch("roam.mcp_server._run_roam") as mock:
            mock.side_effect = [pf, ctx, eff]
            prepare_change(symbol="func", staged=True)
            # First call should include --staged
            assert "--staged" in mock.call_args_list[0][0][0]

    def test_review_change_default(self):
        from roam.mcp_server import review_change

        risk = {"summary": {"verdict": "LOW 12/100"}}
        brk = {"target": "HEAD~1", "summary": {"verdict": "0 breaking"}}
        diff = {"summary": {"verdict": "2 files"}}
        with patch("roam.mcp_server._run_roam") as mock:
            mock.side_effect = [risk, brk, diff]
            result = review_change()
            assert mock.call_count == 3
            assert mock.call_args_list[0][0][0] == ["pr-risk"]
            assert mock.call_args_list[1][0][0] == ["breaking"]
            assert mock.call_args_list[2][0][0] == ["pr-diff"]
        assert "pr_risk" in result
        assert "breaking_changes" in result
        assert "pr_diff" in result
        assert result["summary"]["comparison_basis"] == {
            "pr_risk": "unstaged",
            "breaking_changes": "HEAD~1",
            "pr_diff": "unstaged",
        }
        assert "unstaged" in result["summary"]["verdict"]

    def test_review_change_with_range(self):
        from roam.mcp_server import review_change

        data = {"summary": {"verdict": "ok"}}
        with patch("roam.mcp_server._run_roam") as mock:
            mock.return_value = data
            review_change(commit_range="main..HEAD")
            assert mock.call_args_list[0][0][0] == ["pr-risk", "main..HEAD"]
            assert mock.call_args_list[1][0][0] == ["breaking", "main..HEAD"]
            assert mock.call_args_list[2][0][0] == ["pr-diff", "--range", "main..HEAD"]

    def test_review_change_range_wins_over_staged_for_every_child(self):
        from roam.mcp_server import review_change

        with patch("roam.mcp_server._run_roam", return_value={"summary": {"verdict": "ok"}}) as run:
            review_change(staged=True, commit_range="base..tip", budget=800)
        assert [c.args[0] for c in run.call_args_list] == [
            ["--budget", "800", "pr-risk", "base..tip"],
            ["--budget", "800", "breaking", "base..tip"],
            ["--budget", "800", "pr-diff", "--range", "base..tip"],
        ]

    def test_review_change_staged(self):
        from roam.mcp_server import review_change

        data = {"summary": {"verdict": "ok"}}
        with patch("roam.mcp_server._run_roam", return_value=data) as run:
            result = review_change(staged=True)
        assert [c.args[0] for c in run.call_args_list] == [["pr-risk", "--staged"], ["pr-diff", "--staged"]]
        assert result["summary"]["partial_success"] is True
        assert result["summary"]["failed_subcommands"] == ["breaking_changes"]
        assert result["breaking_changes"]["summary"]["state"] == "unsupported_staged"

    def test_review_change_uses_committed_range_in_clean_checkout(self, project_factory, monkeypatch):
        from roam.mcp_server import review_change

        root = project_factory(
            {"calc.py": "def calc(x):\n    return x + 1\n"},
            extra_commits=[({"calc.py": "def calc(x):\n    return x + 2\n"}, "change calc")],
        )
        monkeypatch.chdir(root)
        result = review_change(commit_range="HEAD~1..HEAD")
        assert result["pr_risk"]["summary"]["changed_files"] == 1
        assert result["pr_risk"]["per_file"][0]["path"] == "calc.py"
        assert result["summary"]["partial_success"] is False
        assert result["summary"]["failed_subcommands"] == []

        invalid = review_change(commit_range="missing-ref..HEAD")
        assert invalid["summary"]["partial_success"] is True
        assert invalid["summary"]["state"] == "git_error"
        assert invalid["summary"]["failed_subcommands"] == ["pr_risk", "breaking_changes", "pr_diff"]

        empty = review_change(commit_range="HEAD..HEAD")
        assert empty["summary"]["state"] == "no_changes"
        assert empty["summary"]["partial_success"] is True
        assert empty["pr_risk"]["summary"]["partial_success"] is False

    def test_review_change_retains_partial_child_without_changing_other_compounds(self):
        from roam.mcp_server import _compound_envelope

        child = {"summary": {"verdict": "One path skipped", "partial_success": True}}
        report = _compound_envelope("review-change", [("pr_diff", child)])
        assert report["summary"]["partial_success"] is True
        assert report["summary"]["failed_subcommands"] == ["pr_diff"]
        assert report["pr_diff"] == child
        assert _compound_envelope("for-refactor", [("pr_diff", child)])["summary"]["partial_success"] is False

    def test_review_change_preserves_partial_index_state(self):
        from roam.mcp_server import _compound_envelope

        risk = {"summary": {"state": "partial_index", "partial_success": True, "verdict": "1 of 2 files mapped"}}
        report = _compound_envelope("review-change", [("pr_risk", risk)])
        assert report["summary"]["state"] == "partial_index"
        assert report["summary"]["failed_subcommands"] == ["pr_risk"]
        assert report["pr_risk"] == risk

    def test_diagnose_issue(self):
        from roam.mcp_server import diagnose_issue

        diag = {"summary": {"verdict": "top suspect: parse_input"}, "suspects": []}
        eff = {"summary": {"verdict": "3 effects"}, "effects": []}
        with patch("roam.mcp_server._run_roam") as mock:
            mock.side_effect = [diag, eff]
            result = diagnose_issue(symbol="broken_func")
            assert mock.call_count == 2
            assert mock.call_args_list[0][0][0] == ["diagnose", "broken_func", "--depth", "2"]
            assert mock.call_args_list[1][0][0] == ["effects", "broken_func"]
        assert "diagnose" in result
        assert "effects" in result
        assert result["summary"]["target"] == "broken_func"

    def test_diagnose_issue_custom_depth(self):
        from roam.mcp_server import diagnose_issue

        data = {"summary": {"verdict": "ok"}}
        with patch("roam.mcp_server._run_roam") as mock:
            mock.return_value = data
            diagnose_issue(symbol="func", depth=5)
            assert "--depth" in mock.call_args_list[0][0][0]
            assert "5" in mock.call_args_list[0][0][0]

    def test_compound_handles_sub_error(self):
        """Compound operations should include errors without crashing."""
        from roam.mcp_server import explore

        overview = {"error": "No .roam directory found"}
        with patch("roam.mcp_server._run_roam") as mock:
            mock.return_value = overview
            result = asyncio.run(explore())
        assert result["summary"]["errors"] == 1
        assert "_errors" in result

    def test_compound_functions_are_callable(self):
        """All 4 compound functions should be importable and callable."""
        from roam.mcp_server import diagnose_issue, explore, prepare_change, review_change

        assert callable(explore)
        assert callable(prepare_change)
        assert callable(review_change)
        assert callable(diagnose_issue)


# ---------------------------------------------------------------------------
# Schema tests
# ---------------------------------------------------------------------------


class TestSchemas:
    """Test output schema infrastructure."""

    def test_envelope_schema_structure(self):
        from roam.mcp_server import _ENVELOPE_SCHEMA

        assert _ENVELOPE_SCHEMA["type"] == "object"
        props = _ENVELOPE_SCHEMA["properties"]
        assert "command" in props
        assert "summary" in props
        assert "verdict" in props["summary"]["properties"]

    def test_make_schema_basic(self):
        from roam.mcp_server import _make_schema

        schema = _make_schema()
        assert schema["type"] == "object"
        assert "verdict" in schema["properties"]["summary"]["properties"]

    def test_make_schema_with_summary_fields(self):
        from roam.mcp_server import _make_schema

        schema = _make_schema({"score": {"type": "number"}})
        summary_props = schema["properties"]["summary"]["properties"]
        assert "verdict" in summary_props
        assert "score" in summary_props
        assert summary_props["score"]["type"] == "number"

    def test_make_schema_with_payload_fields(self):
        from roam.mcp_server import _make_schema

        schema = _make_schema(results={"type": "array"})
        assert "results" in schema["properties"]
        assert schema["properties"]["results"]["type"] == "array"

    def test_compound_schemas_exist(self):
        from roam.mcp_server import (
            _SCHEMA_DIAGNOSE_ISSUE,
            _SCHEMA_EXPLORE,
            _SCHEMA_PREPARE_CHANGE,
            _SCHEMA_REVIEW_CHANGE,
        )

        for schema in [
            _SCHEMA_EXPLORE,
            _SCHEMA_PREPARE_CHANGE,
            _SCHEMA_REVIEW_CHANGE,
            _SCHEMA_DIAGNOSE_ISSUE,
        ]:
            assert schema["type"] == "object"
            assert "summary" in schema["properties"]
            assert "workflow" in schema["properties"]

    def test_explore_schema_has_sections(self):
        from roam.mcp_server import _SCHEMA_EXPLORE

        props = _SCHEMA_EXPLORE["properties"]
        assert "understand" in props
        assert "context" in props
        assert "sections" in props["summary"]["properties"]

    def test_prepare_change_schema_has_sections(self):
        from roam.mcp_server import _SCHEMA_PREPARE_CHANGE

        props = _SCHEMA_PREPARE_CHANGE["properties"]
        assert "preflight" in props
        assert "context" in props
        assert "effects" in props

    def test_review_change_schema_has_sections(self):
        from roam.mcp_server import _SCHEMA_REVIEW_CHANGE

        props = _SCHEMA_REVIEW_CHANGE["properties"]
        assert "pr_risk" in props
        assert "breaking_changes" in props
        assert "pr_diff" in props

    def test_diagnose_issue_schema_has_sections(self):
        from roam.mcp_server import _SCHEMA_DIAGNOSE_ISSUE

        props = _SCHEMA_DIAGNOSE_ISSUE["properties"]
        assert "diagnose" in props
        assert "effects" in props

    def test_core_tool_schemas_exist(self):
        from roam.mcp_server import (
            _SCHEMA_CONTEXT,
            _SCHEMA_DIAGNOSE,
            _SCHEMA_DIFF,
            _SCHEMA_HEALTH,
            _SCHEMA_IMPACT,
            _SCHEMA_PR_RISK,
            _SCHEMA_PREFLIGHT,
            _SCHEMA_SEARCH,
            _SCHEMA_TRACE,
            _SCHEMA_UNDERSTAND,
        )

        for schema in [
            _SCHEMA_UNDERSTAND,
            _SCHEMA_HEALTH,
            _SCHEMA_SEARCH,
            _SCHEMA_PREFLIGHT,
            _SCHEMA_CONTEXT,
            _SCHEMA_IMPACT,
            _SCHEMA_PR_RISK,
            _SCHEMA_DIFF,
            _SCHEMA_DIAGNOSE,
            _SCHEMA_TRACE,
        ]:
            assert schema["type"] == "object"
            assert "summary" in schema["properties"]

    def test_health_schema_has_score(self):
        from roam.mcp_server import _SCHEMA_HEALTH

        summary_props = _SCHEMA_HEALTH["properties"]["summary"]["properties"]
        assert "health_score" in summary_props

    def test_search_schema_has_results(self):
        from roam.mcp_server import _SCHEMA_SEARCH

        assert "results" in _SCHEMA_SEARCH["properties"]
        assert _SCHEMA_SEARCH["properties"]["results"]["type"] == "array"


# ---------------------------------------------------------------------------
# Structured error tests (#116, #117)
# ---------------------------------------------------------------------------


class TestStructuredErrors:
    """Test MCP-compliant structured error responses (#116, #117)."""

    def test_inprocess_error_has_isError(self):
        from roam.mcp_server import _run_roam

        mock_result = MagicMock()
        mock_result.exit_code = 1
        mock_result.output = "Error: No .roam directory found"
        mock_result.exception = None
        with patch("click.testing.CliRunner.invoke", return_value=mock_result):
            result = _run_roam(["health"], ".")
            assert result["isError"] is True
            assert "retryable" in result
            assert "suggested_action" in result

    def test_retryable_db_locked(self):
        from roam.mcp_server import _run_roam

        mock_result = MagicMock()
        mock_result.exit_code = 1
        mock_result.output = "sqlite3.OperationalError: database is locked"
        mock_result.exception = None
        with patch("click.testing.CliRunner.invoke", return_value=mock_result):
            result = _run_roam(["health"], ".")
            assert result["retryable"] is True

    def test_not_retryable_permission_denied(self):
        from roam.mcp_server import _run_roam

        mock_result = MagicMock()
        mock_result.exit_code = 1
        mock_result.output = "OSError: Permission denied"
        mock_result.exception = None
        with patch("click.testing.CliRunner.invoke", return_value=mock_result):
            result = _run_roam(["health"], ".")
            assert result["retryable"] is False

    def test_subprocess_error_has_structured_fields(self):
        from roam.mcp_server import _run_roam

        with patch("subprocess.run") as mock:
            mock.return_value = MagicMock(
                returncode=1,
                stdout="",
                stderr="Error: No .roam directory found",
            )
            result = _run_roam(["health"], "/other/project")
            assert result["isError"] is True
            assert "retryable" in result
            assert "suggested_action" in result

    def test_success_no_isError(self):
        """Successful responses should NOT have isError."""
        from roam.mcp_server import _run_roam

        payload = {"summary": {"health_score": 85}}
        mock_result = MagicMock()
        mock_result.exit_code = 0
        mock_result.output = json.dumps(payload)
        mock_result.exception = None
        with patch("click.testing.CliRunner.invoke", return_value=mock_result):
            result = _run_roam(["health"], ".")
            assert "isError" not in result

    def test_structured_error_helper(self):
        """_structured_error should add isError, retryable, suggested_action."""
        from roam.mcp_server import _structured_error

        err = {"error": "db locked", "error_code": "DB_LOCKED", "hint": "wait and retry."}
        result = _structured_error(err)
        assert result["isError"] is True
        assert result["retryable"] is True
        assert result["suggested_action"] == "wait and retry."

    def test_structured_error_not_retryable(self):
        """Non-retryable error codes should have retryable=False."""
        from roam.mcp_server import _structured_error

        err = {"error": "not found", "error_code": "INDEX_NOT_FOUND", "hint": "run roam init."}
        result = _structured_error(err)
        assert result["isError"] is True
        assert result["retryable"] is False

    def test_structured_error_unknown_code(self):
        """Unknown error codes default to retryable=False."""
        from roam.mcp_server import _structured_error

        err = {"error": "something", "hint": "check logs."}
        result = _structured_error(err)
        assert result["retryable"] is False
        assert result["suggested_action"] == "check logs."


# ---------------------------------------------------------------------------
# MCP Prompt tests (#118)
# ---------------------------------------------------------------------------


class TestMcpPrompts:
    """Test MCP prompt registration (#118)."""

    def test_prompts_defined(self):
        """All 5 prompts should be defined as functions."""
        import roam.mcp_server as mod

        for name in [
            "prompt_onboard",
            "prompt_review",
            "prompt_debug",
            "prompt_refactor",
            "prompt_health_check",
        ]:
            assert hasattr(mod, name), f"Missing prompt function: {name}"
            assert callable(getattr(mod, name))

    def test_prompt_onboard_returns_string(self):
        from roam.mcp_server import prompt_onboard

        result = prompt_onboard()
        assert isinstance(result, str)
        assert "roam_explore" in result

    def test_prompt_review_returns_string(self):
        from roam.mcp_server import prompt_review

        result = prompt_review()
        assert isinstance(result, str)
        assert "roam_review_change" in result

    def test_prompt_debug_with_symbol(self):
        from roam.mcp_server import prompt_debug

        result = prompt_debug(symbol="my_function")
        assert "my_function" in result

    def test_prompt_debug_without_symbol(self):
        from roam.mcp_server import prompt_debug

        result = prompt_debug()
        assert isinstance(result, str)

    def test_prompt_refactor_with_symbol(self):
        from roam.mcp_server import prompt_refactor

        result = prompt_refactor(symbol="my_class")
        assert "my_class" in result

    def test_prompt_refactor_without_symbol(self):
        from roam.mcp_server import prompt_refactor

        result = prompt_refactor()
        assert isinstance(result, str)
        assert "roam_prepare_change" in result

    def test_prompt_health_check_returns_string(self):
        from roam.mcp_server import prompt_health_check

        result = prompt_health_check()
        assert isinstance(result, str)
        assert "roam_health" in result


# ---------------------------------------------------------------------------
# Response metadata tests (#119)
# ---------------------------------------------------------------------------


class TestResponseMetadata:
    """Test _meta enrichment in json_envelope (#119)."""

    def test_meta_has_response_tokens(self):
        from roam.output.formatter import json_envelope

        env = json_envelope("health", summary={"verdict": "ok"})
        assert "response_tokens" in env["_meta"]
        assert isinstance(env["_meta"]["response_tokens"], int)
        assert env["_meta"]["response_tokens"] > 0

    def test_meta_has_cacheable(self):
        from roam.output.formatter import json_envelope

        env = json_envelope("health", summary={"verdict": "ok"})
        assert env["_meta"]["cacheable"] is True
        assert env["_meta"]["cache_ttl_s"] == 300

    def test_non_cacheable_command(self):
        from roam.output.formatter import json_envelope

        env = json_envelope("mutate", summary={"verdict": "done"})
        assert env["_meta"]["cacheable"] is False
        assert env["_meta"]["cache_ttl_s"] == 0

    def test_volatile_command(self):
        from roam.output.formatter import json_envelope

        env = json_envelope("diff", summary={"verdict": "changes found"})
        assert env["_meta"]["cacheable"] is True
        assert env["_meta"]["cache_ttl_s"] == 60

    def test_latency_ms_placeholder(self):
        from roam.output.formatter import json_envelope

        env = json_envelope("health", summary={"verdict": "ok"})
        assert env["_meta"]["latency_ms"] is None

    def test_all_non_cacheable_commands(self):
        """All commands in _NON_CACHEABLE_COMMANDS should produce cacheable=False."""
        from roam.output.formatter import _NON_CACHEABLE_COMMANDS, json_envelope

        for cmd in _NON_CACHEABLE_COMMANDS:
            env = json_envelope(cmd, summary={"verdict": "ok"})
            assert env["_meta"]["cacheable"] is False, f"{cmd} should be non-cacheable"
            assert env["_meta"]["cache_ttl_s"] == 0, f"{cmd} should have cache_ttl_s=0"

    def test_all_volatile_commands(self):
        """All commands in _VOLATILE_COMMANDS should produce cache_ttl_s=60."""
        from roam.output.formatter import _VOLATILE_COMMANDS, json_envelope

        for cmd in _VOLATILE_COMMANDS:
            env = json_envelope(cmd, summary={"verdict": "ok"})
            assert env["_meta"]["cacheable"] is True, f"{cmd} should be cacheable"
            assert env["_meta"]["cache_ttl_s"] == 60, f"{cmd} should have cache_ttl_s=60"
