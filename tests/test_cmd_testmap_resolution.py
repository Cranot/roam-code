"""W1245 — Pattern-2 variant-D resolution disclosure on ``roam test-map``.

``cmd_testmap`` accepts a single symbol-or-path target. If the target
contains ``/`` or ``.`` and resolves as a file, the file branch is
taken (``file`` for exact paths, ``file_substring`` for a unique basename). Else
``find_symbol`` is called once and the matched tier is threaded into
``_test_map_symbol_json``. An unresolved target emits a structured
unresolved envelope rather than only ``found=False``.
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


class TestTestmapResolution:
    """W1245 — ``roam test-map <symbol-or-path>`` resolution disclosure."""

    def test_exact_match_emits_symbol_resolution(self, indexed_project, cli_runner, monkeypatch) -> None:
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["test-map", "create_user"], json_mode=True)
        assert result.exit_code == 0, result.output
        data = json.loads(getattr(result, "stdout", None) or result.output)
        summary = data["summary"]
        assert summary["resolution"] == "symbol"
        assert summary["partial_success"] is False
        assert data["resolution"] == "symbol"
        assert data["partial_success"] is False
        assert "[fuzzy resolution" not in summary["verdict"]

    def test_fuzzy_match_emits_fuzzy_resolution(self, indexed_project, cli_runner, monkeypatch) -> None:
        """``create_us`` matches ``create_user`` via the LIKE-fallback rung.

        Note: ``create_us`` contains no ``/`` or ``.``, so the symbol
        branch is taken directly (file-path branch only fires when the
        input looks like a path).
        """
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["test-map", "create_us"], json_mode=True)
        assert result.exit_code == 0, result.output
        data = json.loads(getattr(result, "stdout", None) or result.output)
        summary = data["summary"]
        assert summary["resolution"] == "fuzzy"
        assert summary["partial_success"] is True
        assert data["resolution"] == "fuzzy"
        assert data["partial_success"] is True
        assert "[fuzzy resolution" in summary["verdict"]

    def test_unresolved_emits_unresolved_envelope(self, indexed_project, cli_runner, monkeypatch) -> None:
        """Total miss exits non-zero with a structured unresolved envelope."""
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(
            cli_runner,
            ["test-map", "definitely_no_such_symbol_zzz"],
            json_mode=True,
        )
        # cmd_testmap raises SystemExit(1) on the not-found path; the
        # envelope is still emitted before the exit.
        assert result.exit_code != 0
        raw = getattr(result, "stdout", None) or result.output
        data = json.loads(raw)
        summary = data["summary"]
        assert summary["resolution"] == "unresolved"
        assert summary["partial_success"] is True
        assert data["resolution"] == "unresolved"
        assert data["partial_success"] is True


def test_file_verdict_counts_distinct_paths_in_text_and_json(project_factory, cli_runner, monkeypatch):
    root = project_factory(
        {
            "ledger.py": "def total(): return 10\n",
            "tests/test_ledger.py": "from ledger import total\ndef test_total(): assert total() == 10\n",
        }
    )
    monkeypatch.chdir(root)
    result = invoke_cli(cli_runner, ["test-map", "ledger.py"], json_mode=True)
    data = json.loads(result.stdout)
    assert data["test_callers"] == [x["path"] for x in data["test_importers"]] == ["tests/test_ledger.py"]
    summary = data["summary"]
    assert summary["test_files"] == 1
    # Like affected-tests, file-level evidence carries the conservative
    # non-symbol flag even when the path is exact.
    assert summary["resolution"] == "file" and summary["partial_success"]
    assert "1 test file" in summary["verdict"]
    text = invoke_cli(cli_runner, ["test-map", "ledger.py"])
    assert text.exit_code == 0
    assert text.stdout.splitlines()[0] == "VERDICT: " + summary["verdict"]
    assert "test_total" in text.stdout


def test_file_ambiguity_and_literal_basename(project_factory, cli_runner, monkeypatch):
    root = project_factory(
        {
            "a/posting.py": "def debit(): return 1\n",
            "b/posting.py": "def credit(): return 2\n",
            "a/demo_posting.py": "def preview(): return 3\n",
            "a/rate_x.py": "def vat(): return 4\n",
            "b/rateAx.py": "def gross(): return 5\n",
            "total.py": "def total(): return 6\n",
            "b/total.py": "def total(): return 7\n",
            **{f"pkg{i:02}/month.py": "def month(): return 8\n" for i in range(22)},
        }
    )
    monkeypatch.chdir(root)

    def lookup(path, expected_exit=0):
        result = invoke_cli(cli_runner, ["test-map", path], json_mode=True)
        assert result.exit_code == expected_exit, result.stdout
        return json.loads(result.stdout)

    data = lookup("posting.py")
    assert data["summary"]["state"] == "ambiguous"
    assert data["summary"]["partial_success"] and data["summary"]["candidate_count"] == 2
    assert data["candidates"] == ["a/posting.py", "b/posting.py"]
    assert "test_callers" not in data
    text = invoke_cli(cli_runner, ["test-map", "posting.py"])
    assert all(p in text.stdout for p in data["candidates"])
    exact = lookup("b\\posting.py")
    assert exact["path"] == "b/posting.py" and exact["resolution"] == "file"
    assert lookup("total.py")["path"] == "total.py"
    suffix = lookup("rate_x.py")
    assert suffix["path"] == "a/rate_x.py"
    assert suffix["resolution"] == "file_substring" and suffix["summary"]["partial_success"]
    assert lookup("missing/posting.py", expected_exit=1)["resolution"] == "unresolved"
    many = lookup("month.py")
    assert many["summary"]["candidate_count"] == 22
    assert many["summary"]["candidates_truncated"] is True
    assert many["candidates"] == [f"pkg{i:02}/month.py" for i in range(20)]
