"""Option-shaped refs/paths must not be parsed as git flags.

``roam laws check --diff-source pr --base-ref <value>`` interpolated the
value into ``git diff <value>...HEAD`` with no ``--end-of-options``, so a
value such as ``--output=<path>`` was parsed by git as a flag and created
(or truncated) ``<path>...HEAD`` instead of failing as an unknown
revision. Likewise ``get_blame_for_file`` passed the caller-supplied path
to ``git blame`` with no ``--`` separator, so a dash-leading path was
parsed as a blame option instead of a file.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from roam.index.git_stats import get_blame_for_file
from roam.laws.checker import get_diff_text_status


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "a@example.com")
    git("config", "user.name", "A")
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    (tmp_path / "--dash.txt").write_text("dashfile\n", encoding="utf-8")
    git("add", "--", "a.txt", "--dash.txt")
    git("commit", "-qm", "c1")
    (tmp_path / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    git("add", "a.txt")
    git("commit", "-qm", "c2")
    return tmp_path


def test_laws_option_shaped_base_ref_does_not_write_file(repo: Path, tmp_path: Path) -> None:
    sentinel = tmp_path / "sentinel"
    sentinel.write_text("keep me\n", encoding="utf-8")
    text, error = get_diff_text_status(
        repo_root=repo, diff_source="pr", base_ref=f"--output={sentinel}"
    )
    assert not Path(f"{sentinel}...HEAD").exists()
    assert sentinel.read_text(encoding="utf-8") == "keep me\n"
    assert text == ""
    assert error is not None


def test_laws_valid_base_ref_still_diffs(repo: Path) -> None:
    text, error = get_diff_text_status(repo_root=repo, diff_source="pr", base_ref="HEAD~1")
    assert error is None
    assert "+two" in text


def test_blame_dash_leading_path_is_a_file(repo: Path) -> None:
    entries = get_blame_for_file(repo, "--dash.txt")
    assert [e["line"] for e in entries] == ["dashfile"]


def test_blame_normal_path_still_works(repo: Path) -> None:
    entries = get_blame_for_file(repo, "a.txt")
    assert [e["line"] for e in entries] == ["one", "two"]
