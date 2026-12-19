"""W1245 — Pattern-2 variant-D resolution disclosure on ``roam guard``.

W1267 audit flagged ``guard`` NON-COMPLIANT: ``find_symbol(conn, name)``
walks the 3-tier resolver chain, but the envelope was silent on which
tier matched. ``guard`` is a sub-agent preflight bundle -- the agent
edits based on its risk score, callers, callees, tests, and layer
analysis. A degraded fuzzy-resolution silently landing on the wrong
symbol is exactly the silent-fallback anti-pattern the disclosure
exists to prevent.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


sys.path.insert(0, str(Path(__file__).parent))
from conftest import invoke_cli  # noqa: E402


@pytest.fixture
def cli_runner() -> CliRunner:
    return CliRunner()


class TestGuardResolution:
    """Resolution disclosure on ``roam guard <symbol>``."""

    def test_exact_match_emits_symbol_resolution(self, indexed_project, cli_runner, monkeypatch) -> None:
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["guard", "create_user"], json_mode=True)
        assert result.exit_code == 0, result.output
        data = json.loads(getattr(result, "stdout", None) or result.output)
        summary = data["summary"]
        assert summary["resolution"] == "symbol"
        assert summary["partial_success"] is False
        assert data["resolution"] == "symbol"
        assert data["partial_success"] is False
        assert "[fuzzy resolution]" not in summary["verdict"]

    def test_fuzzy_match_emits_fuzzy_resolution(self, indexed_project, cli_runner, monkeypatch) -> None:
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["guard", "create_us"], json_mode=True)
        assert result.exit_code == 0, result.output
        data = json.loads(getattr(result, "stdout", None) or result.output)
        summary = data["summary"]
        assert summary["resolution"] == "fuzzy"
        assert summary["partial_success"] is True
        assert data["resolution"] == "fuzzy"
        assert data["partial_success"] is True
        assert "[fuzzy resolution]" in summary["verdict"]

    def test_unresolved_input_exits_nonzero(self, indexed_project, cli_runner, monkeypatch) -> None:
        """``find_symbol`` miss routes through the pre-existing ``symbol_not_found``
        emitter; the disclosure shape lives on the success envelope, not the
        not-found path which already exits nonzero with explicit guidance.
        """
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["guard", "definitely_no_such_symbol_zzz"])
        assert result.exit_code != 0 or "not found" in result.output.lower()


@pytest.mark.parametrize("command", ["guard", "plan-refactor", "test-map", "context", "symbol", "impact"])
def test_scoped_duplicate_requires_a_qualified_target(cli_runner, project_factory, command):
    """A path narrows the lookup, but two classes can still own the same method."""
    path = "src/with space/handlers.py"
    project = project_factory(
        {
            path: "class Alpha:\n    def send(self): pass\nclass Beta:\n    def send(self): pass\n",
            "other/handlers.py": "def send(): pass\n",
        }
    )
    target = f"{path}:send"
    result = invoke_cli(cli_runner, [command, target], cwd=project, json_mode=True)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    summary = data["summary"]
    assert summary["resolution"] == data["resolution"] == "unresolved"
    assert summary["partial_success"] is data["partial_success"] is True
    assert summary["state"] == "ambiguous"
    assert summary["candidate_count"] == 2 and summary["candidates_truncated"] is False
    assert "Ambiguous" in summary["verdict"]
    assert not ({"risk_score", "plan", "test_files", "direct_dependents"} & data.keys())
    assert data["candidates"] == [
        {"symbol": f"{path}:Alpha.send", "line": 2},
        {"symbol": f"{path}:Beta.send", "line": 4},
    ]
    text = invoke_cli(cli_runner, [command, target], cwd=project)
    assert text.exit_code == 0 and "Ambiguous" in text.output
    for candidate in data["candidates"]:
        assert candidate["symbol"] in text.output
        retry = invoke_cli(cli_runner, [command, candidate["symbol"]], cwd=project, json_mode=True)
        assert retry.exit_code == 0, retry.output
        resolved = json.loads(retry.stdout)
        assert resolved["summary"]["resolution"] == "symbol"
        assert resolved["summary"]["partial_success"] is False
