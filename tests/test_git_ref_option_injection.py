"""A git ref/range argument must never be parsed as a git option.

``git log --output=<path>`` (likewise ``git diff``/``git show``) writes its
output to that path, truncating whatever was there. Ref arguments reach
these helpers from CLI options and MCP parameters, so an option-shaped
value such as ``--output=/tmp/x`` must be treated as a (nonexistent)
revision, not as a flag. ``--end-of-options`` is the guard the shared
changed-files helper already uses.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "a@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "a"], cwd=tmp_path, check=True)
    (tmp_path / "f.txt").write_text("hi\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path, check=True)
    (tmp_path / "f.txt").write_text("hi\nbye\n")
    return tmp_path


def test_postmortem_range_is_not_a_git_option(repo: Path, tmp_path: Path) -> None:
    from roam.commands.cmd_postmortem import _git_log_in_range

    target = tmp_path / "outside.txt"
    target.write_text("keep\n")
    with pytest.raises(RuntimeError):
        _git_log_in_range(f"--output={target}", root=repo)
    assert target.read_text() == "keep\n"
    # A real range still works.
    assert [c["subject"] for c in _git_log_in_range("HEAD", root=repo)] == ["init"]


def test_changelog_since_is_not_a_git_option(repo: Path, tmp_path: Path) -> None:
    from roam.commands.cmd_changelog import _commits_since

    target = tmp_path / "outside"
    written = Path(f"{target}..HEAD")
    written.write_text("keep\n")
    assert _commits_since(f"--output={target}..HEAD", root=repo) == []
    assert written.read_text() == "keep\n"
    assert [subject for _sha, subject in _commits_since("HEAD", root=repo)] == ["init"]


def test_compile_cache_diff_ref_is_not_a_git_option(repo: Path, tmp_path: Path) -> None:
    from roam.commands.cmd_compile_cache import _changed_files_since

    target = tmp_path / "outside"
    written = Path(f"{target}..HEAD")
    written.write_text("keep\n")
    with pytest.raises(RuntimeError):
        _changed_files_since(str(repo), f"--output={target}")
    assert written.read_text() == "keep\n"
    subprocess.run(["git", "add", "f.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "second"], cwd=repo, check=True)
    assert _changed_files_since(str(repo), "HEAD~1") == {"f.txt"}


def test_mode_only_ref_is_not_a_git_option(repo: Path, tmp_path: Path) -> None:
    from roam.commands.changed_files import git_mode_only_files

    target = tmp_path / "outside.txt"
    target.write_text("keep\n")
    assert git_mode_only_files(repo, f"--output={target}") == set()
    assert target.read_text() == "keep\n"
