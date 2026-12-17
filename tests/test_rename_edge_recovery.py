"""Regression tests for the rename-no-recovery silent-edge-loss bug.

ROADMAP S2. The incremental indexer used to gate affected-neighbor
re-extraction on ``if not force and modified and changed_file_ids``
(indexer.py around line 1618). The ``and modified`` clause caused the
entire recovery path to be skipped on a *pure* rename, where
``get_changed_files`` returns ``added=[new], removed=[old], modified=[]``.

Failure mode: the old symbol rows are CASCADE-deleted with the old file
row, which deletes every edge that targeted them. The new symbol rows
are created from the new file, but their callers (in unchanged files)
are never re-extracted, so no new edges are written. ``roam impact
<renamed_symbol>`` then silently under-reports callers.

The fix drops the ``and modified`` clause. These tests lock the
invariant: a pure rename recovers valid cross-file calls from unchanged
files, and drops calls whose imports no longer resolve.

Existing test ``tests/test_index.py::test_rename_preserves_xfile_edges``
already covers the case where lib.py is *also* modified, which made
``modified`` non-empty and sidestepped the bug. The tests here exercise
the strictly-pure-rename path that the existing test cannot reach.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from conftest import git_commit, git_init, index_in_process


def _open_db_for(proj):
    from roam.db.connection import open_db

    return open_db(readonly=True, project_root=proj)


def _edge_count(proj) -> int:
    with _open_db_for(proj) as conn:
        return conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]


def _calls_into(proj, symbol_name: str) -> list[tuple[str, str, str]]:
    """Keep actual calls distinct from imports and same-named definitions."""
    with _open_db_for(proj) as conn:
        rows = conn.execute(
            """
            SELECT
              src.path AS source_path,
              s_src.name AS caller,
              tgt.path AS target_path
            FROM edges e
            JOIN symbols s_tgt ON e.target_id = s_tgt.id
            JOIN symbols s_src ON e.source_id = s_src.id
            JOIN files src ON s_src.file_id = src.id
            JOIN files tgt ON s_tgt.file_id = tgt.id
            WHERE e.kind = 'call' AND s_tgt.name = ?
            """,
            (symbol_name,),
        ).fetchall()
        return [(r["source_path"], r["caller"], r["target_path"]) for r in rows]


@pytest.fixture
def caller_callee_project(tmp_path):
    """Two-file project: ``a.py`` defines ``foo``; ``b.py`` calls it."""
    proj = tmp_path / "rename_recovery_proj"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")
    (proj / "a.py").write_text("def foo():\n    return 1\n")
    (proj / "b.py").write_text("from a import foo\n\ndef caller():\n    return foo()\n")
    git_init(proj)
    return proj


def _rename_module(proj, new_path):
    destination = proj / new_path
    destination.parent.mkdir(exist_ok=True)
    (proj / "a.py").rename(destination)
    git_commit(proj, f"pure rename a.py -> {new_path}")


def test_pure_rename_target_only_preserves_callers(caller_callee_project):
    """Moving a module into a package keeps ``from a import foo`` valid without editing b.py."""
    proj = caller_callee_project
    output, status = index_in_process(proj)
    assert status == 0, output
    assert _calls_into(proj, "foo") == [("b.py", "caller", "a.py")]

    _rename_module(proj, "a/__init__.py")
    for args in ((), ("--force",)):
        output, status = index_in_process(proj, *args)
        assert status == 0, output
        assert _calls_into(proj, "foo") == [("b.py", "caller", "a/__init__.py")], args


def test_pure_rename_broken_import_does_not_invent_a_caller(caller_callee_project):
    """Without module a, b.py's import cannot refer to c.py solely by matching foo."""
    proj = caller_callee_project
    output, status = index_in_process(proj)
    assert status == 0, output
    assert _calls_into(proj, "foo") == [("b.py", "caller", "a.py")]

    _rename_module(proj, "c.py")
    for args in ((), ("--force",)):
        output, status = index_in_process(proj, *args)
        assert status == 0, output
        with _open_db_for(proj) as db:
            assert db.execute(
                "SELECT 1 FROM symbols s JOIN files f ON f.id=s.file_id WHERE f.path='c.py' AND s.name='foo'"
            ).fetchone()
        assert _calls_into(proj, "foo") == [], args


def test_incremental_pure_rename_matches_force_edge_count(caller_callee_project):
    """Control: incremental pure-rename edge count equals --force edge count.

    The single most actionable invariant. If the affected-neighbor path
    short-circuits, the incremental edge count will be strictly less
    than the --force count over the same final tree.
    """
    proj = caller_callee_project

    out1, rc1 = index_in_process(proj)
    assert rc1 == 0, f"initial index failed: {out1}"

    _rename_module(proj, "a/__init__.py")

    out2, rc2 = index_in_process(proj)
    assert rc2 == 0, f"incremental rename index failed: {out2}"
    edges_incremental = _edge_count(proj)

    # Force reindex of the same final state — ground truth.
    out3, rc3 = index_in_process(proj, "--force")
    assert rc3 == 0, f"force reindex failed: {out3}"
    edges_force = _edge_count(proj)

    assert edges_incremental == edges_force > 0, (
        f"Incremental pure-rename produced {edges_incremental} edges, "
        f"--force produced {edges_force} over the identical file tree. "
        f"Affected-neighbor recovery is being skipped — the indexer's "
        f"rename-recovery gate must run whenever changed_file_ids is "
        f"non-empty, not only when modified is non-empty."
    )


def test_pure_rename_invokes_neighbor_recovery_branch(caller_callee_project, monkeypatch):
    """The neighbor re-extraction branch must actually fire on pure rename.

    Spies the ``_re_extract_affected`` method itself, which is the branch
    that previously had the buggy ``and modified`` gate. The earlier
    ``_find_affected_neighbor_files`` call happens regardless and so is
    not a reliable signal that the gate fired.
    """
    from roam.index.indexer import Indexer

    proj = caller_callee_project

    out1, rc1 = index_in_process(proj)
    assert rc1 == 0, f"initial index failed: {out1}"

    _rename_module(proj, "a/__init__.py")

    original = Indexer._re_extract_affected
    calls: list[int] = []

    def spy(self, conn, affected_file_ids, get_extractor, all_references, verbose):
        calls.append(len(affected_file_ids))
        return original(self, conn, affected_file_ids, get_extractor, all_references, verbose)

    monkeypatch.setattr(Indexer, "_re_extract_affected", spy)

    out2, rc2 = index_in_process(proj)
    assert rc2 == 0, f"incremental rename index failed: {out2}"

    assert calls, (
        "_re_extract_affected was NEVER called during incremental indexing "
        "after a pure rename (modified=[], removed=[old], added=[new]). "
        "This is the rename-no-recovery bug — the gate at indexer.py around "
        "line 1618 used `if not force and modified and affected_file_ids`, "
        "and modified=[] short-circuited the recovery path."
    )
    assert any(n > 0 for n in calls), (
        f"_re_extract_affected was called but always with an empty "
        f"affected_file_ids set: {calls}. The neighbor-detection logic is "
        f"not finding b.py as an affected caller of the renamed symbol."
    )
