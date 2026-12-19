"""Tests for hybrid semantic search (roam search-semantic)."""

from __future__ import annotations

import json
import os

import pytest
from click.testing import CliRunner

from roam.cli import cli
from roam.search.framework_packs import available_packs, search_pack_symbols
from roam.search.index_embeddings import (
    SearchOptions,
    _fuse_hybrid_results,
    build_and_store_tfidf,
    build_fts_index,
    fts5_available,
    search_stored,
)
from roam.search.tfidf import cosine_similarity, tfidf_search, tokenize

# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def semantic_project(project_factory):
    return project_factory(
        {
            "db/connection.py": (
                "def open_database():\n"
                "    '''Open a database connection.'''\n"
                "    pass\n"
                "def close_database():\n"
                "    '''Close the database connection.'''\n"
                "    pass\n"
            ),
            "db/pool.py": (
                "class ConnectionPool:\n"
                "    '''Pool of database connections.'''\n"
                "    def get_connection(self):\n"
                "        pass\n"
                "    def release_connection(self, conn):\n"
                "        pass\n"
            ),
            "auth/login.py": (
                "def authenticate_user(username, password):\n"
                "    '''Authenticate a user with credentials.'''\n"
                "    pass\n"
                "def logout_user(session):\n"
                "    '''Log out the current user.'''\n"
                "    pass\n"
            ),
            "api/routes.py": (
                "def handle_request(req):\n"
                "    '''Handle incoming HTTP request.'''\n"
                "    pass\n"
                "def send_response(data):\n"
                "    '''Send HTTP response.'''\n"
                "    pass\n"
            ),
        }
    )


# ---------------------------------------------------------------------------
# Unit tests: tokenizer
# ---------------------------------------------------------------------------


class TestTokenize:
    def test_tokenize_basic(self):
        """Splits text, lowercases, returns tokens."""
        tokens = tokenize("OpenDatabase")
        assert "open" in tokens
        assert "database" in tokens

    def test_tokenize_strips_stopwords(self):
        """Common English and code words are removed."""
        tokens = tokenize("the return value from a function class")
        # "the", "return", "from", "a", "function", "class" are stopwords
        assert "the" not in tokens
        assert "return" not in tokens
        assert "from" not in tokens
        assert "function" not in tokens
        assert "class" not in tokens
        # "value" should survive (no suffix matches, so stays as-is)
        assert "value" in tokens


# ---------------------------------------------------------------------------
# Unit tests: cosine similarity
# ---------------------------------------------------------------------------


class TestCosineSimilarity:
    def test_identical_vectors(self):
        """Identical vectors should give similarity of 1.0."""
        vec = {"database": 0.5, "connection": 0.3}
        assert abs(cosine_similarity(vec, vec) - 1.0) < 1e-6

    def test_orthogonal_vectors(self):
        """Completely unrelated vectors give 0.0."""
        vec_a = {"database": 1.0, "connection": 1.0}
        vec_b = {"authentication": 1.0, "login": 1.0}
        assert cosine_similarity(vec_a, vec_b) == 0.0

    def test_empty_vectors(self):
        """Empty vectors give 0.0."""
        assert cosine_similarity({}, {"a": 1.0}) == 0.0
        assert cosine_similarity({"a": 1.0}, {}) == 0.0
        assert cosine_similarity({}, {}) == 0.0


# ---------------------------------------------------------------------------
# Unit tests: hybrid fusion
# ---------------------------------------------------------------------------


class TestHybridFusion:
    def test_fusion_boosts_cross_signal_overlap(self):
        """Symbol present in both rankings should win over single-signal hits."""
        lexical = [
            {
                "symbol_id": 1,
                "score": 8.0,
                "name": "open_database",
                "file_path": "db/connection.py",
                "kind": "function",
                "line_start": 1,
                "line_end": 3,
            },
            {
                "symbol_id": 2,
                "score": 7.5,
                "name": "close_database",
                "file_path": "db/connection.py",
                "kind": "function",
                "line_start": 5,
                "line_end": 7,
            },
        ]
        semantic = [
            {
                "symbol_id": 2,
                "score": 0.91,
                "name": "close_database",
                "file_path": "db/connection.py",
                "kind": "function",
                "line_start": 5,
                "line_end": 7,
            },
            {
                "symbol_id": 3,
                "score": 0.88,
                "name": "authenticate_user",
                "file_path": "auth/login.py",
                "kind": "function",
                "line_start": 1,
                "line_end": 3,
            },
        ]

        fused = _fuse_hybrid_results(lexical, semantic, top_k=3)
        assert fused
        assert fused[0]["symbol_id"] == 2

    def test_fusion_is_deterministic_on_ties(self):
        """Tie-breaking should be deterministic for stable outputs."""
        lexical = [
            {
                "symbol_id": 10,
                "score": 1.0,
                "name": "alpha",
                "file_path": "a.py",
                "kind": "function",
                "line_start": 1,
                "line_end": 1,
            },
            {
                "symbol_id": 11,
                "score": 1.0,
                "name": "beta",
                "file_path": "b.py",
                "kind": "function",
                "line_start": 1,
                "line_end": 1,
            },
        ]
        semantic = [
            {
                "symbol_id": 10,
                "score": 1.0,
                "name": "alpha",
                "file_path": "a.py",
                "kind": "function",
                "line_start": 1,
                "line_end": 1,
            },
            {
                "symbol_id": 11,
                "score": 1.0,
                "name": "beta",
                "file_path": "b.py",
                "kind": "function",
                "line_start": 1,
                "line_end": 1,
            },
        ]

        first = _fuse_hybrid_results(lexical, semantic, top_k=2)
        second = _fuse_hybrid_results(lexical, semantic, top_k=2)
        assert first == second


# ---------------------------------------------------------------------------
# Unit tests: framework/library packs
# ---------------------------------------------------------------------------


class TestFrameworkPacks:
    def test_available_packs_exposed(self):
        packs = available_packs()
        assert "django" in packs
        assert "react" in packs
        assert "python-stdlib" in packs

    def test_pack_search_returns_semantic_hits(self):
        results = search_pack_symbols("django queryset prefetch related", top_k=5)
        assert results
        assert any(r["pack"] == "django" for r in results)
        assert all(r["source"] == "pack" for r in results)


# ---------------------------------------------------------------------------
# Integration tests: search
# ---------------------------------------------------------------------------


class TestSearch:
    def test_search_finds_relevant(self, semantic_project):
        """'database connection' should find db/ symbols first."""
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=semantic_project) as conn:
            results = tfidf_search(conn, "database connection")
            assert len(results) > 0
            # Top results should be from db/ directory
            top_names = [r["name"] for r in results[:4]]
            db_names = {
                "open_database",
                "close_database",
                "ConnectionPool",
                "get_connection",
                "release_connection",
            }
            assert any(n in db_names for n in top_names), f"Expected db-related symbols in top results, got {top_names}"

    def test_search_ranks_by_relevance(self, semantic_project):
        """Higher scores for better matches."""
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=semantic_project) as conn:
            results = tfidf_search(conn, "database connection")
            if len(results) >= 2:
                assert results[0]["score"] >= results[1]["score"]

    def test_search_respects_top_k(self, semantic_project):
        """Returns at most k results."""
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=semantic_project) as conn:
            results = tfidf_search(conn, "database", top_k=2)
            assert len(results) <= 2

    def test_search_respects_threshold(self, semantic_project):
        """Filters results below threshold via CLI."""
        runner = CliRunner()
        old_cwd = os.getcwd()
        try:
            os.chdir(str(semantic_project))
            result = runner.invoke(
                cli,
                [
                    "search-semantic",
                    "database connection",
                    "--threshold",
                    "0.99",
                ],
                catch_exceptions=False,
            )
            assert result.exit_code == 0
            # With a very high threshold most/all results should be filtered
            assert "VERDICT:" in result.output
        finally:
            os.chdir(old_cwd)


# ---------------------------------------------------------------------------
# Integration tests: stored vectors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["tfidf", "onnx"])
def test_stored_search_scores_during_scan_and_preserves_cutoff_order(monkeypatch, backend):
    """No full vector buffer. A late decode failure must still be visible at a small limit."""
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace

    from roam.db.schema import SCHEMA_SQL
    from roam.search import index_embeddings as emb

    if backend == "onnx":
        monkeypatch.setattr(emb, "_load_semantic_settings", lambda **kw: {})
        monkeypatch.setattr(emb, "_onnx_ready", lambda **kw: (True, None, {}))
        model = SimpleNamespace(embed_texts=lambda texts: [[1.0, 0.0]])
        monkeypatch.setattr(emb, "_get_onnx_embedder", lambda **kw: model)
        search, measure = emb._search_onnx_stored, "_cosine_dense"
    else:
        search, measure = emb._search_tfidf_stored, "cosine_similarity"

    events = []
    original = getattr(emb, measure)

    def scoring(a, b):
        events.append("score")
        return original(a, b)

    def track_row(cursor, row):
        if len(row) == 2 and cursor.description[1][0] in ("terms", "vector"):
            events.append("read")
        return sqlite3.Row(cursor, row)

    monkeypatch.setattr(emb, measure, scoring)
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = track_row
        conn.executescript(SCHEMA_SQL)
        conn.execute("INSERT INTO files(id, path) VALUES (1, 'app.py')")
        # Rows 2 and 3 tie. Row 1 rounds to the same score but must rank below both.
        for sid, second in enumerate((0.001, 0.0, 0.0, None), 1):
            conn.execute("INSERT INTO symbols(id, file_id, name, kind) VALUES (?,1,'match','function')", (sid,))
            sparse = json.dumps({"invoice": 1.0, "other": second}) if second is not None else "{"
            dense = json.dumps([1.0, second]) if second is not None else "{"
            conn.execute("INSERT INTO symbol_tfidf(symbol_id, terms) VALUES (?,?)", (sid, sparse))
            conn.execute("INSERT INTO symbol_embeddings(symbol_id, vector, dims) VALUES (?,?,2)", (sid, dense))
        for k in (1, 2, 0, -1, 50):
            warnings = []
            events.clear()
            hits = search(conn, "invoice", top_k=k, warnings_out=warnings)
            assert [r["symbol_id"] for r in hits] == [2, 3, 1][:k]
            assert all(r["score"] == 1.0 for r in hits)
            assert len(warnings) == 1 and warnings[0].startswith(f"semantic_vector_decode_failed:{backend}:4:")
            assert events == ["read", "score", "read", "score", "read", "score", "read"]


class TestStoredVectors:
    def test_build_and_store(self, semantic_project):
        """build_and_store_tfidf populates symbol_tfidf table."""
        from roam.db.connection import open_db

        with open_db(readonly=False, project_root=semantic_project) as conn:
            build_and_store_tfidf(conn)
            count = conn.execute("SELECT COUNT(*) FROM symbol_tfidf").fetchone()[0]
            assert count > 0

    def test_build_fts_index_also_persists_tfidf_for_hybrid(self, semantic_project):
        """When FTS5 exists, build_fts_index should also refresh TF-IDF vectors."""
        from roam.db.connection import open_db

        with open_db(readonly=False, project_root=semantic_project) as conn:
            build_fts_index(conn)
            if fts5_available(conn):
                tfidf_count = conn.execute("SELECT COUNT(*) FROM symbol_tfidf").fetchone()[0]
                assert tfidf_count > 0

    def test_search_stored(self, semantic_project):
        """search_stored returns results using pre-computed vectors."""
        from roam.db.connection import open_db

        with open_db(readonly=False, project_root=semantic_project) as conn:
            build_and_store_tfidf(conn)
            conn.commit()

        with open_db(readonly=True, project_root=semantic_project) as conn:
            results = search_stored(conn, "database connection")
            assert len(results) > 0
            assert results[0]["score"] > 0
            assert all(0 < r["score"] <= 1.0 for r in results)

    def test_search_stored_includes_pack_hits_for_framework_queries(self, semantic_project):
        """Framework-intent query should return pack-backed results on cold start."""
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=semantic_project) as conn:
            results = search_stored(conn, "django queryset prefetch related", SearchOptions(top_k=10))
            assert len(results) > 0
            assert any(r.get("source") == "pack" and r.get("pack") == "django" for r in results)

    def test_search_stored_prefers_code_hits_for_repo_specific_queries(self, semantic_project):
        """Repo-local code matches should stay ahead for highly specific local terms."""
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=semantic_project) as conn:
            results = search_stored(conn, "open_database connection", SearchOptions(top_k=5))
            assert len(results) > 0
            assert results[0].get("source", "code") == "code"


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


class TestCLI:
    def test_cli_search_semantic_runs(self, semantic_project):
        """Command exits with code 0."""
        runner = CliRunner()
        old_cwd = os.getcwd()
        try:
            os.chdir(str(semantic_project))
            result = runner.invoke(
                cli,
                [
                    "search-semantic",
                    "database connection",
                ],
                catch_exceptions=False,
            )
            assert result.exit_code == 0
        finally:
            os.chdir(old_cwd)

    def test_cli_search_semantic_json(self, semantic_project):
        """JSON output is a valid envelope."""
        runner = CliRunner()
        old_cwd = os.getcwd()
        try:
            os.chdir(str(semantic_project))
            result = runner.invoke(
                cli,
                [
                    "--json",
                    "search-semantic",
                    "database connection",
                ],
                catch_exceptions=False,
            )
            assert result.exit_code == 0
            data = json.loads(result.output)
            assert data["command"] == "search-semantic"
            assert "summary" in data
            assert "results" in data
            assert "verdict" in data["summary"]
        finally:
            os.chdir(old_cwd)

    def test_cli_search_semantic_json_includes_pack_source_fields(self, semantic_project):
        """Framework-pack hits expose source metadata in JSON mode."""
        runner = CliRunner()
        old_cwd = os.getcwd()
        try:
            os.chdir(str(semantic_project))
            result = runner.invoke(
                cli,
                [
                    "--json",
                    "search-semantic",
                    "fastapi dependency injection",
                ],
                catch_exceptions=False,
            )
            assert result.exit_code == 0
            data = json.loads(result.output)
            assert any(item.get("source") == "pack" for item in data.get("results", []))
        finally:
            os.chdir(old_cwd)

    def test_cli_search_semantic_verdict(self, semantic_project):
        """Text output starts with VERDICT."""
        runner = CliRunner()
        old_cwd = os.getcwd()
        try:
            os.chdir(str(semantic_project))
            result = runner.invoke(
                cli,
                [
                    "search-semantic",
                    "database connection",
                ],
                catch_exceptions=False,
            )
            assert result.exit_code == 0
            assert result.output.startswith("VERDICT:")
        finally:
            os.chdir(old_cwd)

    def test_cli_search_semantic_help(self):
        """--help works without an index."""
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "search-semantic",
                "--help",
            ],
            catch_exceptions=False,
        )
        assert result.exit_code == 0
        assert "natural language query" in result.output.lower() or "--top" in result.output


# ---------------------------------------------------------------------------
# W1029: None-guard tests for tokenize / _camel_split
#
# tokenize and _camel_split both accept str | None and return their empty
# value on None / empty input. These tests pin the contract so the
# cargo-cult ``or ""`` wrappers stay removed at the SQL-row caller sites
# (tfidf.build_corpus and index_embeddings.build_fts_index).
# ---------------------------------------------------------------------------


class TestNoneGuardW1029:
    def test_tokenize_accepts_none(self):
        from roam.search.tfidf import tokenize

        assert tokenize(None) == []

    def test_tokenize_accepts_empty_string(self):
        from roam.search.tfidf import tokenize

        assert tokenize("") == []

    def test_tokenize_normal_input_preserved(self):
        """Tokenize behaviour on real text is unchanged by the W1029 widening."""
        from roam.search.tfidf import tokenize

        tokens = tokenize("OpenDatabase connection")
        # Stemmer drops "connection" -> "connec" (suffix tion stripped)
        # so we assert structural shape rather than exact token list.
        assert len(tokens) >= 2
        assert any("open" in t.lower() for t in tokens)
        assert any("database" in t.lower() for t in tokens)

    def test_camel_split_accepts_none(self):
        from roam.search.index_embeddings import _camel_split

        assert _camel_split(None) == ""

    def test_camel_split_accepts_empty_string(self):
        from roam.search.index_embeddings import _camel_split

        assert _camel_split("") == ""

    def test_camel_split_normal_input_preserved(self):
        """_camel_split behaviour on PascalCase is unchanged by the W1029 widening."""
        from roam.search.index_embeddings import _camel_split

        assert _camel_split("OpenDatabase") == "Open Database"
        assert _camel_split("XMLParser") == "XML Parser"
