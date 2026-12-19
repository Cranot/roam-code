"""Tests for roam fingerprint -- Graph-Isomorphism Transfer (P4).

Covers:
1. compute_fingerprint returns a well-structured dict
2. compare_fingerprints handles same/different inputs
3. CLI command: text, compact, JSON, export, compare, help
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))
from conftest import invoke_cli

# ---------------------------------------------------------------------------
# Fixture: small project with clusters
# ---------------------------------------------------------------------------


@pytest.fixture
def fp_project(project_factory):
    return project_factory(
        {
            "api/routes.py": ("from service import handle\ndef get_users(): return handle()\ndef get_orders(): pass\n"),
            "service.py": ("from models import User\ndef handle(): return User()\n"),
            "models.py": ("class User:\n    def save(self): pass\n"),
            "utils.py": ("def format_name(n): return n.title()\n"),
        }
    )


# ---------------------------------------------------------------------------
# Unit tests: compute_fingerprint
# ---------------------------------------------------------------------------


class TestComputeFingerprint:
    def test_compute_fingerprint_returns_dict(self, fp_project, monkeypatch):
        monkeypatch.chdir(fp_project)
        from roam.db.connection import open_db
        from roam.graph.builder import build_symbol_graph
        from roam.graph.fingerprint import compute_fingerprint

        with open_db(readonly=True) as conn:
            G = build_symbol_graph(conn)
            fp = compute_fingerprint(conn, G)

        assert isinstance(fp, dict)
        assert "topology" in fp
        assert "clusters" in fp
        assert "hub_bridge_ratio" in fp
        assert "pagerank_gini" in fp
        assert "dependency_direction" in fp
        assert "antipatterns" in fp

    def test_fingerprint_has_topology(self, fp_project, monkeypatch):
        monkeypatch.chdir(fp_project)
        from roam.db.connection import open_db
        from roam.graph.builder import build_symbol_graph
        from roam.graph.fingerprint import compute_fingerprint

        with open_db(readonly=True) as conn:
            G = build_symbol_graph(conn)
            fp = compute_fingerprint(conn, G)

        topo = fp["topology"]
        assert "layers" in topo
        assert "layer_distribution" in topo
        assert "fiedler" in topo
        assert "modularity" in topo
        assert "tangle_ratio" in topo
        assert isinstance(topo["layers"], int)
        assert topo["layers"] >= 1

    def test_fingerprint_has_clusters(self, fp_project, monkeypatch):
        monkeypatch.chdir(fp_project)
        from roam.db.connection import open_db
        from roam.graph.builder import build_symbol_graph
        from roam.graph.fingerprint import compute_fingerprint

        with open_db(readonly=True) as conn:
            G = build_symbol_graph(conn)
            fp = compute_fingerprint(conn, G)

        assert isinstance(fp["clusters"], list)

    def test_fingerprint_pagerank_gini(self, fp_project, monkeypatch):
        monkeypatch.chdir(fp_project)
        from roam.db.connection import open_db
        from roam.graph.builder import build_symbol_graph
        from roam.graph.fingerprint import compute_fingerprint

        with open_db(readonly=True) as conn:
            G = build_symbol_graph(conn)
            fp = compute_fingerprint(conn, G)

        assert 0.0 <= fp["pagerank_gini"] <= 1.0

    def test_fingerprint_tangle_ratio(self, fp_project, monkeypatch):
        monkeypatch.chdir(fp_project)
        from roam.db.connection import open_db
        from roam.graph.builder import build_symbol_graph
        from roam.graph.fingerprint import compute_fingerprint

        with open_db(readonly=True) as conn:
            G = build_symbol_graph(conn)
            fp = compute_fingerprint(conn, G)

        assert 0.0 <= fp["topology"]["tangle_ratio"] <= 1.0


# ---------------------------------------------------------------------------
# Unit tests: _fast_cluster_quality (perf optimisation, output-identity guard)
# ---------------------------------------------------------------------------


class TestFastClusterQuality:
    """`_fast_cluster_quality` is the single-pass conductance/modularity
    helper that replaced the O(clusters * edges) `clusters.cluster_quality`
    call inside `compute_fingerprint`. It MUST stay byte-identical to the
    canonical helper — the fingerprint payload (per-cluster conductance +
    pattern classification + modularity) feeds the topology signature and
    the cross-repo comparison verdict, so any drift would silently corrupt
    the fingerprint hash.
    """

    def test_fast_cluster_quality_matches_canonical(self, fp_project, monkeypatch):
        """`_fast_cluster_quality` output is identical to `cluster_quality`."""
        monkeypatch.chdir(fp_project)
        from roam.db.connection import open_db
        from roam.graph.builder import build_symbol_graph
        from roam.graph.clusters import cluster_quality, detect_clusters
        from roam.graph.fingerprint import _fast_cluster_quality

        with open_db(readonly=True) as conn:
            G = build_symbol_graph(conn)
            cluster_map = detect_clusters(G)
            fast = _fast_cluster_quality(G, cluster_map)
            canonical = cluster_quality(G, cluster_map)

        # Modularity, mean conductance, and every per-cluster conductance
        # value must match exactly (same rounding, same formula).
        assert fast["modularity"] == canonical["modularity"]
        assert fast["mean_conductance"] == canonical["mean_conductance"]
        assert set(fast["per_cluster"].keys()) == set(canonical["per_cluster"].keys())
        for cid, conductance in canonical["per_cluster"].items():
            assert fast["per_cluster"][cid] == conductance, (
                f"per-cluster conductance drift for cluster {cid}: "
                f"fast={fast['per_cluster'][cid]} canonical={conductance}"
            )

    def test_fast_cluster_quality_empty_graph(self):
        """Empty graph / empty cluster map returns the zero-floor dict."""
        import networkx as nx

        from roam.graph.fingerprint import _fast_cluster_quality

        empty = _fast_cluster_quality(nx.DiGraph(), {})
        assert empty == {"modularity": 0.0, "per_cluster": {}, "mean_conductance": 0.0}

    def test_fast_cluster_quality_handles_unmapped_nodes(self):
        """A node absent from the cluster map never corrupts conductance.

        The single-pass identity (vol(S_bar) = 2*|E| - vol(S)) must hold
        even when an edge endpoint maps to no cluster — that endpoint is
        counted toward vol(S_bar) for every cluster, matching the
        canonical helper's `u in members` test being False everywhere.
        """
        import networkx as nx

        from roam.graph.clusters import cluster_quality
        from roam.graph.fingerprint import _fast_cluster_quality

        G = nx.DiGraph()
        G.add_edges_from([(1, 2), (2, 3), (3, 1), (3, 4), (4, 5), (5, 4)])
        # Node 4, 5 form a cluster; nodes 1-3 a cluster; deliberately leave
        # one node out of the map to exercise the .get() -> None path.
        cluster_map = {1: 0, 2: 0, 3: 0, 4: 1}  # node 5 unmapped
        fast = _fast_cluster_quality(G, cluster_map)
        canonical = cluster_quality(G, cluster_map)
        assert fast["modularity"] == canonical["modularity"]
        assert fast["per_cluster"] == canonical["per_cluster"]

    def test_fast_cluster_quality_surfaces_unexpected_modularity_errors(self, monkeypatch):
        """Only NetworkX partition errors are converted to the 0.0 Q-score floor."""
        import networkx as nx
        import pytest

        from roam.graph.fingerprint import _fast_cluster_quality

        def fail_modularity(*_args, **_kwargs):
            raise TypeError("unexpected modularity failure")

        monkeypatch.setattr(nx.community, "modularity", fail_modularity)
        G = nx.DiGraph()
        G.add_edge(1, 2)

        with pytest.raises(TypeError, match="unexpected modularity failure"):
            _fast_cluster_quality(G, {1: 0, 2: 0})


# ---------------------------------------------------------------------------
# Unit tests: compare_fingerprints
# ---------------------------------------------------------------------------


class TestCompareFingerprints:
    def test_compare_requires_numeric_coordinates_and_explains_saturation(self):
        from roam.graph.fingerprint import compare_fingerprints

        base = {
            "topology": {"layers": 1, "modularity": -0.1, "fiedler": 0.0, "tangle_ratio": 0.0},
            "hub_bridge_ratio": 0,
            "pagerank_gini": 0,
            "dependency_direction": "top-down",
            "antipatterns": {"god_objects": 0, "cyclic_clusters": 0},
        }
        for invalid in [None, False, "0.5", float("nan"), float("inf"), -0.1, 1.1]:
            with pytest.raises(ValueError, match="pagerank_gini"):
                compare_fingerprints(base, {**base, "pagerank_gini": invalid})
        with pytest.raises(ValueError, match="god_objects"):
            compare_fingerprints({**base, "antipatterns": {"cyclic_clusters": 0}}, base)
        same = compare_fingerprints(base, base)
        assert same["similarity"] == 1 and same["largest_contributor"] is None
        other = {**base, "antipatterns": {"god_objects": 150, "cyclic_clusters": 0}}
        result = compare_fingerprints(base, other)
        assert result["similarity"] == 0 and result["euclidean_distance"] == 1.0607
        assert result["largest_contributor"] == "god_objects"
        assert result["per_metric"]["god_objects"]["squared_distance_share"] == 1.0
        assert result["similarity_clipped"] is True

    def test_compare_fingerprints_same(self, fp_project, monkeypatch):
        """Comparing identical fingerprints should give similarity close to 1.0."""
        monkeypatch.chdir(fp_project)
        from roam.db.connection import open_db
        from roam.graph.builder import build_symbol_graph
        from roam.graph.fingerprint import compare_fingerprints, compute_fingerprint

        with open_db(readonly=True) as conn:
            G = build_symbol_graph(conn)
            fp = compute_fingerprint(conn, G)

        result = compare_fingerprints(fp, fp)
        assert result["similarity"] >= 0.99
        assert result["euclidean_distance"] < 0.01

    def test_compare_fingerprints_different(self):
        """Comparing very different fingerprints should give lower similarity."""
        from roam.graph.fingerprint import compare_fingerprints

        fp1 = {
            "topology": {
                "layers": 5,
                "modularity": 0.8,
                "fiedler": 0.5,
                "tangle_ratio": 0.0,
            },
            "hub_bridge_ratio": 0.1,
            "pagerank_gini": 0.2,
            "dependency_direction": "top-down",
            "antipatterns": {"god_objects": 0, "cyclic_clusters": 0},
        }
        fp2 = {
            "topology": {
                "layers": 15,
                "modularity": 0.1,
                "fiedler": 0.001,
                "tangle_ratio": 0.8,
            },
            "hub_bridge_ratio": 0.6,
            "pagerank_gini": 0.9,
            "dependency_direction": "bottom-up",
            "antipatterns": {"god_objects": 20, "cyclic_clusters": 10},
        }
        result = compare_fingerprints(fp1, fp2)
        assert result["similarity"] < 0.8
        assert result["euclidean_distance"] > 0.0
        assert result["direction_match"] is False


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


class TestCLIFingerprint:
    def test_compare_requires_an_export_and_preserves_existing_files(self, fp_project, monkeypatch, tmp_path):
        monkeypatch.chdir(fp_project)
        runner = CliRunner()
        baseline = tmp_path / "baseline.json"
        output = tmp_path / "output.json"
        output.write_bytes(b"keep")

        def run(*args):
            result = invoke_cli(runner, ["fingerprint", *args], cwd=fp_project, json_mode=True)
            assert result.exit_code == 0, result.output
            return json.loads(result.stdout)

        envelope = run("--export", str(baseline))
        raw = baseline.read_bytes()
        for invalid in [b"{}", json.dumps(envelope).encode(), b"broken json"]:
            baseline.write_bytes(invalid)
            result = run("--compare", str(baseline), "--export", str(output))
            assert result["summary"]["partial_success"] is True
            assert "comparison unavailable" in result["summary"]["verdict"]
            assert "comparison" not in result and "similarity_score" not in result["summary"]
            assert "topology" in result["fingerprint"]
            assert output.read_bytes() == b"keep"
        baseline.write_bytes(raw)
        result = run("--compare", str(baseline), "--export", str(output))
        assert result["summary"]["similarity_score"] == 1
        assert not result["summary"]["partial_success"]
        assert json.loads(output.read_bytes())["topology"] == json.loads(raw)["topology"]

    def test_compare_refuses_export_aliases(self, fp_project, monkeypatch, tmp_path):
        monkeypatch.chdir(fp_project)
        runner = CliRunner()
        baseline = tmp_path / "baseline.json"
        invoke_cli(runner, ["fingerprint", "--export", str(baseline)], cwd=fp_project)
        saved = json.loads(baseline.read_bytes())
        saved["topology"]["layers"] += 1
        original = json.dumps(saved).encode()
        baseline.write_bytes(original)
        alias = tmp_path / "alias.json"
        alias.hardlink_to(baseline)
        for dest in [baseline, alias]:
            result = invoke_cli(
                runner,
                ["fingerprint", "--compare", str(baseline), "--export", str(dest)],
                cwd=fp_project,
                json_mode=True,
            )
            data = json.loads(result.stdout)
            assert baseline.read_bytes() == dest.read_bytes() == original
            assert data["summary"]["partial_success"] and "comparison" not in data
            assert "different files" in " ".join(data["warnings_out"])

    def test_graph_failure_cannot_create_a_new_baseline(self, fp_project, monkeypatch, tmp_path):
        from roam.graph import builder

        monkeypatch.chdir(fp_project)
        runner = CliRunner()
        baseline = tmp_path / "snapshot.json"
        invoke_cli(runner, ["fingerprint", "--export", str(baseline)], cwd=fp_project)
        original = baseline.read_bytes()

        def fail(*_args, **_kwargs):
            raise RuntimeError("graph unavailable")

        monkeypatch.setattr(builder, "build_symbol_graph", fail)
        for flag in ["--export", "--compare"]:
            result = invoke_cli(runner, ["fingerprint", flag, str(baseline)], cwd=fp_project, json_mode=True)
            data = json.loads(result.stdout)
            assert result.exit_code == 0 and data["summary"]["partial_success"]
            assert "current topology unavailable" in data["summary"]["verdict"]
            assert "comparison" not in data and "similarity_score" not in data["summary"]
            assert baseline.read_bytes() == original

    def test_cli_fingerprint_runs(self, fp_project, monkeypatch):
        monkeypatch.chdir(fp_project)
        runner = CliRunner()
        result = invoke_cli(runner, ["fingerprint"], cwd=fp_project)
        assert result.exit_code == 0

    def test_cli_fingerprint_compact(self, fp_project, monkeypatch):
        monkeypatch.chdir(fp_project)
        runner = CliRunner()
        result = invoke_cli(runner, ["fingerprint", "--compact"], cwd=fp_project)
        assert result.exit_code == 0
        assert "fingerprint" in result.output
        assert "layers=" in result.output
        assert "mod=" in result.output

    def test_cli_fingerprint_json(self, fp_project, monkeypatch):
        monkeypatch.chdir(fp_project)
        runner = CliRunner()
        result = invoke_cli(runner, ["fingerprint"], cwd=fp_project, json_mode=True)
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["command"] == "fingerprint"
        assert "summary" in data
        assert "fingerprint" in data
        assert "verdict" in data["summary"]

    def test_cli_fingerprint_export(self, fp_project, monkeypatch, tmp_path):
        monkeypatch.chdir(fp_project)
        export_file = str(tmp_path / "fp.json")
        runner = CliRunner()
        result = invoke_cli(runner, ["fingerprint", "--export", export_file], cwd=fp_project)
        assert result.exit_code == 0
        assert os.path.exists(export_file)
        with open(export_file, encoding="utf-8") as _fh:
            data = json.loads(_fh.read())
        assert "topology" in data

    def test_cli_fingerprint_compare(self, fp_project, monkeypatch, tmp_path):
        monkeypatch.chdir(fp_project)
        # First, export a fingerprint
        export_file = str(tmp_path / "fp_compare.json")
        runner = CliRunner()
        result = invoke_cli(runner, ["fingerprint", "--export", export_file], cwd=fp_project)
        assert result.exit_code == 0

        # Then compare with it
        result = invoke_cli(runner, ["fingerprint", "--compare", export_file], cwd=fp_project)
        assert result.exit_code == 0
        assert "similar" in result.output.lower() or "COMPARISON" in result.output

    def test_fingerprint_verdict_line(self, fp_project, monkeypatch):
        monkeypatch.chdir(fp_project)
        runner = CliRunner()
        result = invoke_cli(runner, ["fingerprint"], cwd=fp_project)
        assert result.exit_code == 0
        assert result.output.startswith("VERDICT:")

    def test_fingerprint_help(self):
        runner = CliRunner()
        from roam.cli import cli

        result = runner.invoke(cli, ["fingerprint", "--help"])
        assert result.exit_code == 0
        assert "fingerprint" in result.output.lower() or "topology" in result.output.lower()


# ---------------------------------------------------------------------------
# DOG.3 — large-graph thresholds
# ---------------------------------------------------------------------------


class TestFingerprintScale:
    """The pre-v12 5,000-symbol cap rejected every realistic codebase.

    The new behaviour:
    * Up to ``_WARN_THRESHOLD_SYMBOLS`` — runs silently.
    * Between WARN and HARD — emits a stderr note, still runs.
    * Above ``_HARD_CAP_SYMBOLS`` — refuses with an actionable message.
    """

    def test_thresholds_are_sane(self):
        from roam.commands.cmd_fingerprint import (
            _HARD_CAP_SYMBOLS,
            _WARN_THRESHOLD_SYMBOLS,
        )

        assert _WARN_THRESHOLD_SYMBOLS < _HARD_CAP_SYMBOLS
        # The pre-v12 cap was 5,000 — these floors keep us from regressing.
        assert _WARN_THRESHOLD_SYMBOLS >= 10_000
        assert _HARD_CAP_SYMBOLS >= 50_000

    def test_legacy_constant_removed(self):
        """`_MAX_GRAPH_SYMBOLS` was the v11 constant — must not return."""
        from roam.commands import cmd_fingerprint

        assert not hasattr(cmd_fingerprint, "_MAX_GRAPH_SYMBOLS"), (
            "Old _MAX_GRAPH_SYMBOLS constant should not exist; use _WARN_THRESHOLD_SYMBOLS / _HARD_CAP_SYMBOLS instead."
        )


def _counterpart_plan(tmp_path, sources, targets, **options):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"sources": sources, "targets": targets, **options}), encoding="utf-8")
    return plan


def _match_plan(tmp_path, plan, *, code=0):
    result = invoke_cli(CliRunner(), ["fingerprint", "--counterparts", str(plan)], cwd=tmp_path, json_mode=True)
    assert result.exit_code == code, result.output
    return json.loads(result.stdout)


def test_counterparts_recover_renamed_procedure_and_keep_no_match(tmp_path):
    (tmp_path / "orders.prg").write_text(
        "PROCEDURE Prepare\n* cart_total ignored_col\n"
        "REPLACE rows.order_code WITH rows.vat_amount\n"
        "DO RefreshLedger\nDO PrintInvoice\nENDPROC\n"
        "PROCEDURE Unused\nRETURN journal.balance && orderCode vatAmount\nENDPROC\n"
    )
    (tmp_path / "old.php").write_text(
        "<?php\nfunction ignored() { /* orderCode vatAmount */ return 3; }\n"
        "function tooWeak($orderCode) {return $orderCode;}\n"
    )
    (tmp_path / "new.php").write_text(
        "<?php\nclass Totals {\n function recalc($orderCode,$vatAmount) {\n"
        " refreshLedger(); printInvoice(); return $orderCode + $vatAmount;\n }\n}\n"
    )
    plan = _counterpart_plan(tmp_path, ["orders.prg"], ["old.php", "new.php"])
    data = _match_plan(tmp_path, plan)
    assert data["mode"] == "counterparts"
    assert not data["summary"]["partial_success"]
    assert data["summary"]["source_procedures"] == 2 and data["summary"]["target_procedures"] == 3
    assert data["summary"]["none_found"] == 1
    match, missing = data["procedures"]
    assert missing["state"] == "none_found" and missing["candidates"] == []
    assert len(match["candidates"]) == 1
    found = match["candidates"][0]
    assert found["path"] == "new.php" and found["name"].endswith("recalc")
    assert found["line"] == 3 and found["ordered_calls"] >= 1
    hits = {h["term"]: h for h in found["evidence"]}
    assert hits["ordercode"]["source_line"] == hits["vatamount"]["target_line"] == 3
    assert "ignoredcol" not in hits
    assert not (tmp_path / ".roam/index.db").exists()
    text = invoke_cli(CliRunner(), ["fingerprint", "--counterparts", str(plan)], cwd=tmp_path)
    assert text.exit_code == 0 and "none_found" in text.output and "recalc" in text.output


def test_counterparts_tie_omission_failed_target_and_memo_identity(tmp_path):
    from tests.test_foxpro import _build_synthetic_scx_sct

    table, memo = _build_synthetic_scx_sct(
        [{"objname": "Panel", "methods": "PROCEDURE Save\nRETURN ledger.row_code + ledger.net_amount\nENDPROC\n"}]
    )
    (tmp_path / "form.scx").write_bytes(table)
    (tmp_path / "form.sct").write_bytes(memo)
    for name in ("b.ts", "a.ts"):
        (tmp_path / name).write_text(
            "export function process(rowCode:number,netAmount:number){return rowCode + netAmount}\n"
        )
    plan = _counterpart_plan(tmp_path, ["form.scx"], ["b.ts", "a.ts", "missing.ts"], limit=1)
    data = _match_plan(tmp_path, plan)
    (item,) = data["procedures"]
    assert item["line_kind"] == "method_relative" and item["name"] == "form.Panel.Save"
    assert item["memo_byte_start"] < item["memo_byte_end_exclusive"]
    assert item["state"] == "ambiguous" and item["omitted"] == 1
    assert item["candidates"][0]["path"] == "a.ts"
    assert item["candidates"][0]["evidence"][0]["source_line"] == 2
    assert data["summary"]["partial_success"] and data["unexamined"][0]["path"] == "missing.ts"
    assert data["summary"]["omitted_candidates"] == 1
    (tmp_path / "form.sct").unlink()
    unavailable = _match_plan(tmp_path, plan, code=2)
    assert unavailable["summary"]["partial_success"] and unavailable["summary"]["state"] == "unavailable"


def test_counterparts_incomplete_search_is_unknown_and_mcp_rechecks_inputs(tmp_path, monkeypatch):
    from roam.mcp_server import mcp_fingerprint

    monkeypatch.chdir(tmp_path)
    (tmp_path / "source.py").write_text("def old(invoice_net, line_key): return line_key + invoice_net\n")
    target = tmp_path / "candidate.js"
    target.write_text("function newer(invoiceNet, lineKey) { return invoiceNet + lineKey; }\n")
    plan = _counterpart_plan(tmp_path, ["source.py"], ["candidate.js"])
    first = mcp_fingerprint(counterparts=str(plan))
    assert first["procedures"][0]["state"] == "candidate"
    assert "1 lead," in first["summary"]["verdict"]
    assert "1 procedure and 1 target." in first["summary"]["verdict"]
    target.write_text("function newer() { return false; }\n")
    second = mcp_fingerprint(counterparts=str(plan))
    assert second["procedures"][0]["state"] == "none_found"
    assert first["files"] != second["files"]
    (tmp_path / "other.js").write_text("function bad(")
    _counterpart_plan(tmp_path, ["source.py"], ["candidate.js", "other.js"])
    result = _match_plan(tmp_path, plan)
    assert result["procedures"][0]["state"] == "unknown"
    assert result["summary"]["partial_success"] and result["summary"]["none_found"] == 0
    assert not (tmp_path / ".roam/index.db").exists()


@pytest.mark.parametrize("targets", [[], ["x.php", "x.php"], ["../x.php"], ["source.prg"]])
def test_counterparts_require_two_explicit_disjoint_file_lists(tmp_path, targets):
    plan = _counterpart_plan(tmp_path, ["source.prg"], targets)
    result = _match_plan(tmp_path, plan, code=2)
    assert result["summary"]["state"] == "unavailable" and result["summary"]["partial_success"]


def test_counterpart_line_references_require_code_overlap_and_correct_procedure(tmp_path):
    (tmp_path / "order.prg").write_text(
        "PROCEDURE Total\nRETURN rows.net_amount + rows.line_tax\nENDPROC\n"
        "PROCEDURE Other\nRETURN rows.net_amount + rows.line_tax\nENDPROC\n"
    )
    (tmp_path / "old.py").write_text(
        "def converter(rows, net_amount, line_tax):\n    return rows, net_amount, line_tax\n"
        "def charge(net_amount, line_tax):\n    # order.prg:2 and order.prg:1999\n    return net_amount + line_tax\n"
        "def unrelated():\n    # order.prg:2 net_amount line_tax\n    return 0\n"
        "def from_text(net_amount,line_tax):\n    return 'order.prg:2'\n"
    )
    plan = _counterpart_plan(tmp_path, ["order.prg"], ["old.py"])
    first, second = _match_plan(tmp_path, plan)["procedures"]
    assert first["candidates"][0]["name"] == "charge"
    assert first["candidates"][0]["references"] == [{"source_line": 2, "target_line": 4}]
    assert first["candidates"][1]["name"] == "converter"
    assert second["candidates"][0]["name"] == "converter"
    assert all(not c["references"] for c in second["candidates"])
    assert all(c["name"] != "unrelated" for c in first["candidates"])


def test_counterparts_duplicate_basename_and_generic_calls_do_not_decide(tmp_path):
    for sub in ("a", "b"):
        (tmp_path / sub).mkdir()
        (tmp_path / sub / "old.prg").write_text(
            "PROCEDURE Post\nRETURN invoices.line_total\nENDPROC\nPROCEDURE Generic\nRETURN LOWER(FOUND())\nENDPROC\n"
        )
    (tmp_path / "target.php").write_text(
        "<?php\nfunction total($invoices,$lineTotal){ // old.prg:2\nreturn lower(found()); }\n"
    )
    plan = _counterpart_plan(tmp_path, ["a/old.prg", "b/old.prg"], ["target.php"])
    result = _match_plan(tmp_path, plan)
    assert result["summary"]["insufficient"] == 2
    assert result["procedures"][0]["candidates"][0]["references"] == []


def test_counterparts_decline_unavailable_parser_or_missing_sources_without_confident_negative(tmp_path):
    (tmp_path / "bad.js").write_text("function bad(")
    (tmp_path / "good.js").write_text("function good(){return true}")
    plan = _counterpart_plan(tmp_path, ["good.js"], ["bad.js"])
    result = _match_plan(tmp_path, plan, code=2)
    assert result["summary"]["unknown"] == 1 and result["summary"]["none_found"] == 0
    assert result["unexamined"] == [{"side": "targets", "path": "bad.js", "reason": "unparsed"}]


def test_counterparts_distinguish_weak_overlap_stubs_and_copied_declaration(tmp_path):
    (tmp_path / "source.py").write_text(
        "def post(line_tax, net_amount): return line_tax + net_amount\n"
        "def unrelated(net_amount): return net_amount\n"
        "def stub(): pass\n"
    )
    (tmp_path / "possible.py").write_text(
        "def unrelated(net_amount, line_tax, cancelled, pending, loaded, deleted): return pending\n"
    )
    plan = _counterpart_plan(tmp_path, ["source.py"], ["possible.py"])
    data = _match_plan(tmp_path, plan)
    first, short, empty = data["procedures"]
    assert first["state"] == "weak_overlap"
    assert first["source_terms"] == 2 and first["candidates"][0]["target_terms"] == 6
    assert first["candidates"][0]["basis"] == "weak_overlap"
    assert data["summary"]["weak_overlap"] == 1
    assert data["summary"]["insufficient"] == 2
    assert short["state"] == empty["state"] == "insufficient"
    assert short["candidates"] == []
    (tmp_path / "possible.py").write_text("def renamed(line_tax, net_amount): return line_tax + net_amount\n")
    result = _match_plan(tmp_path, plan)["procedures"][0]
    assert result["state"] == "candidate" and result["candidates"][0]["basis"] == "balanced_overlap"


def test_counterparts_disclose_statement_anchors_and_unexamined_vue_scripts(tmp_path):
    (tmp_path / "legacy.prg").write_text("PROCEDURE Total\nRETURN rows.net_amount + ;\n rows.vat_amount\nENDPROC\n")
    (tmp_path / "fees.js").write_text(
        "export function* fees(netAmount,vatAmount){yield netAmount + vatAmount}\n"
        "const ops={total:(netAmount,vatAmount)=>netAmount+vatAmount};\n"
    )
    (tmp_path / "panel.vue").write_text(
        '<script src="./other.js"></script>\n<script setup>function fallback(){return true}</script>\n'
    )
    data = _match_plan(tmp_path, _counterpart_plan(tmp_path, ["legacy.prg"], ["fees.js", "panel.vue"]))
    row = data["procedures"][0]
    assert [r["name"] for r in row["candidates"]] == ["fees", "total"]
    assert row["term_lines"] == "statement_start"
    assert row["candidates"][0]["term_lines"] == "physical"
    hits = {r["term"]: r for r in row["candidates"][0]["evidence"]}
    assert hits["vatamount"]["source_line"] == 2
    assert data["unexamined"] == [{"side": "targets", "path": "panel.vue", "reason": "external_script"}]
    assert data["summary"]["partial_success"]


def test_counterpart_references_need_an_unambiguous_source_location(tmp_path):
    (tmp_path / "source.py").write_text(
        "def outer(net_amount, vat_amount):\n"
        "    def inner(net_amount, vat_amount):\n"
        "        return net_amount + vat_amount\n"
        "    return net_amount - vat_amount\n"
    )
    (tmp_path / "new.py").write_text(
        "def wrong(netAmount, vatAmount):\n    # elsewhere/source.py:4\n    return netAmount + vatAmount\n"
        "def valid(netAmount, vatAmount):\n    # source.py:3\n    return netAmount + vatAmount\n"
        'def empty():\n    """netAmount vatAmount"""\n    pass\n'
    )
    outer, inner = _match_plan(tmp_path, _counterpart_plan(tmp_path, ["source.py"], ["new.py"]))["procedures"]
    assert {item["name"] for item in outer["candidates"]} == {"wrong", "valid"}
    assert all(not c["references"] for c in outer["candidates"])
    assert inner["candidates"][0]["name"] == "valid"
    assert inner["candidates"][0]["references"] == [{"source_line": 3, "target_line": 5}]
