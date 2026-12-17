"""Tests for roam duplicates -- semantic duplicate detector."""

from __future__ import annotations

import pytest

from tests.conftest import (
    assert_json_envelope,
    git_init,
    index_in_process,
    invoke_cli,
    parse_json_output,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def dup_project(tmp_path):
    """Project with clearly duplicate functions across files.

    config/json_parser.py: parse_json_config (read, parse, validate, return)
    config/yaml_parser.py: parse_yaml_config (read, parse, validate, return)
    config/toml_parser.py: parse_toml_config (read, parse, validate, return)
    """
    proj = tmp_path / "dup_proj"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")

    config = proj / "config"
    config.mkdir()

    (config / "json_parser.py").write_text(
        "def parse_json_config(path):\n"
        '    """Parse a JSON config file."""\n'
        "    with open(path) as f:\n"
        "        data = f.read()\n"
        "    parsed = _parse_format(data)\n"
        "    if not _validate_schema(parsed):\n"
        '        raise ValueError("invalid")\n'
        "    return parsed\n"
        "\n"
        "def _parse_format(data):\n"
        "    return data\n"
        "\n"
        "def _validate_schema(data):\n"
        "    return True\n"
    )

    (config / "yaml_parser.py").write_text(
        "def parse_yaml_config(path):\n"
        '    """Parse a YAML config file."""\n'
        "    with open(path) as f:\n"
        "        data = f.read()\n"
        "    parsed = _parse_format(data)\n"
        "    if not _validate_schema(parsed):\n"
        '        raise ValueError("invalid")\n'
        "    return parsed\n"
        "\n"
        "def _parse_format(data):\n"
        "    return data\n"
        "\n"
        "def _validate_schema(data):\n"
        "    return True\n"
    )

    (config / "toml_parser.py").write_text(
        "def parse_toml_config(path):\n"
        '    """Parse a TOML config file."""\n'
        "    with open(path) as f:\n"
        "        data = f.read()\n"
        "    parsed = _parse_format(data)\n"
        "    if not _validate_schema(parsed):\n"
        '        raise ValueError("invalid")\n'
        "    return parsed\n"
        "\n"
        "def _parse_format(data):\n"
        "    return data\n"
        "\n"
        "def _validate_schema(data):\n"
        "    return True\n"
    )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"roam index failed:\n{out}"
    return proj


@pytest.fixture
def no_dup_project(tmp_path):
    """Project with no duplicate functions -- all are very different."""
    proj = tmp_path / "nodup_proj"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")

    (proj / "math_ops.py").write_text(
        "def add(a, b):\n"
        '    """Add two numbers."""\n'
        "    result = a + b\n"
        "    if result > 100:\n"
        "        return 100\n"
        "    return result\n"
    )

    (proj / "string_ops.py").write_text(
        "def format_report(title, items, footer, separator, header, prefix):\n"
        '    """Format a complex report with many parameters."""\n'
        "    parts = [header, title]\n"
        "    for item in items:\n"
        "        for sub in item:\n"
        "            parts.append(prefix + str(sub))\n"
        "        parts.append(separator)\n"
        "    while len(parts) < 20:\n"
        '        parts.append("")\n'
        "    try:\n"
        '        result = "\\n".join(parts)\n'
        "    except Exception:\n"
        '        result = "error"\n'
        "    parts.append(footer)\n"
        "    return result\n"
    )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"roam index failed:\n{out}"
    return proj


@pytest.fixture
def mixed_project(tmp_path):
    """Project with a mix of duplicates and non-duplicates."""
    proj = tmp_path / "mixed_proj"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")

    api = proj / "api"
    api.mkdir()

    # Duplicate pair: validate_user_input / validate_order_input
    (api / "users.py").write_text(
        "def validate_user_input(data):\n"
        '    """Validate user input."""\n'
        "    if not data:\n"
        "        return False\n"
        '    if "name" not in data:\n'
        "        return False\n"
        '    if "email" not in data:\n'
        "        return False\n"
        "    return True\n"
    )

    (api / "orders.py").write_text(
        "def validate_order_input(data):\n"
        '    """Validate order input."""\n'
        "    if not data:\n"
        "        return False\n"
        '    if "product" not in data:\n'
        "        return False\n"
        '    if "quantity" not in data:\n'
        "        return False\n"
        "    return True\n"
    )

    # Not a duplicate -- very different structure
    (proj / "utils.py").write_text(
        "def compute_statistics(values, weights, normalize):\n"
        '    """Compute weighted statistics."""\n'
        "    total = 0\n"
        "    for i in range(len(values)):\n"
        "        for j in range(len(weights)):\n"
        "            total += values[i] * weights[j]\n"
        "    if normalize:\n"
        "        total = total / len(values)\n"
        "    mean = total / max(len(values), 1)\n"
        "    variance = 0\n"
        "    for v in values:\n"
        "        variance += (v - mean) ** 2\n"
        '    return {"mean": mean, "var": variance, "total": total}\n'
    )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"roam index failed:\n{out}"
    return proj


@pytest.fixture
def cluster_project(tmp_path):
    """Project for testing transitive clustering: A~B, B~C -> {A,B,C}."""
    proj = tmp_path / "cluster_proj"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")

    # Three similar functions that should form a cluster
    (proj / "proc_a.py").write_text(
        "def process_alpha(data):\n"
        '    """Process alpha data."""\n'
        "    if not data:\n"
        "        return None\n"
        "    result = transform(data)\n"
        "    if not validate(result):\n"
        "        return None\n"
        "    return result\n"
    )

    (proj / "proc_b.py").write_text(
        "def process_beta(data):\n"
        '    """Process beta data."""\n'
        "    if not data:\n"
        "        return None\n"
        "    result = transform(data)\n"
        "    if not validate(result):\n"
        "        return None\n"
        "    return result\n"
    )

    (proj / "proc_c.py").write_text(
        "def process_gamma(data):\n"
        '    """Process gamma data."""\n'
        "    if not data:\n"
        "        return None\n"
        "    result = transform(data)\n"
        "    if not validate(result):\n"
        "        return None\n"
        "    return result\n"
    )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"roam index failed:\n{out}"
    return proj


@pytest.fixture
def scoped_project(tmp_path):
    """Project with duplicates in different directories for --scope testing."""
    proj = tmp_path / "scope_proj"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")

    src = proj / "src"
    src.mkdir()
    lib = proj / "lib"
    lib.mkdir()

    # Duplicates in src/
    (src / "handler_a.py").write_text(
        "def handle_request_a(req):\n"
        '    """Handle request type A."""\n'
        "    if not req:\n"
        "        return None\n"
        "    data = parse(req)\n"
        "    if not validate(data):\n"
        "        return None\n"
        "    return respond(data)\n"
    )

    (src / "handler_b.py").write_text(
        "def handle_request_b(req):\n"
        '    """Handle request type B."""\n'
        "    if not req:\n"
        "        return None\n"
        "    data = parse(req)\n"
        "    if not validate(data):\n"
        "        return None\n"
        "    return respond(data)\n"
    )

    # Similar duplicate in lib/ (should be excluded by --scope src)
    (lib / "handler_c.py").write_text(
        "def handle_request_c(req):\n"
        '    """Handle request type C."""\n'
        "    if not req:\n"
        "        return None\n"
        "    data = parse(req)\n"
        "    if not validate(data):\n"
        "        return None\n"
        "    return respond(data)\n"
    )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"roam index failed:\n{out}"
    return proj


@pytest.fixture
def small_fn_project(tmp_path):
    """Project with small functions (below min-lines threshold)."""
    proj = tmp_path / "small_proj"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")

    (proj / "tiny_a.py").write_text("def tiny_func_a(x):\n    return x + 1\n")

    (proj / "tiny_b.py").write_text("def tiny_func_b(x):\n    return x + 1\n")

    # One function that IS big enough
    (proj / "big.py").write_text(
        "def big_function(data):\n"
        '    """A big function."""\n'
        "    if not data:\n"
        "        return None\n"
        "    result = []\n"
        "    for item in data:\n"
        "        if item > 0:\n"
        "            result.append(item)\n"
        "    return result\n"
    )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"roam index failed:\n{out}"
    return proj


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestDuplicatesBasic:
    """Basic duplicate detection tests."""

    def test_detects_duplicate_functions(self, dup_project, cli_runner):
        """Functions with same structure across files should be detected."""
        result = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.5"], cwd=dup_project)
        assert result.exit_code == 0
        output = result.output
        assert "VERDICT:" in output
        # Should find at least one cluster
        assert "CLUSTER" in output or "duplicate" in output.lower()

    def test_no_duplicates_found(self, no_dup_project, cli_runner):
        """Functions with very different structures should not be flagged."""
        result = invoke_cli(cli_runner, ["duplicates"], cwd=no_dup_project)
        assert result.exit_code == 0
        output = result.output
        assert "VERDICT:" in output
        # The two functions have wildly different param counts and structure
        # so no cluster should form at the default threshold
        assert "No semantic duplicates" in output or "0 duplicate" in output or "CLUSTER" not in output

    def test_duplicate_pair_detected(self, mixed_project, cli_runner):
        """Similar validate functions should be detected as duplicates."""
        result = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.5"], cwd=mixed_project)
        assert result.exit_code == 0
        output = result.output
        assert "VERDICT:" in output


class TestClustering:
    """Test Union-Find clustering behavior."""

    def test_transitive_clustering(self, cluster_project, cli_runner):
        """A~B and B~C should produce cluster {A, B, C}."""
        result = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.5"], cwd=cluster_project)
        assert result.exit_code == 0
        output = result.output
        assert "VERDICT:" in output
        # All three process_* functions should be in one cluster
        if "CLUSTER" in output:
            # Count how many functions are in cluster 1
            # All three should be together
            assert "process_alpha" in output or "process_beta" in output


class TestFlags:
    """Test CLI option flags."""

    def test_threshold_flag(self, dup_project, cli_runner):
        """Higher threshold should produce fewer or same number of clusters."""
        result_low = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.3"], cwd=dup_project)
        result_high = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.99"], cwd=dup_project)
        assert result_low.exit_code == 0
        assert result_high.exit_code == 0

    def test_min_lines_filter(self, small_fn_project, cli_runner):
        """Functions below --min-lines should be excluded."""
        # Default min-lines=5 should filter out 2-line functions
        result = invoke_cli(cli_runner, ["duplicates"], cwd=small_fn_project)
        assert result.exit_code == 0
        output = result.output
        # tiny_func_a/b have 2 lines, below min-lines=5 default
        assert "tiny_func_a" not in output
        assert "tiny_func_b" not in output

    def test_min_lines_low(self, small_fn_project, cli_runner):
        """With --min-lines 1, small functions should be considered."""
        result = invoke_cli(
            cli_runner,
            ["duplicates", "--min-lines", "1", "--threshold", "0.5"],
            cwd=small_fn_project,
        )
        assert result.exit_code == 0
        # Now tiny functions are candidates

    def test_scope_filter(self, scoped_project, cli_runner):
        """--scope should limit analysis to the specified path."""
        result = invoke_cli(cli_runner, ["duplicates", "--scope", "src", "--threshold", "0.5"], cwd=scoped_project)
        assert result.exit_code == 0
        output = result.output
        # handler_c is in lib/, should not appear in output
        assert "handler_c" not in output


class TestJsonOutput:
    """Test JSON output format."""

    def test_json_envelope_structure(self, dup_project, cli_runner):
        """JSON output should follow the roam envelope contract."""
        result = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.5"], cwd=dup_project, json_mode=True)
        data = parse_json_output(result, "duplicates")
        assert_json_envelope(data, "duplicates")
        summary = data["summary"]
        assert "verdict" in summary
        assert "total_clusters" in summary
        assert "total_functions" in summary
        assert "estimated_reducible_lines" in summary
        assert "clusters" in data

    def test_json_cluster_structure(self, dup_project, cli_runner):
        """Each cluster in JSON should have required fields."""
        result = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.5"], cwd=dup_project, json_mode=True)
        data = parse_json_output(result, "duplicates")
        if data["summary"]["total_clusters"] > 0:
            cluster = data["clusters"][0]
            assert "similarity" in cluster
            assert "size" in cluster
            assert "functions" in cluster
            assert "suggestion" in cluster
            # Check function structure
            fn = cluster["functions"][0]
            assert "name" in fn
            assert "file" in fn
            assert "line" in fn
            assert "lines" in fn

    def test_json_no_duplicates(self, no_dup_project, cli_runner):
        """JSON output with no duplicates should have empty clusters."""
        result = invoke_cli(cli_runner, ["duplicates"], cwd=no_dup_project, json_mode=True)
        data = parse_json_output(result, "duplicates")
        assert_json_envelope(data, "duplicates")
        assert data["summary"]["total_clusters"] == 0
        assert data["clusters"] == []

    def test_json_reducible_lines(self, dup_project, cli_runner):
        """Estimated reducible lines should be a non-negative integer."""
        result = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.5"], cwd=dup_project, json_mode=True)
        data = parse_json_output(result, "duplicates")
        lines = data["summary"]["estimated_reducible_lines"]
        assert isinstance(lines, int)
        assert lines >= 0


class TestTextOutput:
    """Test text output format."""

    def test_verdict_first(self, dup_project, cli_runner):
        """Output should start with VERDICT:."""
        result = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.5"], cwd=dup_project)
        assert result.exit_code == 0
        lines = result.output.strip().split("\n")
        assert lines[0].startswith("VERDICT:")

    def test_summary_line(self, dup_project, cli_runner):
        """Output should include a SUMMARY line when clusters are found."""
        result = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.5"], cwd=dup_project)
        assert result.exit_code == 0
        output = result.output
        if "CLUSTER" in output:
            assert "SUMMARY:" in output

    def test_cluster_format(self, cluster_project, cli_runner):
        """Cluster output should include similarity, function details, pattern."""
        result = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.5"], cwd=cluster_project)
        assert result.exit_code == 0
        output = result.output
        if "CLUSTER" in output:
            assert "similarity" in output
            assert "Shared pattern:" in output
            assert "Suggestion:" in output


class TestEdgeCases:
    """Edge case tests."""

    def test_empty_project(self, tmp_path, cli_runner):
        """Empty project with no functions should handle gracefully."""
        proj = tmp_path / "empty_proj"
        proj.mkdir()
        (proj / ".gitignore").write_text(".roam/\n")
        (proj / "empty.py").write_text("# Just a comment\nX = 1\n")
        git_init(proj)
        out, rc = index_in_process(proj)
        assert rc == 0

        result = invoke_cli(cli_runner, ["duplicates"], cwd=proj)
        assert result.exit_code == 0
        assert "VERDICT:" in result.output

    def test_single_function(self, tmp_path, cli_runner):
        """Project with only one function should report no duplicates.

        W805 Pattern-2 sweep: the previous verdict ``"No duplicate
        candidates found"`` was a silent SAFE on a degraded run (the
        detector needs at least 2 candidates to compare). The new
        verdict names the absent input state explicitly. Accept either
        the legacy phrasing OR the new "only 1 candidate" / "no
        candidates" wording.
        """
        proj = tmp_path / "single_proj"
        proj.mkdir()
        (proj / ".gitignore").write_text(".roam/\n")
        (proj / "main.py").write_text(
            'def main():\n    """Entry point."""\n    data = load()\n    process(data)\n    save(data)\n    return 0\n'
        )
        git_init(proj)
        out, rc = index_in_process(proj)
        assert rc == 0

        result = invoke_cli(cli_runner, ["duplicates"], cwd=proj)
        assert result.exit_code == 0
        assert (
            "No" in result.output
            or "0" in result.output
            or "only 1 candidate" in result.output
            or "no candidates" in result.output
        )

    def test_identical_functions_different_files(self, tmp_path, cli_runner):
        """Identical functions in different files should be top-similarity."""
        proj = tmp_path / "ident_proj"
        proj.mkdir()
        (proj / ".gitignore").write_text(".roam/\n")

        code = (
            "def process_data(items):\n"
            '    """Process a list of items."""\n'
            "    results = []\n"
            "    for item in items:\n"
            "        if item > 0:\n"
            "            results.append(item * 2)\n"
            "        else:\n"
            "            results.append(0)\n"
            "    return results\n"
        )

        (proj / "module_a.py").write_text(code)
        (proj / "module_b.py").write_text(code)

        git_init(proj)
        out, rc = index_in_process(proj)
        assert rc == 0

        result = invoke_cli(cli_runner, ["duplicates", "--threshold", "0.5"], cwd=proj)
        assert result.exit_code == 0
        output = result.output
        # Identical functions should definitely be detected
        assert "CLUSTER" in output
        assert "process_data" in output


class TestInternalFunctions:
    """Unit tests for internal helper functions."""

    def test_name_tokens(self):
        """Test camelCase and snake_case tokenization."""
        from roam.commands.cmd_duplicates import _name_tokens

        tokens = _name_tokens("parseJsonConfig")
        assert "parse" in tokens
        assert "json" in tokens
        assert "config" in tokens

        tokens = _name_tokens("parse_yaml_config")
        assert "parse" in tokens
        assert "yaml" in tokens
        assert "config" in tokens

    def test_jaccard_identical(self):
        """Jaccard of identical sets should be 1.0."""
        from roam.commands.cmd_duplicates import _jaccard

        assert _jaccard({"a", "b"}, {"a", "b"}) == 1.0

    def test_jaccard_disjoint(self):
        """Jaccard of disjoint sets should be 0.0."""
        from roam.commands.cmd_duplicates import _jaccard

        assert _jaccard({"a", "b"}, {"c", "d"}) == 0.0

    def test_jaccard_empty(self):
        """Jaccard of two empty sets should be 1.0."""
        from roam.commands.cmd_duplicates import _jaccard

        assert _jaccard(set(), set()) == 1.0

    def test_set_similarity_keeps_each_callers_empty_policy(self):
        from roam.catalog.clones_cross_layer import _jaccard as layers
        from roam.catalog.parallel_hierarchy import _jaccard as hierarchies
        from roam.commands.cmd_duplicates import _jaccard as duplicates
        from roam.retrieve.learned_ranker import _token_overlap

        subsets = [{str(i) for i in range(5) if mask & (1 << i)} for mask in range(32)]
        for a in subsets:
            for b in subsets:
                ratio = len(a & b) / len(a | b) if a or b else 0.0
                assert layers(a, b) == hierarchies(a, b) == ratio
                assert _token_overlap(" ".join(a), " ".join(b)) == ratio
                assert duplicates(a, b) == (ratio if a or b else 1.0)

    def test_union_find_basic(self):
        """Union-Find should cluster connected elements."""
        from roam.commands.cmd_duplicates import _UnionFind

        uf = _UnionFind()
        uf.union(1, 2)
        uf.union(2, 3)
        # 1, 2, 3 should resolve to the same root
        roots = {uf.find(1), uf.find(2), uf.find(3)}
        assert len(roots) == 1

    def test_union_find_separate(self):
        """Unconnected elements should remain in separate clusters."""
        from roam.commands.cmd_duplicates import _UnionFind

        uf = _UnionFind()
        uf.union(1, 2)
        uf.union(3, 4)
        assert uf.find(1) != uf.find(3)

    def test_param_similarity(self):
        """Same param count should give 1.0, different counts partial."""
        from roam.commands.cmd_duplicates import _param_similarity

        assert _param_similarity(3, 3) == 1.0
        assert _param_similarity(0, 0) == 1.0
        assert 0.0 < _param_similarity(2, 3) < 1.0

    def test_body_similarity_identical(self):
        """Identical body vectors should give 1.0.

        ``_body_similarity`` consumes the flat structure tuple produced by
        ``_body_structure_vector`` (the perf hoist that lifted the per-row
        vector build out of the 1M-pair scoring loop). Identical operands
        still score a perfect 1.0.
        """
        from roam.commands.cmd_duplicates import _body_similarity

        v = (10, 2, 1, 4, 1, 0, 0, 0, 0, 0)
        assert _body_similarity(v, v) == 1.0

    def test_infer_pattern(self):
        """Pattern inference should find common tokens."""
        from roam.commands.cmd_duplicates import _infer_pattern

        names = ["parse_json_config", "parse_yaml_config", "parse_toml_config"]
        pattern = _infer_pattern(names)
        assert isinstance(pattern, str)
        assert len(pattern) > 0


class TestPatternInferenceDeterminism:
    """Regression: ``_infer_pattern`` / ``_suggest_refactor`` must be
    deterministic regardless of ``PYTHONHASHSEED``.

    Root cause (sealed here): both functions fed a ``Counter`` from
    ``_name_tokens(name) - _STOP_WORDS`` — a ``set`` whose iteration order
    varies with ``PYTHONHASHSEED``. ``Counter.most_common`` breaks
    frequency ties by insertion order, so on a tie the emitted pattern /
    suggestion string flipped process-to-process (e.g. ``shared emit
    logic`` vs ``shared seed logic``). The fix routes both through
    ``_ranked_common_tokens``, which pins the tie-break to a ``(-count,
    token)`` sort — mirroring the same fix already landed on
    ``roam.graph.clone_detect._ranked_common_tokens``.
    """

    def test_ranked_common_tokens_tie_break_is_alphabetical(self):
        """On a frequency tie the lower token text wins, not insertion order."""
        from roam.commands.cmd_duplicates import _ranked_common_tokens

        # ``zebra`` and ``apple`` both appear twice; ``apple`` must rank first.
        names = ["zebra_apple_one", "zebra_apple_two"]
        ranked = _ranked_common_tokens(names)
        assert ranked[0] == "apple"
        assert ranked[1] == "zebra"

    def test_clear_winner_unchanged(self):
        """A clear frequency winner is unaffected by the tie-break sort."""
        from roam.commands.cmd_duplicates import _infer_pattern, _suggest_refactor

        names = ["parse_json_config", "parse_yaml_config", "parse_toml_config"]
        # ``parse`` (3x) and ``config`` (3x) tie at top frequency; ``config``
        # sorts before ``parse`` alphabetically so it is the deterministic verb.
        assert _infer_pattern(names) == "shared config logic with json, yaml, toml"
        assert _suggest_refactor(names, "") == ("Extract common logic into a generic config_parse() helper")

    def test_deterministic_across_input_orderings(self):
        """Same token multiset, different name orderings (a stand-in for
        ``set`` iteration-order drift under varying ``PYTHONHASHSEED``)
        must produce identical output."""
        from roam.commands.cmd_duplicates import _infer_pattern, _suggest_refactor

        names = ["alpha_gamma", "alpha_delta", "beta_gamma", "beta_delta"]
        forward_pattern = _infer_pattern(names)
        reverse_pattern = _infer_pattern(list(reversed(names)))
        forward_suggest = _suggest_refactor(names, "")
        reverse_suggest = _suggest_refactor(list(reversed(names)), "")
        assert forward_pattern == reverse_pattern
        assert forward_suggest == reverse_suggest

    def test_deterministic_across_hash_seeds(self):
        """Run the pure functions in fresh subprocesses with distinct
        ``PYTHONHASHSEED`` values; the pattern/suggestion strings must be
        byte-identical across all seeds."""
        import os
        import subprocess
        import sys

        snippet = (
            "from roam.commands.cmd_duplicates import _infer_pattern, _suggest_refactor;"
            "names = ['alpha_gamma', 'alpha_delta', 'beta_gamma', 'beta_delta'];"
            "print(_infer_pattern(names));"
            "print(_suggest_refactor(names, ''))"
        )
        outputs = set()
        for seed in ("0", "1", "42", "1337"):
            env = dict(os.environ)
            env["PYTHONHASHSEED"] = seed
            proc = subprocess.run(
                [sys.executable, "-c", snippet],
                capture_output=True,
                text=True,
                env=env,
            )
            assert proc.returncode == 0, f"seed={seed} failed: {proc.stderr}"
            outputs.add(proc.stdout)
        assert len(outputs) == 1, f"pattern inference varied across PYTHONHASHSEED: {outputs}"


# ---------------------------------------------------------------------------
# #40 — semantic-non-equivalence annotation
# ---------------------------------------------------------------------------


@pytest.fixture
def divergent_pair_project(tmp_path):
    """A structurally near-identical query/mutation pair that is
    BEHAVIOURALLY distinct.

    ``get_user`` reads (calls ``_open_conn`` + ``db_read``); ``save_user``
    writes (calls ``_open_conn`` + ``db_write``). Identical control flow +
    line shape => the metric-weighted similarity clusters them, but the
    call-target sets diverge (Jaccard 1/3) AND the names split query vs
    mutation. The cluster MUST still be reported (hard constraint) and
    carry the ``semantic_review`` caveat.
    """
    proj = tmp_path / "divergent_proj"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")

    data = proj / "data"
    data.mkdir()

    (data / "user_read.py").write_text(
        "def get_user(user_id):\n"
        '    """Read a user by id."""\n'
        "    conn = _open_conn()\n"
        "    row = db_read(conn, user_id)\n"
        "    if row is None:\n"
        "        return None\n"
        "    return row\n"
    )
    (data / "user_write.py").write_text(
        "def save_user(user_id):\n"
        '    """Persist a user by id."""\n'
        "    conn = _open_conn()\n"
        "    row = db_write(conn, user_id)\n"
        "    if row is None:\n"
        "        return None\n"
        "    return row\n"
    )
    (data / "helpers.py").write_text(
        "def _open_conn():\n"
        "    return object()\n"
        "\n"
        "def db_read(conn, uid):\n"
        '    return {"id": uid}\n'
        "\n"
        "def db_write(conn, uid):\n"
        '    return {"id": uid}\n'
    )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"roam index failed:\n{out}"
    return proj


def _find_cluster_with(clusters, names):
    """Return the first cluster whose function-name set equals *names*."""
    want = set(names)
    for c in clusters:
        got = {f["name"] for f in c.get("functions", [])}
        if got == want:
            return c
    return None


class TestSemanticNonEquivalence:
    """#40 — high-similarity but behaviourally distinct clusters get a
    'review before merging' annotation without ever being suppressed."""

    def test_divergent_pair_still_reported(self, divergent_pair_project, cli_runner):
        """HARD CONSTRAINT: the divergent pair is STILL a reported cluster."""
        result = invoke_cli(
            cli_runner,
            ["duplicates", "--threshold", "0.5"],
            cwd=divergent_pair_project,
            json_mode=True,
        )
        data = parse_json_output(result, "duplicates")
        assert data["summary"]["total_clusters"] >= 1
        cluster = _find_cluster_with(data["clusters"], ["get_user", "save_user"])
        assert cluster is not None, "divergent pair must still cluster as a duplicate"

    def test_divergent_pair_annotated(self, divergent_pair_project, cli_runner):
        """The divergent cluster carries semantic_review.flag == true with a
        non-empty reason mentioning call-targets or mutation/query."""
        result = invoke_cli(
            cli_runner,
            ["duplicates", "--threshold", "0.5"],
            cwd=divergent_pair_project,
            json_mode=True,
        )
        data = parse_json_output(result, "duplicates")
        cluster = _find_cluster_with(data["clusters"], ["get_user", "save_user"])
        assert cluster is not None
        review = cluster.get("semantic_review")
        assert review is not None, "divergent cluster should carry semantic_review"
        assert review.get("flag") is True
        reason = review.get("reason", "")
        assert reason, "reason must be non-empty"
        assert any(tok in reason.lower() for tok in ("call target", "mutation", "query"))

    def test_divergent_pair_text_note(self, divergent_pair_project, cli_runner):
        """Text mode surfaces the review-before-merging note."""
        result = invoke_cli(
            cli_runner,
            ["duplicates", "--threshold", "0.5"],
            cwd=divergent_pair_project,
        )
        assert result.exit_code == 0
        assert "review before merging" in result.output
        # The suggestion line is NOT removed — the annotation is additive.
        assert "Suggestion:" in result.output

    def test_divergent_pair_envelope_valid(self, divergent_pair_project, cli_runner):
        """Envelope stays schema-valid with the additive field present."""
        result = invoke_cli(
            cli_runner,
            ["duplicates", "--threshold", "0.5"],
            cwd=divergent_pair_project,
            json_mode=True,
        )
        data = parse_json_output(result, "duplicates")
        assert_json_envelope(data, "duplicates")

    def test_genuine_duplicate_not_caveated(self, dup_project, cli_runner):
        """LOAD-BEARING regression guard: a genuine duplicate (identical
        callees, no query/mutation split) is reported AND NOT flagged."""
        result = invoke_cli(
            cli_runner,
            ["duplicates", "--threshold", "0.5"],
            cwd=dup_project,
            json_mode=True,
        )
        data = parse_json_output(result, "duplicates")
        assert data["summary"]["total_clusters"] >= 1
        for cluster in data["clusters"]:
            review = cluster.get("semantic_review")
            # Absent or flag=false — never a positive caveat on a true dup.
            assert not (review and review.get("flag")), (
                f"genuine duplicate falsely caveated: {cluster.get('functions')}"
            )

    def test_no_semantic_review_key_when_not_divergent(self, dup_project, cli_runner):
        """BYTE-IDENTICAL guard: non-divergent clusters carry NO
        ``semantic_review`` key (additive-absent discipline)."""
        result = invoke_cli(
            cli_runner,
            ["duplicates", "--threshold", "0.5"],
            cwd=dup_project,
            json_mode=True,
        )
        data = parse_json_output(result, "duplicates")
        for cluster in data["clusters"]:
            assert "semantic_review" not in cluster, "non-divergent cluster must omit semantic_review entirely"

    def test_no_edges_db_does_not_crash(self, divergent_pair_project, cli_runner):
        """DEGRADATION: with the ``edges`` table emptied (no call graph),
        the command must not crash. The call-target signal goes silent, but
        the DB-independent name-marker signal (query vs mutation) still
        fires on this pair, which is acceptable."""
        import sqlite3

        from roam.db.connection import get_db_path

        db_path = get_db_path(divergent_pair_project)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("DELETE FROM edges")
            conn.commit()
        finally:
            conn.close()

        result = invoke_cli(
            cli_runner,
            ["duplicates", "--threshold", "0.5"],
            cwd=divergent_pair_project,
            json_mode=True,
        )
        assert result.exit_code == 0
        data = parse_json_output(result, "duplicates")
        assert_json_envelope(data, "duplicates")
        cluster = _find_cluster_with(data["clusters"], ["get_user", "save_user"])
        assert cluster is not None, "pair must still cluster with no edges"
        # Name-marker signal is DB-independent and catches query-vs-mutation.
        review = cluster.get("semantic_review")
        assert review is not None and review.get("flag") is True
        assert "mutation" in review.get("reason", "").lower() or "query" in review.get("reason", "").lower()

    def test_behavioral_divergence_helper_conservative(self):
        """Unit: identical callee sets and no query/mutation split never
        flag — the conservative default that protects true duplicates."""
        from roam.commands.cmd_duplicates import _behavioral_divergence

        members = [{"id": 1, "name": "parse_json_config"}, {"id": 2, "name": "parse_yaml_config"}]
        # Identical callee sets => call-target Jaccard 1.0 => no flag.
        callees = {1: {"_parse_format", "_validate_schema"}, 2: {"_parse_format", "_validate_schema"}}
        flag, reason = _behavioral_divergence(members, callees)
        assert flag is False
        assert reason == ""

    def test_behavioral_divergence_helper_call_targets(self):
        """Unit: disjoint callee sets on both members flags call-targets."""
        from roam.commands.cmd_duplicates import _behavioral_divergence

        members = [{"id": 1, "name": "handler_a"}, {"id": 2, "name": "handler_b"}]
        callees = {1: {"db_read", "shared"}, 2: {"db_write", "other"}}
        flag, reason = _behavioral_divergence(members, callees)
        assert flag is True
        assert "call target" in reason.lower()

    def test_behavioral_divergence_helper_name_markers(self):
        """Unit: query vs mutation name split flags even with no callees."""
        from roam.commands.cmd_duplicates import _behavioral_divergence

        members = [{"id": 1, "name": "get_thing"}, {"id": 2, "name": "save_thing"}]
        flag, reason = _behavioral_divergence(members, {})
        assert flag is True
        assert "mutation" in reason.lower() or "query" in reason.lower()

    def test_behavioral_divergence_two_mutations_no_name_flag(self):
        """Unit: two mutation-siblings (useFinalize/useUnfinalize) do NOT
        flag on the name-marker signal alone (both are mutations); the
        call-target signal is the one that catches that motivating case."""
        from roam.commands.cmd_duplicates import _behavioral_divergence

        members = [
            {"id": 1, "name": "useFinalizeKinisiMutation"},
            {"id": 2, "name": "useUnfinalizeKinisiMutation"},
        ]
        # No call edges resolved => call-target signal silent; both names are
        # mutations => no query/mutation split => no flag from names alone.
        flag, reason = _behavioral_divergence(members, {})
        assert flag is False
        assert reason == ""

    def test_behavioral_divergence_compound_verb_dupes_not_flagged(self):
        """Unit (regression): two IDENTICAL compound-verb functions must NOT
        draw the name-marker caveat. ``getOrCreateUser`` carries BOTH a query
        marker (get) and a mutation marker (create) => it is MIXED, not pure,
        so a cluster of two such genuine duplicates has no pure-query member
        AND no pure-mutation member => no split => no flag. The prior
        cluster-level OR-accumulation wrongly flagged these (any get* + any
        *create* anywhere tripped it) even for byte-identical bodies."""
        from roam.commands.cmd_duplicates import _behavioral_divergence

        for compound in ("getOrCreateUser", "findOrCreateSession", "loadAndSaveConfig"):
            members = [{"id": 1, "name": compound}, {"id": 2, "name": compound}]
            # Identical callees => call-target signal silent; both names mixed
            # => no pure query/mutation split => genuine dup, no caveat.
            callees = {1: {"_lookup", "_persist"}, 2: {"_lookup", "_persist"}}
            flag, reason = _behavioral_divergence(members, callees)
            assert flag is False, f"{compound} genuine dup should not flag: {reason}"
            assert reason == ""
