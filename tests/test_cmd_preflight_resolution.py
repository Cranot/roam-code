"""W1243 — Pattern-2 variant-D resolution-state disclosure on ``cmd_preflight``.

W1233's audit verdict NON-COMPLIANT flagged that the happy-path envelope was
silent on whether the target resolved as a symbol, a file, a fuzzy LIKE match,
or didn't resolve at all. The W1241 ``resolution_disclosure()`` helper now
backs preflight's happy-path verdict suffix + envelope-level ``resolution`` /
``partial_success`` fields.

This test file locks in one assertion per closed-enum kind so the four
branches in ``_resolve_targets`` can never silently regress:

* ``symbol``    — ``find_symbol`` returns an exact name / qualified-name match
* ``file``      — target string is a file path; ``_resolve_file_symbols`` hits
* ``fuzzy``     — ``find_symbol`` returns a LIKE-fallback (substring) match
* ``unresolved``— neither tier hit; existing error-envelope path

Scope: behaviour-only tests against the JSON envelope shape. No new fixtures.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


sys.path.insert(0, str(Path(__file__).parent))
from conftest import invoke_cli, parse_json_output  # noqa: E402


@pytest.fixture
def cli_runner():
    """Provide a Click CliRunner (Click 8.3+ removed mix_stderr)."""
    return CliRunner()


class TestPreflightResolutionDisclosure:
    """W1243 — resolution disclosure on every closed-enum branch."""

    def test_symbol_resolution_emits_symbol_kind(self, indexed_project, cli_runner, monkeypatch):
        """Exact resolution remains visible when other measurements lack data.

        The class target resolves exactly, but the small fixture lacks data
        for several review signals. Resolution success does not establish
        that the entire preflight measurement completed.
        """
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["preflight", "User"], json_mode=True)
        data = parse_json_output(result, "preflight")
        assert data["summary"]["resolution"] == "symbol"
        no_data = sum(
            data[signal].get("state") is not None
            for signal in ("blast_radius", "tests", "complexity", "coupling", "fitness")
        )
        assert no_data >= 3
        assert data["summary"]["partial_success"] is True
        # top-level mirror so envelope-shape readers find it without
        # diving into summary
        assert data["resolution"] == "symbol"
        assert data["partial_success"] is True
        # verdict must NOT carry a degraded-tier suffix on exact matches
        assert "[fuzzy resolution]" not in data["summary"]["verdict"]
        assert "[file fallback]" not in data["summary"]["verdict"]

    def test_file_resolution_emits_file_kind(self, indexed_project, cli_runner, monkeypatch):
        """File-path target emits ``resolution: "file"`` + partial_success=True.

        ``_looks_like_file`` flips on the ``/`` in the target string and
        routes through ``_resolve_file_symbols`` instead of
        ``find_symbol``. Per W1241 polarity, file-fallback resolutions
        are partial: the agent asked for a path, not a single symbol,
        so the success verdict must disclose the degraded tier.
        """
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["preflight", "src/models.py"], json_mode=True)
        data = parse_json_output(result, "preflight")
        assert data["summary"]["resolution"] == "file"
        assert data["summary"]["partial_success"] is True
        assert data["resolution"] == "file"
        assert data["partial_success"] is True
        # Degraded-tier suffix appears on the verdict so agents reading
        # the summary alone see the disclosure (LAW 6).
        assert "[file fallback]" in data["summary"]["verdict"]

    def test_fuzzy_resolution_emits_fuzzy_kind(self, indexed_project, cli_runner, monkeypatch):
        """LIKE-fallback match emits ``resolution: "fuzzy"`` + partial_success=True.

        ``find_symbol`` runs (qualified_name == ?) -> (name == ?) ->
        (name LIKE %?%). The first two tiers fail on a substring-only
        match. ``Use`` is a substring of ``User`` / no exact match for
        ``Use`` exists in the fixture, so resolution drops to the LIKE
        tier. Agents reading the envelope must see ``"fuzzy"`` plus the
        degraded verdict suffix so they know to re-issue with a more
        precise name.
        """
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["preflight", "Use"], json_mode=True)
        data = parse_json_output(result, "preflight")
        # Happy-path: the LIKE tier MUST have matched something
        # (``Use`` is a substring of ``User`` and ``unused_helper``).
        # If the test infrastructure changes such that nothing matches,
        # the resolution would be ``unresolved`` and this test would
        # surface the regression.
        assert data["summary"]["resolution"] == "fuzzy", (
            f"expected fuzzy resolution, got {data['summary'].get('resolution')!r} "
            f"with verdict {data['summary'].get('verdict')!r}"
        )
        assert data["summary"]["partial_success"] is True
        assert data["resolution"] == "fuzzy"
        assert data["partial_success"] is True
        assert "[fuzzy resolution]" in data["summary"]["verdict"]

    def test_unresolved_resolution_emits_unresolved_kind(self, indexed_project, cli_runner, monkeypatch):
        """Symbol-not-found emits ``resolution: "unresolved"`` on error envelope.

        The error path already set ``partial_success: True`` and a
        ``"target not found"`` verdict; W1243 additionally stamps the
        canonical ``resolution: "unresolved"`` field so unresolved is
        machine-distinguishable from a successful-but-degraded match.
        """
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(
            cli_runner,
            ["preflight", "ZZZ_NoSuchSymbolAnywhere_ZZZ"],
            json_mode=True,
        )
        data = parse_json_output(result, "preflight")
        assert data["summary"]["resolution"] == "unresolved"
        assert data["summary"]["partial_success"] is True
        # Top-level mirror present on the error envelope too.
        assert data["resolution"] == "unresolved"
        assert data["partial_success"] is True
        # Error path keeps the existing ``risk_level`` shape.
        assert data["summary"]["risk_level"] == "UNKNOWN"


@pytest.mark.parametrize("stage", ["clean", "git_error", "unindexed", "mixed", "indexed", "symbol_free"])
def test_staged_preflight_reports_exact_git_scope(project_factory, cli_runner, stage):
    project = project_factory(
        {
            "nested/fresh.py": "def different(): return 1\n",
            "core.py": "def known(): return 1\n",
            "tests/test_known.py": "from core import known\ndef test_known(): assert known() == 1\n",
            "pytest.ini": "[pytest]\n",
            "empty.py": "# no symbols\n",
        }
    )
    staged = []
    if stage == "git_error":
        (project / ".git/index").write_bytes(b"invalid index")
    if stage in {"unindexed", "mixed"}:
        (project / "fresh.py").write_text("def distinct(): return 2\n", encoding="utf-8")
        staged.append("fresh.py")
    if stage in {"indexed", "mixed"}:
        (project / "core.py").write_text("def known(): return 2\n", encoding="utf-8")
        staged.append("core.py")
    if stage == "symbol_free":
        (project / "empty.py").write_text("# still no symbols\n", encoding="utf-8")
        staged.append("empty.py")
    if staged:
        subprocess.run(["git", "add", "--", *staged], cwd=project, check=True, timeout=15)

    result = invoke_cli(cli_runner, ["preflight", "--staged"], cwd=project / "nested", json_mode=True)
    data = parse_json_output(result, "preflight")
    summary = data["summary"]
    if stage in {"mixed", "indexed"}:
        assert data["tests"]["test_files"] == ["tests/test_known.py"]
        assert summary["files_checked"] == 1
    if stage in {"unindexed", "mixed"}:
        assert summary["state"] == "staged_paths_unindexed"
        assert summary["staged_files"] == len(staged)
        assert summary["unindexed_staged_files"] == 1
        assert data["unindexed_staged_paths"] == ["fresh.py"]
        assert summary["partial_success"] is True
        assert summary["risk_level"] == "UNKNOWN"
        assert "index" in summary["verdict"].lower()
        if stage == "mixed":
            assert summary["indexed_risk_level"] in {"LOW", "MEDIUM", "HIGH", "CRITICAL"}
            text_result = invoke_cli(cli_runner, ["preflight", "--staged"], cwd=project, json_mode=False)
            assert text_result.exit_code == 0
            assert "Overall risk: UNKNOWN" in text_result.output
    elif stage == "symbol_free":
        assert summary["state"] == "no_staged_symbols"
        assert summary["risk_level"] == "UNKNOWN"
        assert "no indexed symbols" in summary["verdict"].lower()
    elif stage == "git_error":
        assert summary["state"] == "git_error"
        assert summary["git_error"]
        assert summary["risk_level"] == "UNKNOWN"
    elif stage == "clean":
        assert summary["state"] == "no_staged_changes"
        assert summary.get("git_error") is None
        assert summary["risk_level"] == "UNKNOWN"
    else:
        assert summary["staged_files"] == 1
        assert summary.get("unindexed_staged_files", 0) == 0
        assert summary["risk_level"] in {"LOW", "MEDIUM", "HIGH", "CRITICAL"}
