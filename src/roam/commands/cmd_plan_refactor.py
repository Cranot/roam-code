"""Compound refactoring plan for one symbol.

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because cmd_plan_refactor is a recipe-composer (wraps
``cmd_guard`` helpers + blast-radius + risk-score + layer-analysis
into a single refactoring plan for one target symbol). When the
composed detectors expose per-finding SARIF rows, run them directly
(``roam smells --sarif``, ``roam complexity --sarif``); plan-refactor
itself returns an invocation-scoped refactor-plan envelope — not
novel per-location violations. See ``cmd_pr_prep`` for the parallel
composer disclosure pattern (W1145) + action.yml _SUPPORTED_SARIF
allowlist + W1085 composer audit + W1224-audit memo.
"""

from __future__ import annotations

import sqlite3

import click

from roam.capability import roam_capability
from roam.commands.cmd_guard import _layer_analysis, _risk_score, _trim_signature
from roam.commands.context_helpers import (
    CallerReach,
    gather_symbol_context,
    get_graph_metrics,
    get_symbol_metrics,
)
from roam.commands.context_helpers import (
    summarize_tests as _summarize_tests,
)
from roam.commands.resolve import ensure_index, find_symbol, symbol_ambiguity, symbol_not_found
from roam.db.connection import open_db
from roam.output.formatter import (
    budget_truncate,
    json_envelope,
    loc,
    resolution_disclosure,
    to_json,
)
from roam.output.metric_definitions import CALLER_METRIC_RAW

# ``_summarize_tests`` is imported from ``context_helpers`` at the top
# of this module (W856 hoist — was duplicated in cmd_guard).


def _default_target_file(source_file: str, operation: str) -> str:
    norm = (source_file or "").replace("\\", "/")
    suffix = "_refactor" if operation == "extract" else "_moved"

    if "/" in norm:
        directory, filename = norm.rsplit("/", 1)
    else:
        directory, filename = "", norm

    stem, dot, ext = filename.rpartition(".")
    if dot:
        name = f"{stem}{suffix}.{ext}"
    else:
        name = f"{filename}{suffix}.py"
    return f"{directory}/{name}" if directory else name


def _metric_summary(deltas: dict) -> dict:
    focus = (
        "health_score",
        "cycles",
        "layer_violations",
        "modularity",
        "tangle_ratio",
        "propagation_cost",
    )
    out: dict = {}
    for key in focus:
        delta = deltas.get(key)
        if not delta:
            continue
        out[key] = {
            "before": delta.get("before"),
            "after": delta.get("after"),
            "delta": delta.get("delta"),
            "direction": delta.get("direction"),
        }
    return out


def _simulation_previews(
    conn,
    sym: dict,
    operation: str,
    target_file: str,
) -> list[dict]:
    try:
        from roam.graph.builder import build_symbol_graph
        from roam.graph.simulate import (
            apply_extract,
            apply_move,
            clone_graph,
            compute_graph_metrics,
            metric_delta,
        )
    except ImportError:
        return []

    try:
        G = build_symbol_graph(conn)
    except sqlite3.Error:
        return []

    sym_id = int(sym["id"])
    if sym_id not in G:
        return []

    before = compute_graph_metrics(G)
    ops = ["extract", "move"] if operation == "auto" else [operation]
    previews: list[dict] = []

    for op in ops:
        tgt = target_file.strip() or _default_target_file(sym["file_path"], op)
        G_sim = clone_graph(G)
        if op == "extract":
            op_result = apply_extract(G_sim, sym_id, tgt)
        else:
            op_result = apply_move(G_sim, sym_id, tgt)

        after = compute_graph_metrics(G_sim)
        deltas = metric_delta(before, after)
        health_delta = int(after["health_score"] - before["health_score"])
        cycles_delta = int(after["cycles"] - before["cycles"])
        layer_delta = int(after["layer_violations"] - before["layer_violations"])
        improved = sum(1 for d in deltas.values() if d.get("direction") == "improved")
        degraded = sum(1 for d in deltas.values() if d.get("direction") == "degraded")

        score = (health_delta * 4) + (improved - degraded) - (max(0, cycles_delta) * 3) - (max(0, layer_delta) * 3)

        previews.append(
            {
                "operation": op,
                "target_file": tgt,
                "result": op_result,
                "score": int(score),
                "health_delta": health_delta,
                "cycles_delta": cycles_delta,
                "layer_violations_delta": layer_delta,
                "improved_metrics": improved,
                "degraded_metrics": degraded,
                "metrics": _metric_summary(deltas),
            },
        )

    previews.sort(
        key=lambda p: (
            -p["score"],
            -p["health_delta"],
            p["cycles_delta"],
            p["layer_violations_delta"],
            p["operation"],
        ),
    )
    return previews


def _build_steps(
    *,
    symbol_name: str,
    selected_preview: dict | None,
    risk_score: int,
    blast: dict,
    direct_test_files: int,
    total_test_files: int,
    layers: dict,
) -> list[dict]:
    steps: list[dict] = [
        {
            "title": "Capture baseline safety snapshot",
            "details": ("Record pre-change risk, architecture, and metrics so post-change regressions are measurable."),
            "command": f"roam guard {symbol_name}",
        },
    ]

    if direct_test_files <= 0:
        steps.append(
            {
                "title": "Add characterization tests before changing behavior",
                "details": "No direct covering tests were found for this symbol.",
                "command": f"roam test-map {symbol_name}",
            },
        )
    elif total_test_files < 2:
        steps.append(
            {
                "title": "Strengthen regression test breadth",
                "details": "Coverage exists but is thin for a structural refactor.",
                "command": f"roam affected-tests {symbol_name}",
            },
        )

    if int(layers.get("violation_count") or 0) > 0:
        steps.append(
            {
                "title": "Resolve existing layer violations first",
                "details": (
                    "Refactoring on top of active layer violations increases the chance of architectural drift."
                ),
                "command": f"roam layers --focus {symbol_name}",
            },
        )

    if selected_preview:
        op = selected_preview["operation"]
        target = selected_preview["target_file"]
        steps.append(
            {
                "title": f"Apply {op} refactor in small commit slices",
                "details": (f"Target file: {target}. Use staged slices to keep rollback and review bounded."),
                "command": f"roam simulate {op} {symbol_name} {target}",
            },
        )
    else:
        steps.append(
            {
                "title": "Apply incremental extract/simplify changes",
                "details": "Graph simulation is unavailable; proceed with conservative slices.",
                "command": f"roam context {symbol_name}",
            },
        )

    dependent_symbols = int(blast.get("dependent_symbols") or 0)
    dependent_files = int(blast.get("dependent_files") or 0)
    if dependent_symbols > 0:
        steps.append(
            {
                "title": "Migrate dependents and imports in bounded batches",
                "details": (
                    f"{dependent_symbols} downstream symbols in {dependent_files} files depend on this symbol."
                ),
                "command": f"roam impact {symbol_name}",
            },
        )

    if risk_score >= 60:
        steps.append(
            {
                "title": "Use compatibility shim + deprecation window",
                "details": (
                    "High risk score warrants a temporary compatibility layer to avoid abrupt downstream breakage."
                ),
                "command": "roam breaking HEAD~1..HEAD",
            },
        )

    steps.append(
        {
            "title": "Run verification gates and close-out checks",
            "details": "Validate architecture, tests, and policy gates before merge.",
            "command": "roam verify --threshold 80",
        },
    )

    for idx, step in enumerate(steps, start=1):
        step["step"] = idx
    return steps


@roam_capability(
    name="plan-refactor",
    category="refactoring",
    summary="Build an ordered refactoring plan with risk, test, and impact context",
    maturity="stable",
    mcp_expose=True,
    mcp_preset=("core", "refactor"),
    side_effect=False,
    task_required=False,
    destructive=False,
    stale_sensitive=True,
    ai_safe=True,
    requires_index=True,
)
@click.command("plan-refactor")
@click.argument("symbol")
@click.option(
    "--operation",
    default="auto",
    type=click.Choice(["auto", "extract", "move"], case_sensitive=False),
    show_default=True,
    help="Preferred structural operation. 'auto' compares extract vs move previews.",
)
@click.option(
    "--target-file",
    default="",
    help="Explicit target file path for move/extract simulation preview.",
)
@click.option(
    "--max-steps",
    default=7,
    show_default=True,
    type=int,
    help="Maximum number of plan steps to return.",
)
@click.pass_context
def plan_refactor(ctx, symbol, operation, target_file, max_steps):
    """Build an ordered refactoring plan for a symbol (use split for a file).

    Unlike ``suggest-refactoring`` (which screens for refactoring
    candidates), this command builds a detailed execution plan with
    simulation previews for a specific symbol.

    \b
    Examples:
      roam plan-refactor build_query
      roam plan-refactor parse_amount --operation extract
      roam plan-refactor handle_request --target-file src/handlers.py
      roam plan-refactor render_grid --max-steps 12

    See also ``suggest-refactoring`` (codebase-wide candidate ranking),
    ``simulate`` (architecture what-if), and ``preflight`` (blast-radius
    gate before applying the plan).

    \b
    --detail semantics (W22.3 / Pattern 3 documentation):
      The ``plan`` array is ALWAYS returned in full -- it is the
      headline output. ``--detail`` toggles auxiliary list sizes
      (tests 5 -> all, layer items 8 -> 20, simulation previews
      first-only -> all) and, in text mode, expands each step with its
      ``details`` line and ``run:`` command. This is in-place
      truncation, NOT progressive-disclosure (``strip_list_payloads``).
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0
    detail = bool(ctx.obj.get("detail", False)) if ctx.obj else False
    ensure_index()

    operation = str(operation or "auto").lower()
    test_cap = 20 if detail else 8
    layer_cap = 20 if detail else 8

    with open_db(readonly=True) as conn:
        file_target = conn.execute("SELECT path FROM files WHERE path = ?", (symbol.replace("\\", "/"),)).fetchone()
        if file_target is not None:
            import shlex

            followup = f"roam split {shlex.quote(file_target[0])}"
            verdict = f"Expected a symbol; use {followup} for this file"
            if json_mode:
                click.echo(
                    to_json(
                        json_envelope(
                            "plan-refactor",
                            summary={"verdict": verdict, "partial_success": True, "state": "not_found"},
                            next_commands=[followup],
                            **resolution_disclosure("unresolved", target=symbol),
                        )
                    )
                )
            else:
                click.echo(f"VERDICT: {verdict}")
            return
        sym = find_symbol(conn, symbol, scoped_candidates=True)
        if sym and "_scoped_candidates" in sym:
            click.echo(symbol_ambiguity("plan-refactor", symbol, sym, json_mode=json_mode))
            return
        if sym is None:
            # W1280 — Pattern-2c Convention (c): unresolved exits 0 with a
            # resolution=unresolved + partial_success disclosure so agents
            # can distinguish a name-typo from a tool/IO failure. Text
            # mode keeps the FTS suggestion list (most useful next step
            # for a human staring at a typo).
            unresolved_block = resolution_disclosure("unresolved", target=symbol or "")
            if json_mode:
                click.echo(
                    to_json(
                        json_envelope(
                            "plan-refactor",
                            budget=token_budget,
                            summary={
                                "verdict": f"Symbol '{symbol}' not found",
                                "partial_success": True,
                                "state": "not_found",
                                **unresolved_block,
                            },
                            symbol=symbol or "",
                            **unresolved_block,
                        )
                    )
                )
            else:
                click.echo(symbol_not_found(conn, symbol, json_mode=False))
            return

        # W1245 \ W1249 Pattern-2 variant-D: ``find_symbol`` stamps
        # ``_resolution_tier`` so the envelope can distinguish a fully-
        # resolved success from a degraded fuzzy-LIKE-fallback success.
        # A refactor plan built on a wrongly-resolved symbol is the
        # canonical silent-fallback anti-pattern — agents need to see
        # the disclosure on the success verdict, not just the row.
        resolution_tier = sym.get("_resolution_tier", "symbol")
        resolution_block = resolution_disclosure(resolution_tier, target=sym["qualified_name"] or sym["name"])

        context = gather_symbol_context(conn, sym, task="refactor", use_propagation=False)
        reach = CallerReach(conn, sym["id"])
        test_hits = reach.affected_tests(max_hops=8)
        tests, direct_test_files, total_test_files = _summarize_tests(test_hits, cap=test_cap)

        blast = reach.blast_radius()
        symbol_metrics = get_symbol_metrics(conn, sym["id"])
        graph_metrics = get_graph_metrics(conn, sym["id"])
        layers = _layer_analysis(conn, sym["id"], cap=layer_cap)
        risk_score, risk_level, risk_factors = _risk_score(
            blast=blast,
            symbol_metrics=symbol_metrics,
            graph_metrics=graph_metrics,
            direct_test_files=direct_test_files,
            total_test_files=total_test_files,
            layer_violation_count=layers["violation_count"],
            move_sensitive_count=layers["move_sensitive_count"],
        )

        # Performance guard: skip simulation previews on large codebases
        _MAX_SIM_SYMBOLS = 5000
        _symbol_count = conn.execute("SELECT COUNT(*) AS cnt FROM symbols").fetchone()["cnt"]
        if _symbol_count > _MAX_SIM_SYMBOLS:
            previews = []
            click.echo(
                f"NOTE: Simulation previews skipped ({_symbol_count} symbols, use smaller codebase for simulation)",
                err=True,
            )
        else:
            previews = _simulation_previews(conn, sym, operation, target_file)

    selected_preview = previews[0] if previews else None
    plan_steps = _build_steps(
        symbol_name=sym["qualified_name"] or sym["name"],
        selected_preview=selected_preview,
        risk_score=risk_score,
        blast=blast,
        direct_test_files=direct_test_files,
        total_test_files=total_test_files,
        layers=layers,
    )
    plan_steps = plan_steps[: max(1, int(max_steps))]
    for idx, step in enumerate(plan_steps, start=1):
        step["step"] = idx

    if selected_preview:
        strategy = f"{selected_preview['operation']} -> {selected_preview['target_file']}"
    else:
        strategy = "manual incremental refactor (simulation unavailable)"

    verdict = f"{risk_level} risk ({risk_score}/100), {len(plan_steps)}-step plan, strategy: {strategy}"
    # W1245 Pattern-2 variant-D: suffix the verdict when the resolver
    # succeeded through a degraded tier so LAW-6 single-line consumers
    # still see the disclosure.
    if resolution_tier == "fuzzy":
        verdict = f"{verdict} [fuzzy resolution]"

    definition = {
        "name": sym["name"],
        "qualified_name": sym["qualified_name"] or sym["name"],
        "kind": sym["kind"],
        "signature": _trim_signature(sym["signature"] if "signature" in sym.keys() else None),
        "location": loc(sym["file_path"], sym["line_start"]),
    }

    if json_mode:
        payload = json_envelope(
            "plan-refactor",
            budget=token_budget,
            summary={
                "verdict": verdict,
                "risk_score": risk_score,
                "risk_level": risk_level,
                "steps": len(plan_steps),
                "selected_strategy": strategy,
                "callers": len(context["non_test_callers"]),
                "caller_metric_definition": CALLER_METRIC_RAW,
                "callees": len(context["callees"]),
                "test_files": total_test_files,
                "dependent_symbols": int(blast.get("dependent_symbols") or 0),
                "dependent_files": int(blast.get("dependent_files") or 0),
                # W1245 Pattern-2 variant-D resolution disclosure.
                **resolution_block,
            },
            definition=definition,
            context_counts={
                "callers": len(context["non_test_callers"]),
                "callees": len(context["callees"]),
                "test_files": total_test_files,
                "direct_test_files": direct_test_files,
            },
            blast_radius=blast,
            risk={
                "score": risk_score,
                "level": risk_level,
                "factors": risk_factors,
            },
            layer_analysis={
                "current_layer": layers["current_layer"],
                "violation_count": layers["violation_count"],
                "move_sensitive_count": layers["move_sensitive_count"],
                "violations": layers["violations"],
                "move_sensitive_edges": layers["move_sensitive_edges"],
            },
            simulation_previews=previews if detail else previews[:1],
            tests=tests if detail else tests[: min(5, len(tests))],
            plan=plan_steps,
            **resolution_block,
        )
        click.echo(to_json(payload))
        return

    lines = [
        f"VERDICT: {verdict}",
        f"Refactor plan: {definition['qualified_name']} {definition['location']}",
        (
            "Context: "
            f"{len(context['non_test_callers'])} callers, "
            f"{len(context['callees'])} callees, "
            f"{direct_test_files}/{total_test_files} direct/total test files"
        ),
        (
            "Blast radius: "
            f"{int(blast.get('dependent_symbols') or 0)} symbols across "
            f"{int(blast.get('dependent_files') or 0)} files"
        ),
    ]
    if selected_preview:
        lines.append(
            "Simulation preview: "
            f"{selected_preview['operation']} -> {selected_preview['target_file']} "
            f"(health {selected_preview['health_delta']:+d}, "
            f"cycles {selected_preview['cycles_delta']:+d}, "
            f"layers {selected_preview['layer_violations_delta']:+d})",
        )

    lines.append("")
    lines.append("Steps:")
    for step in plan_steps:
        lines.append(f"{step['step']}. {step['title']}")
        if detail:
            lines.append(f"   {step['details']}")
            lines.append(f"   run: {step['command']}")
        else:
            lines.append(f"   run: {step['command']}")

    click.echo(budget_truncate("\n".join(lines), token_budget))
