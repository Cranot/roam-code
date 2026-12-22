"""Option-shaped commit ranges must not be parsed as git flags.

``git diff --output=<path>`` writes the diff to <path>, truncating whatever
was there. The pr-risk / pr-prep / pr-analyze / delete-check helpers passed
the user-supplied range (CLI argument / MCP parameter) straight to
``git diff`` without ``--end-of-options``, so a range of
``--output=<path>`` overwrote that file instead of failing as an unknown
revision.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    git("add", "a.txt")
    git("commit", "-qm", "first")
    (tmp_path / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    git("add", "a.txt")
    git("commit", "-qm", "second")
    return tmp_path


def _sentinel(repo: Path, name: str) -> Path:
    path = repo / name
    path.write_text("sentinel\n", encoding="utf-8")
    return path


def test_pr_risk_range_is_not_a_git_option(repo: Path) -> None:
    from roam.commands.cmd_pr_risk import _get_all_file_stats

    sentinel = _sentinel(repo, "victim-pr-risk.txt")
    assert _get_all_file_stats(repo, commit_range=f"--output={sentinel}") == {}
    assert sentinel.read_text(encoding="utf-8") == "sentinel\n"
    # Valid ranges still work.
    assert _get_all_file_stats(repo, commit_range="HEAD~1..HEAD")["a.txt"] == (1, 0)


def test_pr_prep_range_is_not_a_git_option(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from roam.commands.cmd_pr_prep import _git_diff_text

    monkeypatch.chdir(repo)
    sentinel = _sentinel(repo, "victim-pr-prep.txt")
    assert _git_diff_text(f"--output={sentinel}") == ""
    assert sentinel.read_text(encoding="utf-8") == "sentinel\n"
    assert "a.txt" in _git_diff_text("HEAD~1..HEAD")


def test_pr_analyze_range_is_not_a_git_option(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from roam.commands.cmd_pr_analyze import _acquire_diff

    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    sentinel = _sentinel(repo, "victim-pr-analyze.txt")
    assert _acquire_diff(None, f"--output={sentinel}", False) == ""
    assert sentinel.read_text(encoding="utf-8") == "sentinel\n"
    assert "a.txt" in _acquire_diff(None, "HEAD~1..HEAD", False)


def test_delete_check_range_is_not_a_git_option(repo: Path) -> None:
    from roam.commands.cmd_delete_check import _git_diff

    sentinel = _sentinel(repo, "victim-delete-check.txt")
    diff, error = _git_diff(repo, "range", "main", f"--output={sentinel}")
    assert diff == "" and error is not None
    assert sentinel.read_text(encoding="utf-8") == "sentinel\n"

    # The base ref is interpolated into "<base>...HEAD"; an option-shaped
    # base must not turn into --output either.
    base_sentinel = _sentinel(repo, "victim-delete-base.txt")
    diff, error = _git_diff(repo, "pr", f"--output={base_sentinel}", None)
    assert diff == "" and error is not None
    assert base_sentinel.read_text(encoding="utf-8") == "sentinel\n"
    assert not Path(f"{base_sentinel}...HEAD").exists()

    diff, error = _git_diff(repo, "range", "main", "HEAD~1..HEAD")
    assert error is None and "a.txt" in diff
