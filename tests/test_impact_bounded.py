"""Tests for bounded ``roam impact`` execution.

The dogfood corpus flagged ``impact`` as a tier-3 skip because high-fan-in
symbols (e.g. ``useThemeClasses`` with 528 callers) hit a 60s timeout. This
suite locks in three guarantees:

1. ``--max-callers N`` caps total fan-out at exactly N
2. ``--depth N`` caps BFS depth at exactly N
3. When a cap fires, the envelope reports ``truncated: true`` and
   ``partial_success: true``

See ``cmd_impact.py`` for the bounded BFS implementation.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


sys.path.insert(0, str(Path(__file__).parent))
from conftest import (  # noqa: E402  — relative-to-tests-dir import after sys.path mutation
    git_init,
    index_in_process,
    invoke_cli,
    parse_json_output,
)

# ---------------------------------------------------------------------------
# Click 8.2+ removed CliRunner(mix_stderr=...) — mirror the override the
# main exploration tests use so stdout-only assertions still parse cleanly.
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_runner():
    runner = CliRunner()
    return runner


# ---------------------------------------------------------------------------
# Fixtures — high-fan-in and deep-chain projects
# ---------------------------------------------------------------------------


@pytest.fixture
def high_fan_in_project(tmp_path):
    """Project with one symbol called by 100 distinct callers.

    Mirrors the ``useThemeClasses`` pattern (1 hub, many consumers) that
    caused the 60s timeout in the dogfood corpus.
    """
    proj = tmp_path / "high_fan_in"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")
    src = proj / "src"
    src.mkdir()

    # The hub symbol.
    (src / "hub.py").write_text("def hub():\n    return 42\n")

    # 100 caller files, each with a function that calls hub().
    callers_dir = src / "callers"
    callers_dir.mkdir()
    (callers_dir / "__init__.py").write_text("")
    for i in range(100):
        (callers_dir / f"caller_{i:03d}.py").write_text(
            f"from hub import hub\n\ndef caller_{i:03d}():\n    return hub()\n"
        )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"index failed:\n{out}"
    return proj


@pytest.fixture
def over_cap_project(tmp_path):
    """Project with one hub called by 120 distinct callers (> the default
    --max-callers 100 cap).

    Used by the W335/W342 Pattern-3a parity test: with > 100 callers the
    default-cap impact run truncates the DISPLAYED list but must report the
    same uncapped total as preflight's blast-radius gate.
    """
    proj = tmp_path / "over_cap"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")
    src = proj / "src"
    src.mkdir()

    (src / "hub.py").write_text("def hub():\n    return 42\n")

    callers_dir = src / "callers"
    callers_dir.mkdir()
    (callers_dir / "__init__.py").write_text("")
    for i in range(120):
        (callers_dir / f"caller_{i:03d}.py").write_text(
            f"from hub import hub\n\ndef caller_{i:03d}():\n    return hub()\n"
        )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"index failed:\n{out}"
    return proj


@pytest.fixture
def deep_chain_project(tmp_path):
    """Project with a 5-level call chain: f0 <- f1 <- f2 <- f3 <- f4 <- f5.

    Each f{n} calls f{n-1}, so the reverse-graph descendants of f0 form a
    chain of length 5.
    """
    proj = tmp_path / "deep_chain"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")
    src = proj / "src"
    src.mkdir()

    # f0 — the leaf at the bottom; everything else eventually calls it.
    (src / "chain.py").write_text(
        "def f0():\n"
        "    return 0\n"
        "\n"
        "def f1():\n"
        "    return f0()\n"
        "\n"
        "def f2():\n"
        "    return f1()\n"
        "\n"
        "def f3():\n"
        "    return f2()\n"
        "\n"
        "def f4():\n"
        "    return f3()\n"
        "\n"
        "def f5():\n"
        "    return f4()\n"
    )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"index failed:\n{out}"
    return proj


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_impact_respects_max_callers(cli_runner, high_fan_in_project, monkeypatch):
    """With 100 callers, ``--max-callers 10`` caps the DISPLAYED list at 10
    but reports the HONEST uncapped total and flags truncation.

    W335/W342 Pattern-3a — the cap is now a DISPLAY cap only. ``displayed``
    holds the bounded subset (<=10); ``affected_symbols`` / ``total`` hold the
    true uncapped count (100) so impact agrees with preflight's blast gate.
    """
    monkeypatch.chdir(high_fan_in_project)
    result = invoke_cli(
        cli_runner,
        ["impact", "hub", "--max-callers", "10", "--depth", "10"],
        cwd=high_fan_in_project,
        json_mode=True,
    )
    data = parse_json_output(result, "impact")
    summary = data["summary"]

    # The DISPLAY cap is on listed dependents (BFS frontier nodes). 10 holds.
    assert summary["displayed"] <= 10, (
        f"Expected <=10 DISPLAYED symbols under --max-callers 10, got {summary['displayed']}"
    )
    # W335/W342 — the reported COUNT is the honest uncapped total (100 callers).
    assert summary["affected_symbols"] == 100, (
        f"Expected honest uncapped total of 100 affected symbols, got {summary['affected_symbols']}"
    )
    assert summary["affected_symbols_total"] == 100
    assert summary["total"] == 100
    assert summary["cap_applied"] is True
    # Truncation flags must fire — there are 100 real callers, far more
    # than the cap.
    assert summary["truncated"] is True
    assert summary["partial_success"] is True
    # State must explicitly name which cap fired.
    assert summary["state"] == "caller_cap"


def test_impact_depth_limit(cli_runner, deep_chain_project, monkeypatch):
    """With a 5-deep chain anchored on ``f0``, ``--depth 2`` limits the
    DISPLAYED traversal to callers reachable within 2 reverse hops.

    W335/W342 Pattern-3a — ``--depth`` is a traversal/display cap, so the
    bounded run's ``displayed`` count drops, while ``affected_symbols`` /
    ``total`` stay the honest uncapped reach (== preflight's gate). This
    test now checks the DISPLAYED count for the cap behavior and asserts the
    reported total is depth-independent.
    """
    monkeypatch.chdir(deep_chain_project)
    # Unbounded baseline first — at most 5 dependents (f1..f5).
    full_result = invoke_cli(
        cli_runner,
        ["impact", "f0", "--depth", "10", "--max-callers", "0"],
        cwd=deep_chain_project,
        json_mode=True,
    )
    full_data = parse_json_output(full_result, "impact")
    full_count = full_data["summary"]["affected_symbols"]

    # Now bounded at depth 2 — the DISPLAYED subset should be strictly less
    # than full reach (assuming the chain extracts > 2 levels of callers,
    # which is the whole point of the deep-chain fixture).
    bounded_result = invoke_cli(
        cli_runner,
        ["impact", "f0", "--depth", "2", "--max-callers", "0"],
        cwd=deep_chain_project,
        json_mode=True,
    )
    bounded_data = parse_json_output(bounded_result, "impact")
    bounded_summary = bounded_data["summary"]
    bounded_displayed = bounded_summary["displayed"]

    # Sanity: full reach should be > 2 for the fixture to exercise depth.
    assert full_count >= 3, (
        f"Fixture should produce >=3 reverse-graph dependents at f0; "
        f"got {full_count}. Adjust the fixture if the parser changed."
    )
    # Bounded DISPLAY must respect depth=2 — at most 2 hops of dependents.
    assert bounded_displayed <= 2, f"Expected <=2 DISPLAYED dependents at --depth 2, got {bounded_displayed}"
    assert bounded_displayed < full_count
    # W335/W342 — the reported total is HONEST + depth-independent: the
    # depth-2 run still reports the full uncapped reach, and discloses the cap.
    assert bounded_summary["affected_symbols"] == full_count, (
        f"Reported total must be depth-independent (honest uncapped reach); "
        f"got {bounded_summary['affected_symbols']} vs full {full_count}"
    )
    assert bounded_summary["cap_applied"] is True
    assert bounded_summary["total"] == full_count


def test_weighted_impact_not_truncated_to_zero_on_real_data(cli_runner, high_fan_in_project, monkeypatch):
    """W336 — ``weighted_impact`` must be > 0 whenever there are real
    affected symbols.

    Two bugs combined to silently zero this metric:

    1. The unconditional ``round(weighted_impact, 4)`` truncated legitimate
       small per-node PageRank sums (1e-5 to 1e-3 range on multi-thousand
       node graphs) down to 0.0.
    2. The bare ``except Exception`` around the ``nx.pagerank`` call
       silently swallowed ``ImportError`` when scipy/numpy weren't
       installed, leaving ``ppr = {}`` so the sum was always 0.

    With 100 callers in the fixture and the bug fixed, the personalized
    PageRank sum over the affected set MUST be > 0 — either via the
    scipy/numpy path (full PageRank) or via the
    ``personalized_pagerank`` degree-based fallback.
    """
    monkeypatch.chdir(high_fan_in_project)
    result = invoke_cli(
        cli_runner,
        # Pull the full blast radius (no caller cap) so we always have
        # dependents under either backend.
        ["impact", "hub", "--depth", "10", "--max-callers", "0"],
        cwd=high_fan_in_project,
        json_mode=True,
    )
    data = parse_json_output(result, "impact")
    summary = data["summary"]

    # Sanity: there must actually be dependents — the fixture has 100
    # callers, so this fails fast if the index is broken.
    assert summary["affected_symbols"] > 0, f"Expected affected_symbols > 0 in high-fan-in fixture, got {summary}"

    # The bug — weighted_impact stayed 0 even with 100 affected symbols.
    assert summary["weighted_impact"] > 0, (
        "weighted_impact must be > 0 when there are real dependents. "
        f"Got {summary['weighted_impact']!r} with "
        f"{summary['affected_symbols']} affected_symbols. "
        "If this fails, check both the rounding precision (4 -> 6 decimals "
        "in cmd_impact.py) and the ImportError fallback for "
        "personalized_pagerank."
    )

    # The mirror at top-level must agree.
    assert data["weighted_impact"] > 0, (
        f"Top-level weighted_impact mirror must also be > 0; got {data['weighted_impact']!r}"
    )

    # Definition sidecar must still be stamped (regression guard for the
    # W331 sidecar wiring, which the round-precision fix is paired with).
    assert summary.get("weighted_impact_definition"), "weighted_impact_definition sidecar missing from summary"


def test_impact_truncation_flag(cli_runner, high_fan_in_project, monkeypatch):
    """When truncated, envelope contains ``truncated: true`` AND
    ``partial_success: true`` AND a ``state`` field naming the cap.

    The verdict string must also surface the partial-result note so
    text-only consumers see the truncation.
    """
    monkeypatch.chdir(high_fan_in_project)
    result = invoke_cli(
        cli_runner,
        ["impact", "hub", "--max-callers", "5", "--depth", "10"],
        cwd=high_fan_in_project,
        json_mode=True,
    )
    data = parse_json_output(result, "impact")
    summary = data["summary"]

    # All three flags must be present and truthy.
    assert summary.get("truncated") is True
    assert summary.get("partial_success") is True
    assert summary.get("state") in ("caller_cap", "depth_cap", "timeout"), (
        f"Expected state in (caller_cap, depth_cap, timeout), got {summary.get('state')}"
    )
    # Top-level mirrors (envelope-level consumers also see truncation).
    assert data.get("truncated") is True
    assert data.get("partial_success") is True
    # W335/W342 — verdict reports the honest total AND discloses the display
    # cap ("listing N of TOTAL ... raise --max-callers"). Concrete + imperative.
    _v = summary["verdict"].lower()
    assert "listing" in _v and "max-callers" in _v, (
        f"Verdict must disclose the display cap loudly; got {summary['verdict']!r}"
    )
    # ``limits`` block must echo what was applied.
    assert "limits" in summary
    assert summary["limits"]["max_callers"] == 5


def test_impact_total_agrees_with_preflight_over_cap(cli_runner, over_cap_project, monkeypatch):
    """W335/W342 Pattern-3a — impact's emitted TOTAL must equal preflight's
    blast-radius affected count even when the display cap fires.

    With 120 callers (> the default --max-callers 100) the DISPLAYED list is
    capped, but the reported COUNT must agree with preflight so the two
    change-safety commands never silently contradict each other. Also asserts
    the loud-truncation sentinels (cap_applied + displayed + total) and the
    affected_metric_definition sidecar are present when the cap applies.
    """
    monkeypatch.chdir(over_cap_project)

    # impact with the DEFAULT cap (--max-callers 100) — must truncate display.
    imp_result = invoke_cli(
        cli_runner,
        # depth must reach the callers (1 hop) — default depth 3 is fine, but
        # be explicit so the fixture's intent is locked.
        ["impact", "hub", "--depth", "10"],
        cwd=over_cap_project,
        json_mode=True,
    )
    imp = parse_json_output(imp_result, "impact")
    imp_summary = imp["summary"]

    # preflight on the same symbol — uncapped blast-radius gate.
    pf_result = invoke_cli(
        cli_runner,
        ["preflight", "hub"],
        cwd=over_cap_project,
        json_mode=True,
    )
    pf = parse_json_output(pf_result, "preflight")
    pf_blast = (pf.get("checks") or {}).get("blast_radius") or pf.get("blast_radius") or {}

    # --- The core parity assertion: impact total == preflight affected count.
    assert imp_summary["affected_symbols"] == pf_blast["affected_symbols"], (
        f"impact total ({imp_summary['affected_symbols']}) must equal preflight "
        f"affected_symbols ({pf_blast['affected_symbols']}) — Pattern-3a divergence"
    )
    assert imp_summary["affected_files"] == pf_blast["affected_files"], (
        f"impact total files ({imp_summary['affected_files']}) must equal preflight "
        f"affected_files ({pf_blast['affected_files']})"
    )
    # The 120 callers must actually exceed the cap so this test exercises it.
    assert imp_summary["affected_symbols"] >= 120, (
        f"Fixture should produce >=120 dependents; got {imp_summary['affected_symbols']}"
    )

    # --- Loud truncation sentinels (Pattern-1 variant-D lineage disclosure).
    assert imp_summary["cap_applied"] is True
    assert imp_summary["displayed"] == 100, (
        f"Default --max-callers 100 must cap the displayed list at 100, got {imp_summary['displayed']}"
    )
    assert imp_summary["total"] == imp_summary["affected_symbols"]
    assert imp_summary["affected_symbols_total"] == imp_summary["affected_symbols"]
    assert imp_summary["affected_files_total"] == imp_summary["affected_files"]

    # --- Pattern-3a definition sidecar present + matches the shared constant.
    from roam.output.metric_definitions import BLAST_RADIUS_AFFECTED_TOTAL

    assert imp_summary.get("affected_metric_definition") == BLAST_RADIUS_AFFECTED_TOTAL, (
        "affected_metric_definition sidecar must name the shared uncapped computation"
    )
    # Top-level mirror present too.
    assert imp["affected_symbols"] == imp_summary["affected_symbols"]
    assert imp.get("affected_metric_definition") == BLAST_RADIUS_AFFECTED_TOTAL


@pytest.mark.parametrize("external", [False, True])
def test_impact_keeps_local_callers_but_counts_only_other_files(cli_runner, tmp_path, external):
    (tmp_path / ".gitignore").write_text(".roam/\n")
    (tmp_path / "hub.py").write_text("def hub():\n    return 42\n\ndef local():\n    return hub()\n")
    if external:
        (tmp_path / "other.py").write_text("from hub import hub\n\ndef outside():\n    return hub()\n")
    git_init(tmp_path)
    output, rc = index_in_process(tmp_path)
    assert rc == 0, output

    def query(command):
        return parse_json_output(invoke_cli(cli_runner, [command, "hub"], cwd=tmp_path, json_mode=True), command)

    impact = query("impact")
    blast = query("preflight")["blast_radius"]
    summary = impact["summary"]
    assert summary["affected_symbols"] == blast["affected_symbols"] >= 1 + int(external)
    assert summary["affected_files_total"] == blast["affected_files"] == int(external)
    assert impact["affected_files"] == summary["affected_files"] == summary["displayed_files"] == int(external)
    assert [row["path"] for row in impact["affected_file_list"]] == (["other.py"] if external else [])
    assert summary["cap_applied"] is False


@pytest.mark.parametrize(
    ("limit", "extras", "state", "shown"),
    [
        (5, [], "ok", 5),
        (4, ["--timeout", "0", "--max-callers", "0"], "depth_cap", 4),
        (4, ["--timeout", "0"], "depth_cap", 4),
        (6, ["--max-callers", "5"], "ok", 5),
    ],
)
def test_depth_cap_reports_only_omitted_nodes(cli_runner, deep_chain_project, limit, extras, state, shown):
    cmd = ["impact", "f0", "--depth", str(limit), *extras]
    data = parse_json_output(invoke_cli(cli_runner, cmd, cwd=deep_chain_project, json_mode=True), "impact")
    for result in (data, data["summary"]):
        assert result["total"] == 5
        assert result["displayed"] == shown
        assert result["state"] == state
        assert result["cap_applied"] is result["truncated"] is result["partial_success"] is (shown < 5)


def test_depth_cap_handles_cycles_self_edges_and_converging_paths():
    import networkx as nx

    from roam.commands.cmd_impact import _bounded_bfs

    reverse = nx.DiGraph([(0, 0), (0, 1), (0, 2), (1, 3), (2, 3), (3, 0), (3, 2), (3, 3)])
    params = dict(max_depth=2, max_callers=3, deadline=None)
    assert _bounded_bfs(reverse, 0, **params) == ({1, 2, 3}, False, False, False)
    reverse.add_edge(3, 4)
    assert _bounded_bfs(reverse, 0, **params) == ({1, 2, 3}, False, True, False)


def test_impact_reuses_complete_walk_and_indexed_scores(cli_runner, project_factory, monkeypatch):
    from contextlib import contextmanager

    from roam.commands import cmd_impact
    from roam.graph import pagerank

    project = project_factory(
        {
            "core.py": "def payment_event(): pass\n",
            "alpha.py": "from core import payment_event\ndef first(): payment_event()\n",
            "beta.py": "from core import payment_event\ndef second(): payment_event()\n",
            "unrelated.py": "def unrelated(): pass\n",
        }
    )
    totals, rank_calls, statements = [], [], []
    original = cmd_impact._uncapped_blast_total
    open_db = cmd_impact.open_db

    @contextmanager
    def observe_db(**kwargs):
        with open_db(**kwargs) as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    def observe_walk(*args):
        totals.append(args[2])
        return original(*args)

    monkeypatch.setattr(cmd_impact, "open_db", observe_db)
    monkeypatch.setattr(cmd_impact, "_uncapped_blast_total", observe_walk)
    monkeypatch.setattr(pagerank, "compute_pagerank", lambda graph: rank_calls.append(len(graph)) or {})
    cmd = ["impact", "payment_event"]
    data = parse_json_output(invoke_cli(cli_runner, cmd, cwd=project, json_mode=True), "impact")
    text = invoke_cli(cli_runner, cmd, cwd=project).output
    assert data["total"] == 2 and data["displayed_files"] == 2
    assert "alpha.py" in text and "beta.py" in text
    assert not totals and not rank_calls
    bounded = parse_json_output(invoke_cli(cli_runner, [*cmd, "--max-callers", "1"], cwd=project, json_mode=True))
    assert len(totals) == 1 and bounded["total"] == 2 and bounded["displayed_files"] == 1
    queries = [q for q in statements if q.startswith("SELECT symbol_id, pagerank FROM graph_metrics")]
    assert len(queries) == 3 and all("WHERE symbol_id IN (" in q for q in queries)
    assert "," not in queries[-1].split(" IN (")[1]


@pytest.mark.parametrize("fail_collect", [False, True])
def test_impact_failing_total_never_promotes_a_partial_walk_to_low_risk(
    cli_runner, deep_chain_project, monkeypatch, fail_collect
):
    from roam.commands import cmd_impact

    def unavailable(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(cmd_impact, "_uncapped_blast_total", unavailable)
    if fail_collect:
        monkeypatch.setattr(cmd_impact, "_collect_dependents", unavailable)
    cmd = ["impact", "f0", "--depth", "1"]
    data = parse_json_output(invoke_cli(cli_runner, cmd, cwd=deep_chain_project, json_mode=True))
    summary = data["summary"]
    assert summary["partial_success"] is data["partial_success"] is True
    assert summary["state"] == "incomplete"
    assert summary["total_scope"] == data["total_scope"] == ("unknown" if fail_collect else "lower_bound")
    assert summary["risk_classification"] == data["risk_classification"] == "unknown"
    assert summary["displayed"] == (0 if fail_collect else 1)
    assert "unavailable" in summary["verdict"]
    assert "risk_level low" not in summary["verdict"]
    assert "uncapped" not in summary["affected_metric_definition"]
    assert "unavailable" in invoke_cli(cli_runner, cmd, cwd=deep_chain_project).output
    assert any("impact_blast_total_failed" in w for w in data["warnings_out"])


def test_impact_failed_graph_does_not_claim_a_missing_symbol(cli_runner, deep_chain_project, monkeypatch):
    from roam.commands import cmd_impact

    def unavailable(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(cmd_impact, "build_symbol_graph", unavailable)
    data = parse_json_output(invoke_cli(cli_runner, ["impact", "f0"], cwd=deep_chain_project, json_mode=True))
    assert data["summary"]["partial_success"] is data["partial_success"] is True
    assert data["summary"]["risk_classification"] == data["risk_classification"] == "unknown"
    assert "unavailable" in data["summary"]["verdict"]
    assert "risk_level low" not in data["summary"]["verdict"]


def test_impact_keeps_exact_counts_on_weighting_failure(cli_runner, deep_chain_project, monkeypatch):
    from roam.graph import pagerank

    def unavailable(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(pagerank, "personalized_pagerank", unavailable)
    cmd = ["impact", "f0", "--depth", "10"]
    data = parse_json_output(invoke_cli(cli_runner, cmd, cwd=deep_chain_project, json_mode=True))
    assert data["summary"]["partial_success"] is data["partial_success"] is True
    assert data["summary"]["risk_classification"] == "classified"
    assert data["summary"]["total_scope"] == "exact"
    assert data["total"] == 5
    assert data["summary"]["weighted_impact_scope"] == "unavailable"
    assert any("impact_personalized_pagerank_failed" in w for w in data["warnings_out"])


def test_impact_hops_hint_overrides_depth(cli_runner, deep_chain_project):
    cmd = ["impact", "f0", "--depth", "7", "--hops", "2"]
    data = parse_json_output(invoke_cli(cli_runner, cmd, cwd=deep_chain_project, json_mode=True))
    assert data["displayed"] == 2 and data["total"] == 5
    assert "raise --hops" in data["summary"]["verdict"]
    assert "--depth" not in data["summary"]["verdict"]


def test_impact_capped_registry_scan_excludes_all_graph_files(cli_runner, project_factory):
    project = project_factory(
        {
            "core.py": "def payment_event(): pass\n",
            "alpha.py": "from core import payment_event\ndef first(): payment_event()\nNAME = 'payment_event'\n",
            "beta.py": "from core import payment_event\ndef second(): payment_event()\nNAME = 'payment_event'\n",
            "registry.py": "EVENT = 'payment_event'\n",
        }
    )
    for size in (1, 2):
        cmd = ["impact", "payment_event", "--max-callers", str(size)]
        data = parse_json_output(invoke_cli(cli_runner, cmd, cwd=project, json_mode=True))
        assert data["displayed"] == size and data["total"] == 2
        assert [ref["file"] for ref in data["indirect_refs"]] == ["registry.py"]
