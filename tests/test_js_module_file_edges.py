"""Literal module dependencies survive incremental indexing."""

import sqlite3
from contextlib import closing

from tests.conftest import index_in_process


def test_module_only_imports_are_rebuilt_when_the_target_changes(project_factory):
    project = project_factory(
        {
            "entry.ts": "import './barrel';\n",
            "barrel.ts": "export * from './implementation';\n",
            "implementation.ts": "export function run() {}\n",
        }
    )

    def dependencies():
        with closing(sqlite3.connect(project / ".roam/index.db")) as db:
            return set(
                db.execute(
                    "SELECT source.path, target.path, edge.symbol_count FROM file_edges edge "
                    "JOIN files source ON source.id = edge.source_file_id "
                    "JOIN files target ON target.id = edge.target_file_id "
                    "WHERE edge.kind = 'imports'"
                )
            )

    expected = {("entry.ts", "barrel.ts", 0), ("barrel.ts", "implementation.ts", 0)}
    assert dependencies() == expected

    (project / "barrel.ts").write_text(
        "// Update the symbol-free barrel without touching its importer.\nexport * from './implementation';\n",
        encoding="utf-8",
    )
    output, code = index_in_process(project)
    assert code == 0, output
    assert dependencies() == expected
