"""Read-only probes must not create an empty ``.roam/`` directory (#139).

Opening a workspace (for example ``~/.ssh/`` in an editor harness) or
running a diagnostic before ``roam index`` must leave the tree untouched.
Only an explicit index build creates ``.roam/``.
"""

from __future__ import annotations

import json
import sqlite3

import click
import pytest


@pytest.fixture
def unindexed_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ROAM_DB_DIR", raising=False)
    return tmp_path


def test_open_db_readonly_missing_index_creates_no_roam_dir(unindexed_project):
    from roam.db.connection import open_db

    with pytest.raises(click.ClickException, match="unable to open database file"):
        with open_db(readonly=True, project_root=unindexed_project):
            pass

    assert not (unindexed_project / ".roam").exists()


def test_get_connection_readonly_missing_index_creates_no_db_dir(tmp_path, monkeypatch):
    from roam.db.connection import get_connection

    db_dir = tmp_path / "external-store"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ROAM_DB_DIR", str(db_dir))

    with pytest.raises(sqlite3.OperationalError, match="unable to open database file"):
        get_connection(readonly=True)

    assert not db_dir.exists()


def test_doctor_index_check_creates_no_roam_dir(unindexed_project):
    from roam.commands.cmd_doctor import _check_index_exists

    result = _check_index_exists()

    assert result["passed"] is False
    assert not (unindexed_project / ".roam").exists()


def _doctor_index_exists_check():
    """Run the real ``roam --json doctor`` CLI; return its Index exists check."""
    from click.testing import CliRunner

    from roam.cli import cli

    result = CliRunner().invoke(cli, ["--json", "doctor"])
    checks = json.loads(result.output)["checks"]
    return next(check for check in checks if check["name"] == "Index exists")


def test_doctor_db_dir_is_a_file_reports_conflict_not_missing_index(tmp_path, monkeypatch):
    """A file occupying the DB-dir path is an invalid override, not a
    missing index: ``roam init`` cannot fix it, so doctor must name the
    conflicting path instead of suggesting init."""
    from roam.commands.cmd_doctor import _check_index_exists

    monkeypatch.chdir(tmp_path)
    conflict = tmp_path / "not-a-directory"
    conflict.write_text("keep me", encoding="utf-8")
    monkeypatch.setenv("ROAM_DB_DIR", str(conflict))

    check = _doctor_index_exists_check()

    assert check["passed"] is False
    assert str(conflict) in check["detail"]
    assert "not a directory" in check["detail"]
    assert "roam init" not in check["detail"]
    assert _check_index_exists()["_db_path"] is None
    assert conflict.read_text(encoding="utf-8") == "keep me"
    assert not (tmp_path / ".roam").exists()


def test_doctor_missing_db_dir_still_reports_missing_index(tmp_path, monkeypatch):
    """Control: a merely absent DB dir is still a missing index (init is
    the right suggestion) and the probe must not create it."""
    monkeypatch.chdir(tmp_path)
    db_dir = tmp_path / "missing-store"
    monkeypatch.setenv("ROAM_DB_DIR", str(db_dir))

    check = _doctor_index_exists_check()

    assert check["passed"] is False
    assert "not found" in check["detail"]
    assert "roam init" in check["detail"]
    assert not db_dir.exists()
    assert not (tmp_path / ".roam").exists()


def test_config_display_creates_no_roam_dir(unindexed_project, capsys):
    from roam.commands.cmd_config import _emit_default_config_text

    _emit_default_config_text(unindexed_project)

    assert "Default DB path:" in capsys.readouterr().out
    assert not (unindexed_project / ".roam").exists()


def test_open_db_write_still_creates_roam_dir(unindexed_project):
    """Positive control: a write open (the index-build path) still creates it."""
    from roam.db.connection import open_db

    with open_db(project_root=unindexed_project) as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1

    assert (unindexed_project / ".roam" / "index.db").exists()
