"""A fresh index must leave ``symbol_fts`` in sync with ``symbols``.

Two paths left a first index with symbols committed but ``symbol_fts`` empty,
so ``roam doctor`` reported 100% of symbols unreachable by lexical search
until ``roam index --force``:

* ``ROAM_QUERY_TIMEOUT_S`` armed ONE deadline when the connection opened.
  The indexer runs every phase on one connection, so once a large repo's
  indexing outlived the budget, every later heavy statement was interrupted
  — phase 7 (search indexes) included — and the failure was swallowed.
  The budget now applies per statement, and the indexer's own connection is
  exempt: a query budget exists to protect interactive reads, not to abort
  the build that produces the index.
* An automatic index killed mid-build (an agent tool timeout) leaves phase-1
  symbols committed and no FTS rows. Doctor compared the two and reported an
  FTS desync instead of the interrupted build that actually happened.
"""

from __future__ import annotations

import sqlite3
import time

import pytest

from tests.conftest import git_init, index_in_process

_MODERATE_QUERY = (
    "WITH RECURSIVE r(n) AS (SELECT 0 UNION ALL SELECT n + 1 FROM r WHERE n < 5000) SELECT COUNT(*) FROM r"
)


def test_query_timeout_budget_applies_per_statement(monkeypatch, tmp_path):
    """A connection older than the budget still runs a fast statement."""
    from roam.db.connection import get_connection

    db_path = tmp_path / "x.db"
    sqlite3.connect(str(db_path)).close()
    monkeypatch.setenv("ROAM_QUERY_TIMEOUT_S", "0.2")
    conn = get_connection(db_path, readonly=False)
    try:
        time.sleep(0.4)
        assert conn.execute(_MODERATE_QUERY).fetchone()[0] == 5001
    finally:
        conn.close()


def _js_project(root, files: int = 12, functions: int = 25):
    src = root / "src"
    src.mkdir(parents=True)
    for i in range(files):
        body = "\n".join(
            f"export function handler{i}_{j}(value) {{\n  return helper{i}_{j}(value) + {j};\n}}\n"
            f"function helper{i}_{j}(value) {{\n  return value * {j};\n}}\n"
            for j in range(functions)
        )
        (src / f"module{i}.js").write_text(body, encoding="utf-8")
    git_init(root)
    return root


def _fts_state(root):
    from roam.search.index_embeddings import fts_sync_state

    conn = sqlite3.connect(str(root / ".roam" / "index.db"))
    try:
        return fts_sync_state(conn)
    finally:
        conn.close()


def test_fresh_index_fts_in_sync_when_indexing_outlives_query_budget(monkeypatch, tmp_path):
    """Indexing that takes longer than ROAM_QUERY_TIMEOUT_S still builds FTS."""
    from roam.index.indexer import Indexer

    root = _js_project(tmp_path / "proj")
    original = Indexer._compute_health_and_load

    def slow_health(self, conn, G):
        time.sleep(0.6)  # the build outlives the 0.3s query budget
        return original(self, conn, G)

    monkeypatch.setattr(Indexer, "_compute_health_and_load", slow_health)
    monkeypatch.setenv("ROAM_QUERY_TIMEOUT_S", "0.3")
    output, code = index_in_process(root)
    assert code == 0, output

    state = _fts_state(root)
    assert state["verified"], state
    assert state["symbols"] > 0
    assert state["in_sync"], state


def test_search_index_failure_is_recorded_in_step_status(monkeypatch, tmp_path):
    """A failed phase 7 is a recorded step failure, not a silent pass."""
    import roam.search.index_embeddings as index_embeddings
    from roam.index.indexer import Indexer

    root = _js_project(tmp_path / "proj", files=1, functions=2)

    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(index_embeddings, "build_fts_index", boom)
    indexer = Indexer(root)
    conn = sqlite3.connect(":memory:")
    try:
        indexer._build_search_indexes(conn)
    finally:
        conn.close()
    status = (getattr(indexer, "_step_status", None) or {}).get("search_indexes")
    assert status is not None and str(status.get("status", status)).startswith("failed"), status


@pytest.fixture
def indexed_js_project(tmp_path, monkeypatch):
    monkeypatch.delenv("ROAM_QUERY_TIMEOUT_S", raising=False)
    root = _js_project(tmp_path / "proj", files=2, functions=3)
    output, code = index_in_process(root)
    assert code == 0, output
    monkeypatch.chdir(root)
    return root


def test_doctor_passes_fts_check_on_fresh_index(indexed_js_project):
    from roam.commands.cmd_doctor import _check_search_index_sync

    result = _check_search_index_sync(str(indexed_js_project / ".roam" / "index.db"))
    assert result["passed"], result


def test_doctor_reports_interrupted_build_not_fts_desync(indexed_js_project):
    """Symbols committed, FTS never built, build marked in progress by a dead owner."""
    from roam.commands.cmd_doctor import _check_search_index_sync
    from roam.db.connection import get_index_state_path

    db_path = indexed_js_project / ".roam" / "index.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("DELETE FROM symbol_fts")
    conn.commit()
    conn.close()
    # A legacy in-progress marker whose PID cannot be running.
    get_index_state_path(indexed_js_project).write_text("in_progress:999999999", encoding="utf-8")

    result = _check_search_index_sync(str(db_path))
    assert not result["passed"], result
    assert "interrupted" in result["detail"], result
    assert "out of sync" not in result["detail"], result
