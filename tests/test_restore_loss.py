"""Tests for the world-model restore-loss detector."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from conftest import assert_json_envelope, invoke_cli, parse_json_output


def _classify(proj, symbol):
    from roam.db.connection import open_db
    from roam.world_model.restore_loss import classify_restore_loss

    with open_db(readonly=True) as conn:
        return classify_restore_loss(conn, symbol_name=symbol)


def test_restore_loss_inserts_do_not_include_select_sources(project_factory, cli_runner):
    """Reading a wiped table never restores it, even in an INSERT ... SELECT."""
    proj = project_factory(
        {
            "rebuild.py": (
                "def rebuild(conn):\n"
                '    conn.execute("DELETE FROM cache")\n'
                '    conn.execute("DELETE FROM files")\n'
                '    conn.execute("DELETE FROM existing " "WHERE id=1")\n'
                '    conn.execute("INSERT OR REPLACE INTO [cache] SELECT * FROM files")\n'
                '    conn.execute("INSERT INTO audit SELECT id FROM files")\n'
            )
        }
    )
    result = invoke_cli(cli_runner, ["verify", "--checks", "restore_loss", "rebuild.py"], cwd=proj, json_mode=True)
    data = parse_json_output(result, "verify")
    assert data["summary"]["checks_run"] == ["restore_loss"]
    (violation,) = data["categories"]["restore_loss"]["violations"]
    assert violation["deleted_tables"] == ["cache", "files"]
    assert violation["inserted_tables"] == ["audit", "cache"]
    assert violation["lost_tables"] == ["files"]


def test_restore_loss_sqlite_conflict_targets_and_comments():
    from roam.world_model.restore_loss import _restore_targets

    sql = """
        DELETE FROM archive.first;
        DELETE FROM archive.second WHERE id = 1;
        INSERT OR IGNORE INTO "Archive".[First] (id) SELECT id FROM incoming;
        REPLACE INTO logs VALUES ('text; DELETE FROM phantom; INSERT INTO other');
        -- DELETE FROM ignored;
        /* INSERT INTO no_match SELECT * FROM files; */
        DELETE FROM limited LIMIT 1;
    """
    deletes, inserts = _restore_targets([sql])
    assert inserts == {"archive.first", "logs"}
    assert deletes == {"archive.first"}


def test_restore_loss_rejects_unrelated_or_conditional_delete_lists(project_factory, monkeypatch):
    proj = project_factory(
        {
            "rebuild.py": (
                "def rebuild(conn):\n"
                "    DELETE_TABLES = ['orders', 'details']\n"
                "    for table in DELETE_TABLES:\n"
                '        conn.execute(f"DELETE FROM {table} WHERE id=1")\n'
                '    conn.execute("INSERT INTO detail_log VALUES (1)")\n'
                "def report(conn):\n"
                "    DELETE_ORDER = ['files', 'edges']\n"
                "    for table in DELETE_ORDER:\n"
                "        print(table)\n"
                '    conn.execute("INSERT INTO log VALUES (1)")\n'
            ),
        }
    )
    monkeypatch.chdir(proj)
    assert _classify(proj, "rebuild") == []
    assert _classify(proj, "report") == []


def test_restore_loss_flags_missing_reinsert(project_factory, monkeypatch):
    """Unconditional deletes of t1/t2/t3 with reinserts of t1/t2 -> flag t3."""
    proj = project_factory(
        {
            "src/restore.py": (
                "def restore_subset(conn, rows1, rows2):\n"
                '    conn.execute("DELETE FROM t1")\n'
                '    conn.execute("DELETE FROM t2")\n'
                '    conn.execute("DELETE FROM t3")\n'
                '    conn.execute("INSERT INTO t1 VALUES (?)", rows1)\n'
                '    conn.execute("INSERT INTO t2 VALUES (?)", rows2)\n'
            ),
        }
    )
    monkeypatch.chdir(proj)

    findings = _classify(proj, "restore_subset")

    assert findings, "Expected a restore-loss finding"
    finding = findings[0]
    assert finding.kind == "silent_data_loss"
    assert finding.lost_tables == ["t3"], f"Expected only t3 lost, got {finding.lost_tables}"
    assert finding.deleted_tables == ["t1", "t2", "t3"]
    assert finding.inserted_tables == ["t1", "t2"]


def test_restore_loss_silent_when_sets_match(project_factory, monkeypatch):
    """Deleting and re-inserting the same tables is clean."""
    proj = project_factory(
        {
            "src/restore.py": (
                "def restore_all(conn, rows1, rows2, rows3):\n"
                '    conn.execute("DELETE FROM t1")\n'
                '    conn.execute("DELETE FROM t2")\n'
                '    conn.execute("DELETE FROM t3")\n'
                '    conn.execute("INSERT INTO t1 VALUES (?)", rows1)\n'
                '    conn.execute("INSERT INTO t2 VALUES (?)", rows2)\n'
                '    conn.execute("INSERT INTO t3 VALUES (?)", rows3)\n'
            ),
        }
    )
    monkeypatch.chdir(proj)

    findings = _classify(proj, "restore_all")

    assert findings == [], f"Expected no finding, got {findings}"


def test_restore_loss_delete_only_is_not_a_finding(project_factory, monkeypatch):
    """A delete-only function is a normal delete, not a restore-loss shape."""
    proj = project_factory(
        {
            "src/cleanup.py": (
                'def drop_tables(conn):\n    conn.execute("DELETE FROM t1")\n    conn.execute("DELETE FROM t2")\n'
            ),
        }
    )
    monkeypatch.chdir(proj)

    findings = _classify(proj, "drop_tables")

    assert findings == [], f"Expected no finding for delete-only function, got {findings}"


def test_restore_loss_conditional_delete_is_not_a_finding(project_factory, monkeypatch):
    """Conditional deletes are ignored because they are not unconditional wipes."""
    proj = project_factory(
        {
            "src/cleanup.py": (
                "def prune(conn, cutoff):\n"
                '    conn.execute("DELETE FROM t1 WHERE updated_at < ?", (cutoff,))\n'
                '    conn.execute("INSERT INTO t1 VALUES (?)", (cutoff,))\n'
            ),
        }
    )
    monkeypatch.chdir(proj)

    findings = _classify(proj, "prune")

    assert findings == [], f"Expected no finding for conditional delete, got {findings}"


def test_restore_loss_detects_explicit_delete_order_loop(project_factory, monkeypatch):
    """A literal DELETE_ORDER list consumed in a loop should still flag missing tables."""
    proj = project_factory(
        {
            "src/restore.py": (
                "def restore_from_backup(conn, rows1, rows2):\n"
                "    DELETE_ORDER = ['t1', 't2', 't3']\n"
                "    for table in DELETE_ORDER:\n"
                '        conn.execute(f"DELETE FROM {table}")\n'
                '    conn.execute("INSERT INTO t1 VALUES (?)", rows1)\n'
                '    conn.execute("INSERT INTO t2 VALUES (?)", rows2)\n'
            ),
        }
    )
    monkeypatch.chdir(proj)

    findings = _classify(proj, "restore_from_backup")

    assert findings, "Expected a restore-loss finding from delete-order loop"
    assert findings[0].lost_tables == ["t3"], f"Expected only t3 lost, got {findings[0].lost_tables}"


def test_restore_loss_is_reachable_through_verify(project_factory, cli_runner, monkeypatch):
    """``verify --checks restore_loss`` surfaces a silent data-loss finding."""
    proj = project_factory(
        {
            "src/restore.py": (
                "def restore_subset(conn, rows1, rows2):\n"
                "    DELETE_ORDER = ['t1', 't2', 't3']\n"
                "    for table in DELETE_ORDER:\n"
                '        conn.execute(f"DELETE FROM {table}")\n'
                '    conn.execute("INSERT INTO t1 VALUES (?)", rows1)\n'
                '    conn.execute("INSERT INTO t2 VALUES (?)", rows2)\n'
            ),
        }
    )
    monkeypatch.chdir(proj)

    result = invoke_cli(cli_runner, ["verify", "--checks", "restore_loss", "src/restore.py"], cwd=proj, json_mode=True)
    data = parse_json_output(result, "verify")
    assert_json_envelope(data, "verify")
    assert data["summary"]["checks_run"] == ["restore_loss"]
    violations = data["categories"]["restore_loss"]["violations"]
    assert len(violations) == 1
    violation = violations[0]
    assert violation["symbol"] == "restore_subset"
    assert violation["lost_tables"] == ["t3"]
    assert violation["file"] == "src/restore.py"


def test_restore_loss_verify_passes_when_tables_are_reinserted(project_factory, cli_runner, monkeypatch):
    """``verify --checks restore_loss`` stays clean when delete and insert sets match."""
    proj = project_factory(
        {
            "src/restore.py": (
                "def restore_all(conn, rows1, rows2, rows3):\n"
                "    DELETE_ORDER = ['t1', 't2', 't3']\n"
                "    for table in DELETE_ORDER:\n"
                '        conn.execute(f"DELETE FROM {table}")\n'
                '    conn.execute("INSERT INTO t1 VALUES (?)", rows1)\n'
                '    conn.execute("INSERT INTO t2 VALUES (?)", rows2)\n'
                '    conn.execute("INSERT INTO t3 VALUES (?)", rows3)\n'
            ),
        }
    )
    monkeypatch.chdir(proj)

    result = invoke_cli(cli_runner, ["verify", "--checks", "restore_loss", "src/restore.py"], cwd=proj, json_mode=True)
    data = parse_json_output(result, "verify")
    assert_json_envelope(data, "verify")
    assert data["categories"]["restore_loss"]["violations"] == []
    assert data["summary"]["violation_count"] == 0
