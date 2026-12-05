"""Local test subclasses retain their declaring scope and exact imported base."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

from tests.conftest import index_in_process, invoke_cli


def _base_targets(root):
    with closing(sqlite3.connect(root / ".roam/index.db")) as db:
        return db.execute(
            "SELECT tf.path, t.qualified_name FROM edges e JOIN symbols s ON s.id=e.source_id "
            "JOIN symbols t ON t.id=e.target_id JOIN files tf ON tf.id=t.file_id "
            "WHERE s.qualified_name='test_values.Local' AND e.kind='inherits'"
        ).fetchall()


def _refresh(root):
    output, status = index_in_process(root)
    assert status == 0, output


def test_local_subclass_edges_follow_the_public_base(project_factory, cli_runner):
    root = project_factory(
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "src/api/__init__.py": "from .core import Actual as Public\n",
            "src/api/core.py": "class Actual: pass\n",
            "src/other.py": "class Public: pass\n",
            "unrelated.py": "def build(): return Dynamic()\ndef call(): return use()\n",
            "tests/test_values.py": (
                "import api as facade\ndef test_values():\n"
                "    if True:\n        class Local(facade.Public):\n"
                "            def use(self): pass\n    assert Local()\n"
                "def test_shadow(facade):\n    class Local(facade.Public): pass\n"
                "    assert Local()\n"
                "def test_dynamic(Public):\n    class Dynamic(Public): pass\n    assert Dynamic()\n"
            ),
        }
    )
    with closing(sqlite3.connect(root / ".roam/index.db")) as db:
        rows = db.execute(
            "SELECT s.qualified_name, p.qualified_name, s.is_exported FROM symbols s "
            "JOIN symbols p ON p.id=s.parent_id JOIN files f ON f.id=s.file_id "
            "WHERE f.path='tests/test_values.py' AND s.kind='class' ORDER BY s.qualified_name"
        ).fetchall()
        assert rows == [
            ("test_dynamic.Dynamic", "test_dynamic", 0),
            ("test_shadow.Local", "test_shadow", 0),
            ("test_values.Local", "test_values", 0),
        ]
        edges = db.execute(
            "SELECT s.qualified_name, tf.path, t.qualified_name FROM edges e "
            "JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id "
            "JOIN files tf ON tf.id=t.file_id JOIN files sf ON sf.id=s.file_id "
            "WHERE sf.path='tests/test_values.py' AND e.kind='inherits'"
        ).fetchall()
        assert edges == [("test_values.Local", "src/api/core.py", "Actual")]
        assert not db.execute(
            "SELECT e.id FROM edges e JOIN symbols s ON s.id=e.source_id WHERE s.qualified_name IN ('test_shadow.Local','test_dynamic.Dynamic') AND e.kind='type_ref'"
        ).fetchall()
        assert db.execute("SELECT kind FROM symbols WHERE qualified_name='test_values.Local.use'").fetchone() == (
            "method",
        )
        assert not db.execute(
            "SELECT e.id FROM edges e JOIN symbols s ON s.id=e.source_id "
            "JOIN files f ON f.id=s.file_id WHERE f.path='unrelated.py' AND e.kind='call'"
        ).fetchall()
    result = invoke_cli(cli_runner, ["--json", "affected-tests", "src/api/core.py"], cwd=root)
    assert result.exit_code == 0, result.output
    assert "tests/test_values.py" in json.loads(result.stdout)["test_files"]
    (root / "src/api/__init__.py").write_text("from other import Public as Public\n", encoding="utf-8")
    _refresh(root)
    assert _base_targets(root) == [("src/other.py", "Public")]


def test_missing_then_added_and_removed_python_module(project_factory):
    root = project_factory(
        {
            "api.py": "from impl import Actual as Public\n",
            "test_values.py": "import api\ndef test_values():\n    class Local(api.Public): pass\n",
        }
    )
    assert _base_targets(root) == []
    implementation = root / "impl.py"
    implementation.write_text("class Actual: pass\n", encoding="utf-8")
    _refresh(root)
    assert _base_targets(root) == [("impl.py", "Actual")]
    implementation.unlink()
    _refresh(root)
    assert _base_targets(root) == []


def test_reexport_rebound_by_except_or_match(project_factory):
    root = project_factory(
        {
            "impl.py": "class Actual: pass\n",
            "api.py": "from impl import Actual as Public\ntry: pass\nexcept Exception as Public: pass\n",
            "test_values.py": "import api\ndef test_values():\n    class Local(api.Public): pass\n",
        }
    )
    assert _base_targets(root) == []
    (root / "api.py").write_text(
        "from impl import Actual as Public\nmatch None:\n    case [Public]: pass\n", encoding="utf-8"
    )
    _refresh(root)
    assert _base_targets(root) == []
