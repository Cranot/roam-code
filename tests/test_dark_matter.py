"""Tests for dark-matter command: co-changing files with no structural dependency."""

from __future__ import annotations

import pytest

from roam.graph.dark_matter import HypothesisEngine, dark_matter_edges
from tests.conftest import assert_json_envelope, invoke_cli, parse_json_output

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


# ---------------------------------------------------------------------------
# Fixture: project with dark-matter pairs
# ---------------------------------------------------------------------------


@pytest.fixture
def dark_matter_project(project_factory, monkeypatch):
    """Project where billing.py <-> reporting.py co-change 3+ times with no
    import edge, while models.py imports billing.py (structural edge)."""
    billing_v1 = "def get_invoice(id):\n    return {'id': id, 'amount': 100}\n"
    reporting_v1 = "def monthly_report():\n    return {'total': 500}\n"
    models_v1 = "from billing import get_invoice\n\ndef load_model():\n    inv = get_invoice(1)\n    return inv\n"

    billing_v2 = "def get_invoice(id):\n    return {'id': id, 'amount': 200, 'tax': 20}\n"
    reporting_v2 = "def monthly_report():\n    return {'total': 600, 'tax_total': 60}\n"

    billing_v3 = "def get_invoice(id):\n    return {'id': id, 'amount': 300, 'tax': 30, 'discount': 10}\n"
    reporting_v3 = "def monthly_report():\n    return {'total': 700, 'tax_total': 70, 'discounts': 10}\n"

    proj = project_factory(
        {
            "billing.py": billing_v1,
            "reporting.py": reporting_v1,
            "models.py": models_v1,
        },
        extra_commits=[
            ({"billing.py": billing_v2, "reporting.py": reporting_v2}, "add tax"),
            ({"billing.py": billing_v3, "reporting.py": reporting_v3}, "add discount"),
        ],
    )
    monkeypatch.chdir(proj)
    return proj


@pytest.fixture
def empty_project(project_factory, monkeypatch):
    """Project with no co-change data."""
    proj = project_factory({"app.py": "def main(): pass\n"})
    monkeypatch.chdir(proj)
    return proj


# ===========================================================================
# Integration tests
# ===========================================================================


class TestDarkMatterCommand:
    def test_dark_matter_runs(self, dark_matter_project, cli_runner):
        result = invoke_cli(cli_runner, ["dark-matter"], cwd=dark_matter_project)
        assert result.exit_code == 0

    def test_dark_matter_json_envelope(self, dark_matter_project, cli_runner):
        result = invoke_cli(cli_runner, ["dark-matter"], cwd=dark_matter_project, json_mode=True)
        data = parse_json_output(result, "dark-matter")
        assert_json_envelope(data, "dark-matter")

    def test_dark_matter_finds_hidden_pair(self, dark_matter_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", "--min-npmi", "0.0", "--min-cochanges", "2"],
            cwd=dark_matter_project,
            json_mode=True,
        )
        data = parse_json_output(result, "dark-matter")
        pairs = data.get("dark_matter_pairs", [])
        paths = [(p["file_a"], p["file_b"]) for p in pairs]
        # billing <-> reporting should appear (no import edge, co-change 3+ times)
        found = any(
            ("billing.py" in a and "reporting.py" in b) or ("reporting.py" in a and "billing.py" in b) for a, b in paths
        )
        assert found, f"Expected billing<->reporting in {paths}"

    def test_dark_matter_excludes_structural_pair(self, dark_matter_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", "--min-npmi", "0.0", "--min-cochanges", "1"],
            cwd=dark_matter_project,
            json_mode=True,
        )
        data = parse_json_output(result, "dark-matter")
        pairs = data.get("dark_matter_pairs", [])
        # billing <-> models should NOT appear (models imports billing)
        found = any(
            ("billing.py" in p["file_a"] and "models.py" in p["file_b"])
            or ("models.py" in p["file_a"] and "billing.py" in p["file_b"])
            for p in pairs
        )
        assert not found, "billing<->models should be excluded (structural edge)"

    def test_dark_matter_json_summary(self, dark_matter_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", "--min-npmi", "0.0", "--min-cochanges", "2"],
            cwd=dark_matter_project,
            json_mode=True,
        )
        data = parse_json_output(result, "dark-matter")
        summary = data["summary"]
        assert "verdict" in summary
        assert "total_dark_matter_edges" in summary
        assert "by_category" in summary

    def test_dark_matter_explain_flag(self, dark_matter_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", "--explain", "--min-npmi", "0.0", "--min-cochanges", "2"],
            cwd=dark_matter_project,
        )
        assert result.exit_code == 0
        assert "Hypothesis:" in result.output

    def test_dark_matter_min_npmi_filter(self, dark_matter_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", "--min-npmi", "0.99"],
            cwd=dark_matter_project,
            json_mode=True,
        )
        data = parse_json_output(result, "dark-matter")
        # Very high threshold should return 0 or very few pairs
        assert data["summary"]["total_dark_matter_edges"] <= 1

    def test_dark_matter_min_cochanges_filter(self, dark_matter_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", "--min-cochanges", "100"],
            cwd=dark_matter_project,
            json_mode=True,
        )
        data = parse_json_output(result, "dark-matter")
        assert data["summary"]["total_dark_matter_edges"] == 0

    def test_dark_matter_category_flag(self, dark_matter_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", "--category", "--min-npmi", "0.0", "--min-cochanges", "2"],
            cwd=dark_matter_project,
        )
        assert result.exit_code == 0
        # Category mode should show bracketed category headers
        assert "[" in result.output

    def test_dark_matter_empty_project(self, empty_project, cli_runner):
        result = invoke_cli(cli_runner, ["dark-matter"], cwd=empty_project)
        assert result.exit_code == 0
        assert "0 dark-matter" in result.output

    def test_dark_matter_verdict_line(self, dark_matter_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", "--min-npmi", "0.0", "--min-cochanges", "2"],
            cwd=dark_matter_project,
        )
        assert result.exit_code == 0
        assert result.output.strip().startswith("VERDICT:")

    def test_dark_matter_limit_flag(self, dark_matter_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", "-n", "1", "--min-npmi", "0.0", "--min-cochanges", "2"],
            cwd=dark_matter_project,
            json_mode=True,
        )
        data = parse_json_output(result, "dark-matter")
        assert len(data.get("dark_matter_pairs", [])) <= 1


# ===========================================================================
# Unit tests: dark_matter_edges function
# ===========================================================================


class TestDarkMatterEdgesFunction:
    def test_dark_matter_edges_function(self, dark_matter_project):
        from roam.db.connection import open_db

        with open_db(readonly=True) as conn:
            edges = dark_matter_edges(conn, min_cochanges=2, min_npmi=0.0)
        assert isinstance(edges, list)
        if edges:
            e = edges[0]
            assert "file_id_a" in e
            assert "file_id_b" in e
            assert "path_a" in e
            assert "path_b" in e
            assert "npmi" in e
            assert "lift" in e
            assert "strength" in e
            assert "cochange_count" in e


class TestDarkMatterExpectedPatternAnnotation:
    """Revise of parked #18: the expected-pattern classifier must be ADDITIVE.

    Genuine cross-concern couplings (api/db layers, up/dn migrations) must
    NOT be tagged expected_locale, and every pair — tagged or not — must
    still be counted by dark_matter_edges.
    """

    @staticmethod
    def _make_conn():
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE git_commits (id INTEGER PRIMARY KEY);
            CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE file_stats (file_id INTEGER, commit_count INTEGER);
            CREATE TABLE git_cochange (
                file_id_a INTEGER, file_id_b INTEGER, cochange_count INTEGER
            );
            CREATE TABLE file_edges (
                source_file_id INTEGER, target_file_id INTEGER, symbol_count INTEGER
            );
            """
        )
        conn.executemany("INSERT INTO git_commits (id) VALUES (?)", [(i,) for i in range(1, 11)])
        files = [
            (1, "src/user.api.ts"),
            (2, "src/user.db.ts"),
            (3, "migrations/schema.up.sql"),
            (4, "migrations/schema.dn.sql"),
            (5, "src/components/messages.en.ts"),
            (6, "src/components/messages.el.ts"),
        ]
        conn.executemany("INSERT INTO files (id, path) VALUES (?, ?)", files)
        conn.executemany(
            "INSERT INTO file_stats (file_id, commit_count) VALUES (?, ?)",
            [(fid, 5) for fid, _ in files],
        )
        conn.executemany(
            "INSERT INTO git_cochange (file_id_a, file_id_b, cochange_count) VALUES (?, ?, ?)",
            [(1, 2, 5), (3, 4, 5), (5, 6, 5)],
        )
        return conn

    def test_cross_concern_pairs_still_counted_and_untagged(self):
        """NEGATIVE: user.api.ts<->user.db.ts and schema.up.sql<->schema.dn.sql
        classify as hidden/normal coupling and stay in the dark-matter count."""
        conn = self._make_conn()
        edges = dark_matter_edges(conn, min_cochanges=3, min_npmi=0.3)
        by_pair = {frozenset((e["path_a"], e["path_b"])): e for e in edges}

        api_db = by_pair.get(frozenset(("src/user.api.ts", "src/user.db.ts")))
        up_dn = by_pair.get(frozenset(("migrations/schema.up.sql", "migrations/schema.dn.sql")))
        assert api_db is not None, f"api/db pair must be counted; got {sorted(by_pair)}"
        assert up_dn is not None, f"up/dn pair must be counted; got {sorted(by_pair)}"
        assert not api_db["expected_pattern"], f"api/db is cross-concern coupling, not locale: {api_db}"
        assert not up_dn["expected_pattern"], f"up/dn is migration coupling, not locale: {up_dn}"

    def test_locale_pair_tagged_but_still_counted(self):
        """POSITIVE + ADDITIVE: messages.en.ts<->messages.el.ts is tagged
        expected_locale but never subtracted from the edge count."""
        conn = self._make_conn()
        edges = dark_matter_edges(conn, min_cochanges=3, min_npmi=0.3)
        assert len(edges) == 3, f"annotation must be additive — all 3 pairs counted; got {len(edges)}"
        by_pair = {frozenset((e["path_a"], e["path_b"])): e for e in edges}
        locale = by_pair.get(frozenset(("src/components/messages.en.ts", "src/components/messages.el.ts")))
        assert locale is not None
        assert locale["expected_pattern"] == "expected_locale", locale

    def test_source_and_its_own_test_are_expected_coupling(self):
        from roam.graph.coupling_patterns import classify_pair

        assert classify_pair("src/roam/cache.py", "tests/test_cache.py") == "expected_test_pair"
        assert classify_pair("src/roam/cache.py", "src/roam/store.py") == ""

    def test_source_and_its_own_test_are_removed_from_dark_matter(self):
        conn = self._make_conn()
        conn.executemany(
            "INSERT INTO files (id, path) VALUES (?, ?)",
            [(7, "src/roam/cache.py"), (8, "tests/test_cache.py")],
        )
        conn.executemany(
            "INSERT INTO file_stats (file_id, commit_count) VALUES (?, ?)",
            [(7, 5), (8, 5)],
        )
        conn.execute(
            "INSERT INTO git_cochange (file_id_a, file_id_b, cochange_count) VALUES (?, ?, ?)",
            (7, 8, 5),
        )
        edges = dark_matter_edges(conn, min_cochanges=3, min_npmi=0.3)
        pairs = {frozenset((edge["path_a"], edge["path_b"])) for edge in edges}
        assert frozenset(("src/roam/cache.py", "tests/test_cache.py")) not in pairs


# ===========================================================================
# Unit tests: HypothesisEngine
# ===========================================================================


class TestHypothesisEngine:
    def test_python_sql_uses_the_whole_literal_and_exact_relation(self, tmp_path):
        (tmp_path / "reader.py").write_text(
            "# Read from sharedhelper\n" * 250 + 'sql = f"SELECT {columns} FROM main.\\"Graph_Metrics\\""\n'
        )
        (tmp_path / "writer.py").write_text(
            "# Read from sharedhelper\n"
            'db.executemany("INSERT OR REPLACE INTO " "main.graph_metrics VALUES (?)", rows)\n'
        )
        engine = HypothesisEngine(tmp_path)
        result = engine.hypothesize("reader.py", "writer.py")
        assert result["category"] == "SHARED_DB"
        assert result["detail"] == "both reference table(s): main.graph_metrics"
        assert engine.hypothesize("writer.py", "reader.py") == result

    def test_python_qualified_sql_avoids_false_shared_schema(self, tmp_path):
        (tmp_path / "left.py").write_text(
            '"""SELECT * FROM ours"""\nrows = db.execute("SELECT * FROM archive.first /* JOIN irrelevant */")\n'
        )
        (tmp_path / "right.py").write_text(
            '# Read from ours\nrows = db.execute("SELECT * FROM archive.second -- JOIN irrelevant")\n'
        )
        assert HypothesisEngine(tmp_path).hypothesize("left.py", "right.py")["category"] != "SHARED_DB"

    def test_hypothesis_shared_db(self, tmp_path):
        (tmp_path / "a.py").write_text("rows = conn.execute('SELECT * FROM invoices WHERE id = ?')\n")
        (tmp_path / "b.py").write_text("conn.execute('INSERT INTO invoices (id, amount) VALUES (?, ?)')\n")
        engine = HypothesisEngine(tmp_path)
        result = engine.hypothesize("a.py", "b.py")
        assert result["category"] == "SHARED_DB"
        assert "invoices" in result["detail"]

    def test_hypothesis_shared_config(self, tmp_path):
        (tmp_path / "a.py").write_text('db_url = os.environ["DATABASE_URL"]\n')
        (tmp_path / "b.py").write_text('url = os.environ["DATABASE_URL"]\n')
        engine = HypothesisEngine(tmp_path)
        result = engine.hypothesize("a.py", "b.py")
        assert result["category"] == "SHARED_CONFIG"
        assert "DATABASE_URL" in result["detail"]

    def test_hypothesis_event_bus(self, tmp_path):
        (tmp_path / "a.py").write_text('bus.emit("order_created", data)\n')
        (tmp_path / "b.py").write_text('bus.on("order_created", handle_order)\n')
        engine = HypothesisEngine(tmp_path)
        result = engine.hypothesize("a.py", "b.py")
        assert result["category"] == "EVENT_BUS"
        assert "order_created" in result["detail"]

    def test_hypothesis_text_similarity(self, tmp_path):
        content = "def process_data(x):\n    return x * 2\n" * 10
        (tmp_path / "a.py").write_text(content)
        (tmp_path / "b.py").write_text(content)
        engine = HypothesisEngine(tmp_path)
        result = engine.hypothesize("a.py", "b.py")
        assert result["category"] == "TEXT_SIMILARITY"

    def test_hypothesis_unknown(self, tmp_path):
        (tmp_path / "a.py").write_text(
            "import logging\n\ndef setup_logging(level):\n"
            "    logger = logging.getLogger(__name__)\n"
            "    logger.setLevel(level)\n"
            "    return logger\n"
        )
        (tmp_path / "b.py").write_text(
            "from dataclasses import dataclass\n\n@dataclass\n"
            "class Point:\n    x: float\n    y: float\n"
            "    def distance(self): return (self.x**2 + self.y**2)**0.5\n"
        )
        engine = HypothesisEngine(tmp_path)
        result = engine.hypothesize("a.py", "b.py")
        assert result["category"] == "UNKNOWN"

    def test_hypothesis_shared_api(self, tmp_path):
        (tmp_path / "a.py").write_text('resp = requests.get("/api/users/list")\n')
        (tmp_path / "b.py").write_text('app.route("/api/users/list")\n')
        engine = HypothesisEngine(tmp_path)
        result = engine.hypothesize("a.py", "b.py")
        assert result["category"] == "SHARED_API"
        assert "/api/users/list" in result["detail"]

    def test_hypothesis_python_imports_not_shared_db(self, tmp_path):
        """Regression: `from __future__ import annotations` and other Python
        `from X import Y` lines must not be classified as SHARED_DB. The
        naive SQL `FROM <name>` regex previously matched the import keyword
        and caused every Python file to "share tables" with every other.
        """
        (tmp_path / "a.py").write_text(
            "from __future__ import annotations\nfrom typing import Any\nfrom pathlib import Path\ndef f(): pass\n"
        )
        (tmp_path / "b.py").write_text(
            "from __future__ import annotations\nfrom typing import List\nfrom pathlib import PurePath\nclass G: ...\n"
        )
        engine = HypothesisEngine(tmp_path)
        result = engine.hypothesize("a.py", "b.py")
        assert result["category"] != "SHARED_DB", f"Python imports must not classify as SHARED_DB; got {result}"

    def test_hypothesis_js_imports_not_shared_db(self, tmp_path):
        """Regression: ES6 `import ... from "module"` must not be classified
        as SHARED_DB on the `from` keyword.
        """
        (tmp_path / "a.js").write_text(
            'import React from "react";\nimport { useState } from "react";\nfunction App() { return null; }\n'
        )
        (tmp_path / "b.js").write_text(
            'import React from "react";\nimport axios from "axios";\nfunction api() { return null; }\n'
        )
        engine = HypothesisEngine(tmp_path)
        result = engine.hypothesize("a.js", "b.js")
        assert result["category"] != "SHARED_DB", f"JS imports must not classify as SHARED_DB; got {result}"

    def test_markdown_stopwords_are_not_shared_tables(self, tmp_path):
        (tmp_path / "guide.md").write_text(
            "Choose a table. A table a reader can scan is useful, and the examples stay short.\n"
        )
        (tmp_path / "notes.md").write_text(
            "The table a writer adds can summarize the alternatives for the next review.\n"
        )

        result = HypothesisEngine(tmp_path).hypothesize("guide.md", "notes.md")

        assert result["category"] != "SHARED_DB", result

    def test_orders_in_sql_context_remains_shared_db(self, tmp_path):
        (tmp_path / "reader.py").write_text("rows = db.query('SELECT id FROM orders WHERE active = 1')\n")
        (tmp_path / "writer.py").write_text("db.execute('UPDATE orders SET active = 0 WHERE id = ?', key)\n")

        result = HypothesisEngine(tmp_path).hypothesize("reader.py", "writer.py")

        assert result["category"] == "SHARED_DB", result
        assert "orders" in result["detail"]


# ===========================================================================
# Cap-as-census: the -n display cap must never fold into the population
# count (finding #59 — pre-cap total published in every channel; cap +
# denominator disclosed when the cap binds; byte-identical otherwise).
# ===========================================================================


@pytest.fixture
def multi_pair_project(project_factory, monkeypatch):
    """Three files that always co-change together and share no imports.

    Yields 3 hidden pairs (a<->b, a<->c, b<->c) so a ``-n 1`` display cap
    genuinely binds.
    """
    a_v = ["def fa():\n    return %d\n" % i for i in range(3)]
    b_v = ["def fb():\n    return %d\n" % i for i in range(3)]
    c_v = ["def fc():\n    return %d\n" % i for i in range(3)]
    proj = project_factory(
        {"pa.py": a_v[0], "pb.py": b_v[0], "pc.py": c_v[0]},
        extra_commits=[
            ({"pa.py": a_v[1], "pb.py": b_v[1], "pc.py": c_v[1]}, "second"),
            ({"pa.py": a_v[2], "pb.py": b_v[2], "pc.py": c_v[2]}, "third"),
        ],
    )
    monkeypatch.chdir(proj)
    return proj


_LOOSE = ["--min-npmi", "0.0", "--min-cochanges", "2"]


class TestDarkMatterCapDisclosure:
    def test_json_population_is_pre_cap_when_cap_binds(self, multi_pair_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", "-n", "1", *_LOOSE],
            cwd=multi_pair_project,
            json_mode=True,
        )
        data = parse_json_output(result, "dark-matter")
        summary = data["summary"]
        # Population count is PRE-cap; the displayed slice stays capped.
        assert summary["total_dark_matter_edges"] == 3
        assert len(data["dark_matter_pairs"]) == 1
        # Cap-hit disclosure fields (cmd_clones _cap_summary naming).
        assert summary["count"] == 1
        assert summary["total_count"] == 3
        assert summary["truncated"] is True
        assert summary["limit"] == 1
        # warnings_out carries the truncation marker; partial_success set.
        assert any("truncated to 1 of 3" in w for w in summary.get("warnings_out", []))
        assert summary.get("partial_success") is True
        assert summary["verdict"].startswith("3 dark-matter couplings found")

    def test_json_unchanged_when_cap_does_not_bind(self, multi_pair_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", *_LOOSE],
            cwd=multi_pair_project,
            json_mode=True,
        )
        data = parse_json_output(result, "dark-matter")
        summary = data["summary"]
        assert summary["total_dark_matter_edges"] == 3
        assert len(data["dark_matter_pairs"]) == 3
        # No cap disclosure fields, no warnings: envelope byte-identical
        # to the pre-disclosure shape on the happy path.
        assert "truncated" not in summary
        assert "total_count" not in summary
        assert "warnings_out" not in summary

    def test_text_verdict_is_pre_cap_when_cap_binds(self, multi_pair_project, cli_runner):
        result = invoke_cli(
            cli_runner,
            ["dark-matter", "-n", "1", *_LOOSE],
            cwd=multi_pair_project,
        )
        assert result.exit_code == 0
        assert "3 dark-matter couplings found" in result.output
        # Displayed list stays capped at 1 pair.
        assert result.output.count("<->") == 1

    def test_sarif_document_discloses_the_cap(self, multi_pair_project, cli_runner):
        import json as _json

        result = invoke_cli(
            cli_runner,
            ["--sarif", "dark-matter", "-n", "1", *_LOOSE],
            cwd=multi_pair_project,
        )
        assert result.exit_code == 0
        raw = getattr(result, "stdout", None) or result.output
        doc = _json.loads(raw)
        notifications = []
        for run in doc.get("runs", []):
            for inv in run.get("invocations", []):
                notifications.extend(
                    n.get("message", {}).get("text", "") for n in inv.get("toolExecutionNotifications", [])
                )
        assert any("truncated to 1 of 3" in n for n in notifications), (
            f"SARIF document must disclose the -n cap; notifications: {notifications}"
        )

    def test_sarif_document_clean_when_cap_does_not_bind(self, multi_pair_project, cli_runner):
        import json as _json

        result = invoke_cli(
            cli_runner,
            ["--sarif", "dark-matter", *_LOOSE],
            cwd=multi_pair_project,
        )
        assert result.exit_code == 0
        raw = getattr(result, "stdout", None) or result.output
        doc = _json.loads(raw)
        for run in doc.get("runs", []):
            for inv in run.get("invocations", []):
                for n in inv.get("toolExecutionNotifications", []):
                    assert "truncated" not in n.get("message", {}).get("text", "")
