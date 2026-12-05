"""Package scope boundaries can change without changing an indexed source file."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from tests.conftest import index_in_process


def manifest(name, entry):
    return json.dumps({"name": name, "exports": entry})


def has_range_edge(project):
    with closing(sqlite3.connect(project / ".roam/index.db")) as db:
        return bool(
            db.execute(
                "SELECT 1 FROM edges e JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id "
                "WHERE e.kind='call' AND s.qualified_name='use' AND t.qualified_name='Base.range'"
            ).fetchone()
        )


def make_project(project_factory, initial_nested=False):
    files = {
        ".gitignore": ".roam/\nclient/package.json\n",
        "package.json": manifest("@scope/demo", "./src/base.js"),
        "src/base.js": "export class Base { range() { return 1 } }\n",
        "client/usage.js": "import {Base} from '@scope/demo';\n"
        "class Child extends Base {}\nexport function use() { return new Child().range() }\n",
        "other/untouched.js": "export const unrelated = 1;\n",
    }
    inner = manifest("@scope/inner", "./entry.js")
    if initial_nested:
        files["client/package.json"] = inner
    return project_factory(files)


@pytest.mark.parametrize("initial_nested", [False, True])
def test_ignored_package_boundary_addition_and_removal(project_factory, initial_nested):
    project = make_project(project_factory, initial_nested)
    assert has_range_edge(project) is (not initial_nested)
    nested = project / "client/package.json"
    if initial_nested:
        nested.unlink()
    else:
        nested.write_text(manifest("@scope/inner", "./entry.js"), encoding="utf-8")
    out, rc = index_in_process(project)
    assert rc == 0, out
    assert has_range_edge(project) is initial_nested
    assert "0 added, 1 modified, 0 removed" in out, out

    out, rc = index_in_process(project)
    assert rc == 0 and "Index is up to date" in out, out


def test_edges_and_completed_manifest_use_the_same_package_snapshot(project_factory, monkeypatch):
    from roam.index.indexer import Indexer

    project = make_project(project_factory)
    nested = project / "client/package.json"
    nested.write_text(manifest("@scope/inner", "./entry.js"), encoding="utf-8")
    resolve_edges = Indexer._resolve_and_store_edges

    def remove_boundary_after_discovery(indexer, *args, **kwargs):
        nested.unlink()
        return resolve_edges(indexer, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Indexer, "_resolve_and_store_edges", remove_boundary_after_discovery)
        out, rc = index_in_process(project)
        assert rc == 0, out
    assert not has_range_edge(project)
    out, rc = index_in_process(project)
    assert rc == 0 and has_range_edge(project), out


def test_failed_build_preserves_the_previous_package_snapshot(project_factory):
    project = make_project(project_factory)

    def latest():
        with closing(sqlite3.connect(project / ".roam/index.db")) as db:
            return db.execute("SELECT id, notes FROM index_manifest ORDER BY id DESC LIMIT 1").fetchone()

    previous = latest()
    assert json.loads(previous[1])["js_package_scopes"]["client"] == ["@scope/demo", "src/base.js"]
    (project / "client/package.json").write_text(manifest("@scope/inner", "./entry.js"), encoding="utf-8")

    # A failed writer must exit before the ordinary CLI can reclaim its lifecycle lock.
    writer = """
from roam.index.indexer import Indexer

def interrupt(*args, **kwargs):
    raise RuntimeError("interrupted package scope regression")

Indexer._resolve_and_store_edges = interrupt
Indexer().run(quiet=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", writer],
        cwd=project,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0 and "interrupted package scope regression" in result.stderr
    assert latest() == previous
    out, rc = index_in_process(project)
    assert rc == 0 and not has_range_edge(project), out
