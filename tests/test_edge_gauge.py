"""Precision/recall floors for resolved edges on a ground-truth JS/TS fixture.

``tests/fixtures/edge_gauge`` is a synthetic ESM + TypeScript + CommonJS
project whose dependency facts are known by construction: static, dynamic and
re-exported imports; default, named, aliased and namespace bindings;
same-named methods (``get`` / ``log`` / ``compare``) on unrelated classes and
modules plus a Python file with the same names; a module imported only by
tests; and a test file that only mentions a function's name in a string.

The gauge (``roam.testing.edge_gauge``) indexes a copy and scores file-import
edges, call edges, ``roam uses`` and ``roam test-map`` direct tests. Before
import-bound resolution the fixture measured file imports P=0.615 R=0.500,
calls P=0.542 R=0.591, uses P=0.739 R=0.773, test-map P=1.0 R=0.0 — calls
bound by bare name to whichever same-named symbol won the global tie-break
(``console.warn`` -> a repo ``warn``, ``server.listen`` -> a Python
``listen``). A floor drop means edges are being fabricated or lost again.
"""

from __future__ import annotations

import pytest

from roam.testing.edge_gauge import format_report, measure

# Floors are the values the resolver reaches on the fixture; raise them when
# resolution improves, never lower them to make a regression pass.
FLOORS = {
    "file_imports": {"precision": 1.0, "recall": 1.0},
    "calls": {"precision": 1.0, "recall": 1.0},
    "uses": {"precision": 1.0, "recall": 1.0},
    "test_map_direct": {"precision": 1.0, "recall": 1.0},
}


@pytest.fixture(scope="module")
def gauge(tmp_path_factory):
    workdir = tmp_path_factory.mktemp("edge_gauge")
    ambient_db_dir = workdir / "ambient-index"
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("ROAM_DB_DIR", str(ambient_db_dir))
        result = measure(workdir=workdir)
    assert not ambient_db_dir.exists()
    return result


@pytest.mark.parametrize("kind", sorted(FLOORS))
def test_edge_gauge_floor(gauge, kind):
    row = gauge[kind]
    floor = FLOORS[kind]
    detail = (
        f"\n{format_report(gauge)}\nfalse positives: {row['false_positives']}"
        f"\nfalse negatives: {row['false_negatives']}"
    )
    assert row["precision"] >= floor["precision"], f"{kind} precision below floor{detail}"
    assert row["recall"] >= floor["recall"], f"{kind} recall below floor{detail}"


def test_python_decoys_never_receive_js_edges(gauge):
    """A JavaScript call may never resolve into the same-named Python decoys."""
    leaked = [fp for fp in gauge["calls"]["false_positives"] if "py/helpers.py" in fp]
    assert not leaked, leaked


@pytest.mark.parametrize("ambient", [None, "original-index"])
def test_failed_measurement_restores_only_its_index_override(tmp_path, monkeypatch, ambient):
    import os

    from roam.testing import edge_gauge

    if ambient is None:
        monkeypatch.delenv("ROAM_DB_DIR", raising=False)
    else:
        monkeypatch.setenv("ROAM_DB_DIR", ambient)
    monkeypatch.delenv("GAUGE_TEST_MARKER", raising=False)

    def fail_index(args, cwd):
        assert os.environ["ROAM_DB_DIR"] == str(tmp_path.resolve() / "index")
        monkeypatch.setenv("GAUGE_TEST_MARKER", "changed-by-caller")
        return "intentional failure", 1

    monkeypatch.setattr(edge_gauge, "_git_init", lambda path: None)
    monkeypatch.setattr(edge_gauge, "_invoke", fail_index)
    with pytest.raises(RuntimeError, match="intentional failure"):
        measure(workdir=tmp_path)
    assert os.environ.get("ROAM_DB_DIR") == ambient
    marker = os.environ.get("GAUGE_TEST_MARKER")
    assert marker == "changed-by-caller"
