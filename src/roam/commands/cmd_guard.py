"""Sub-agent preflight bundle for a symbol.

`roam guard` is a compact, CLI-first context packet for sub-agents that
cannot call MCP tools directly. It intentionally focuses on the minimum set
needed before editing:
- definition/signature
- 1-hop callers/callees
- covering test files
- breaking-change risk score
- layer-violation signals

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because guard is a setup/workflow command — its output is an
invocation-scoped pre-edit context packet (definition + 1-hop neighbors
+ covering tests + risk score + layer signals for a single target
symbol) bundled for downstream sub-agents, not per-location code
violations. The underlying signals (risk score, layer warnings) are
already surfaced by sibling SARIF-producing detectors when the agent
wants per-finding rows; guard composes them into a single editor-
context envelope. See ``cmd_index_bundle`` for the parallel
setup/state disclosure pattern (W1180) + action.yml _SUPPORTED_SARIF
allowlist + W1175-RESEARCH propagation plan + W1224-audit memo.
"""

from __future__ import annotations

import sqlite3

import click

from roam.capability import roam_capability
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
from roam.db.connection import batched_in, open_db
from roam.output.formatter import (
    abbrev_kind,
    budget_truncate,
    json_envelope,
    loc,
    resolution_disclosure,
    to_json,
)
from roam.output.metric_definitions import CALLER_METRIC_RAW, COGNITIVE_COMPLEXITY_DEFINITION

_DEFAULT_CALLER_CAP = 8
_DEFAULT_CALLEE_CAP = 8
_DEFAULT_TEST_CAP = 8
_DEFAULT_LAYER_CAP = 6

_DETAIL_CALLER_CAP = 15
_DETAIL_CALLEE_CAP = 15
_DETAIL_TEST_CAP = 20
_DETAIL_LAYER_CAP = 20


def _risk_level(score: int) -> str:
    if score >= 80:
        return "CRITICAL"
    if score >= 60:
        return "HIGH"
    if score >= 35:
        return "MEDIUM"
    return "LOW"


def _trim_signature(signature: str | None, max_len: int = 140) -> str:
    if not signature:
        return ""
    sig = str(signature).strip()
    if len(sig) <= max_len:
        return sig
    return sig[: max_len - 3] + "..."


def _to_edge_item(row) -> dict:
    return {
        "name": row["name"],
        "kind": row["kind"],
        "location": loc(row["file_path"], row["line_start"]),
        "edge_kind": row["edge_kind"] or "",
    }


def _guard_settings(ctx) -> tuple[bool, bool, int, int, int, int, int]:
    """Extract mode flags and list caps from the Click context.

    Centralizing the ternary defaults keeps ``guard`` focused on risk
    assessment rather than CLI plumbing.
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    detail = ctx.obj.get("detail", False) if ctx.obj else False
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0

    caller_cap = _DETAIL_CALLER_CAP if detail else _DEFAULT_CALLER_CAP
    callee_cap = _DETAIL_CALLEE_CAP if detail else _DEFAULT_CALLEE_CAP
    test_cap = _DETAIL_TEST_CAP if detail else _DEFAULT_TEST_CAP
    layer_cap = _DETAIL_LAYER_CAP if detail else _DEFAULT_LAYER_CAP
    return json_mode, detail, token_budget, caller_cap, callee_cap, test_cap, layer_cap


def _handle_unresolved_guard(conn, name: str, json_mode: bool) -> str:
    """Emit the not-found envelope for ``roam guard``.

    Isolates the JSON/text branch so ``guard`` can focus on the resolved-
    symbol path.
    """
    unresolved_block = resolution_disclosure("unresolved", target=name or "")
    if json_mode:
        return to_json(
            json_envelope(
                "guard",
                summary={
                    "verdict": f"Symbol '{name}' not found",
                    "partial_success": True,
                    "state": "not_found",
                    **unresolved_block,
                },
                symbol=name or "",
                **unresolved_block,
            )
        )
    return symbol_not_found(conn, name, json_mode=False)


def _collect_risk_signals_within_caps(
    conn,
    sym: dict,
    task: str,
    caller_cap: int,
    callee_cap: int,
    test_cap: int,
    layer_cap: int,
) -> dict:
    """Gather risk-relevant signals for a symbol while respecting output caps.

    This helper owns the trade-off between signal completeness and envelope
    budget: every list is capped at the call site so downstream scoring and
    formatting receive bounded input.
    """
    context = gather_symbol_context(conn, sym, task=task, use_propagation=False)
    callers = [_to_edge_item(r) for r in context["non_test_callers"][:caller_cap]]
    callees = [_to_edge_item(r) for r in context["callees"][:callee_cap]]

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
    return {
        "context": context,
        "callers": callers,
        "callees": callees,
        "tests": tests,
        "direct_test_files": direct_test_files,
        "total_test_files": total_test_files,
        "blast": blast,
        "symbol_metrics": symbol_metrics,
        "graph_metrics": graph_metrics,
        "layers": layers,
        "risk_score": risk_score,
        "risk_level": risk_level,
        "risk_factors": risk_factors,
    }


def _format_guard_text(
    sym: dict,
    definition: dict,
    risk_score: int,
    risk_level: str,
    signal_summary: list[str],
    context: dict,
    callers: list[dict],
    callees: list[dict],
    tests: list[dict],
    layers: dict,
    blast: dict,
    direct_test_files: int,
    total_test_files: int,
    token_budget: int,
) -> str:
    """Render the human-readable GUARD report within the token budget.

    This helper owns the trade-off between human-readable detail and the
    sub-agent token budget: every section is emitted, then the whole block
    is truncated to fit.
    """
    lines = []
    lines.append(
        f"GUARD: {abbrev_kind(sym['kind'])} {sym['qualified_name'] or sym['name']} "
        f"{loc(sym['file_path'], sym['line_start'])}"
    )
    if definition["signature"]:
        lines.append(f"Signature: {definition['signature']}")
    lines.append(f"Risk: {risk_score}/100 [{risk_level}]")
    lines.append(
        "Signals: "
        f"blast={blast['dependent_symbols']} syms/{blast['dependent_files']} files, "
        f"tests={direct_test_files} direct/{total_test_files} total, "
        f"layers={layers['violation_count']} violations"
    )

    lines.append("")
    lines.append(f"Callers ({len(context['non_test_callers'])}, showing {len(callers)}):")
    if callers:
        for c in callers:
            edge = f" [{c['edge_kind']}]" if c["edge_kind"] else ""
            lines.append(f"  - {abbrev_kind(c['kind'])} {c['name']} {c['location']}{edge}")
    else:
        lines.append("  - (none)")

    lines.append("")
    lines.append(f"Callees ({len(context['callees'])}, showing {len(callees)}):")
    if callees:
        for c in callees:
            edge = f" [{c['edge_kind']}]" if c["edge_kind"] else ""
            lines.append(f"  - {abbrev_kind(c['kind'])} {c['name']} {c['location']}{edge}")
    else:
        lines.append("  - (none)")

    lines.append("")
    lines.append(f"Tests ({total_test_files}, showing {len(tests)}):")
    if tests:
        for t in tests:
            via = f" via {t['via']}" if t.get("via") else ""
            lines.append(f"  - {t['kind']} {t['file']} ({t['hops']} hops{via})")
    else:
        lines.append("  - (none found)")

    lines.append("")
    layer_line = "Layer analysis:"
    if layers["current_layer"] is not None:
        layer_line += f" current=L{layers['current_layer']}"
    layer_line += f", violations={layers['violation_count']}, move-sensitive={layers['move_sensitive_count']}"
    lines.append(layer_line)
    for v in layers["violations"]:
        lines.append(
            f"  - violation: {v['source']} L{v['source_layer']} -> "
            f"{v['target']} L{v['target_layer']} (dist={v['layer_distance']})"
        )
    if not layers["violations"]:
        lines.append("  - violations: (none)")

    output = "\n".join(lines)
    return budget_truncate(output, token_budget)


# ``_summarize_tests`` is imported from ``context_helpers`` at the top
# of this module (W856 hoist — was duplicated in cmd_plan_refactor).


def _risk_score(
    blast: dict,
    symbol_metrics: dict | None,
    graph_metrics: dict | None,
    direct_test_files: int,
    total_test_files: int,
    layer_violation_count: int,
    move_sensitive_count: int,
) -> tuple[int, str, dict]:
    """Compute a compact 0-100 breaking-change risk score.

    The score is intentionally conservative and front-loads blast radius and
    missing tests, because those are the highest-value pre-edit signals for
    sub-agent workflows.
    """
    dep_syms = int(blast.get("dependent_symbols", 0) or 0)
    dep_files = int(blast.get("dependent_files", 0) or 0)
    blast_component = min(45.0, dep_syms * 1.2 + dep_files * 2.5)

    cc = float((symbol_metrics or {}).get("cognitive_complexity") or 0.0)
    nesting = float((symbol_metrics or {}).get("nesting_depth") or 0.0)
    complexity_component = min(18.0, (cc * 0.7) + (nesting * 1.8))

    in_deg = float((graph_metrics or {}).get("in_degree") or 0.0)
    out_deg = float((graph_metrics or {}).get("out_degree") or 0.0)
    bw = float((graph_metrics or {}).get("betweenness") or 0.0)
    centrality_component = min(12.0, (in_deg * 0.9) + (out_deg * 0.4) + (bw * 120.0))

    if total_test_files <= 0:
        test_component = 12.0
    elif direct_test_files <= 0:
        test_component = 7.0
    elif total_test_files < 2:
        test_component = 4.0
    else:
        test_component = 0.0

    layer_component = min(13.0, layer_violation_count * 5.0 + move_sensitive_count * 1.5)

    score = int(round(blast_component + complexity_component + centrality_component + test_component + layer_component))
    score = max(0, min(100, score))

    level = _risk_level(score)
    factors = {
        "blast": round(blast_component, 1),
        "complexity": round(complexity_component, 1),
        "centrality": round(centrality_component, 1),
        "test_gap": round(test_component, 1),
        "layers": round(layer_component, 1),
    }
    return score, level, factors


def _layer_analysis(conn, symbol_id: int, cap: int) -> dict:
    """Collect layer violations and move-sensitive edges for a symbol."""
    try:
        from networkx import NetworkXException

        from roam.graph.builder import build_symbol_graph
        from roam.graph.layers import detect_layers, find_violations
    except ImportError:
        return {
            "current_layer": None,
            "violation_count": 0,
            "violations": [],
            "move_sensitive_count": 0,
            "move_sensitive_edges": [],
        }

    try:
        G = build_symbol_graph(conn)
    except sqlite3.Error:
        return {
            "current_layer": None,
            "violation_count": 0,
            "violations": [],
            "move_sensitive_count": 0,
            "move_sensitive_edges": [],
        }

    if symbol_id not in G:
        return {
            "current_layer": None,
            "violation_count": 0,
            "violations": [],
            "move_sensitive_count": 0,
            "move_sensitive_edges": [],
        }

    try:
        layers = detect_layers(G)
        violations = find_violations(G, layers)
    except NetworkXException:
        return {
            "current_layer": None,
            "violation_count": 0,
            "violations": [],
            "move_sensitive_count": 0,
            "move_sensitive_edges": [],
        }

    current_layer = layers.get(symbol_id)

    # Existing formal violations involving this symbol.
    relevant_violations = [v for v in violations if v["source"] == symbol_id or v["target"] == symbol_id]
    lookup = {}
    if relevant_violations:
        ids = sorted({v["source"] for v in relevant_violations} | {v["target"] for v in relevant_violations})
        for r in batched_in(
            conn,
            "SELECT s.id, s.name, s.kind, s.line_start, f.path as file_path "
            "FROM symbols s JOIN files f ON s.file_id = f.id "
            "WHERE s.id IN ({ph})",
            ids,
        ):
            lookup[r["id"]] = dict(r)

    formatted_violations = []
    for v in relevant_violations[:cap]:
        src = lookup.get(v["source"], {})
        tgt = lookup.get(v["target"], {})
        formatted_violations.append(
            {
                "source": src.get("name", f"id={v['source']}"),
                "source_kind": src.get("kind", ""),
                "source_layer": v["source_layer"],
                "target": tgt.get("name", f"id={v['target']}"),
                "target_kind": tgt.get("kind", ""),
                "target_layer": v["target_layer"],
                "layer_distance": v["layer_distance"],
                "location": loc(src.get("file_path", ""), src.get("line_start")),
            }
        )

    # Move-sensitive edges: any edge touching this symbol that crosses >1 layer.
    move_edges = []
    seen = set()
    for src, tgt in list(G.out_edges(symbol_id)) + list(G.in_edges(symbol_id)):
        if (src, tgt) in seen:
            continue
        seen.add((src, tgt))

        src_layer = layers.get(src)
        tgt_layer = layers.get(tgt)
        if src_layer is None or tgt_layer is None:
            continue

        distance = abs(src_layer - tgt_layer)
        if distance <= 1:
            continue

        src_node = G.nodes.get(src, {})
        tgt_node = G.nodes.get(tgt, {})
        edge_kind = (G.edges.get((src, tgt), {}) or {}).get("kind", "")

        move_edges.append(
            {
                "direction": "outgoing" if src == symbol_id else "incoming",
                "source": src_node.get("name", f"id={src}"),
                "source_layer": src_layer,
                "target": tgt_node.get("name", f"id={tgt}"),
                "target_layer": tgt_layer,
                "edge_kind": edge_kind,
                "layer_distance": distance,
            }
        )

    move_edges.sort(
        key=lambda e: (-e["layer_distance"], e["direction"], e["source"], e["target"]),
    )

    return {
        "current_layer": current_layer,
        "violation_count": len(relevant_violations),
        "violations": formatted_violations,
        "move_sensitive_count": len(move_edges),
        "move_sensitive_edges": move_edges[:cap],
    }


@roam_capability(
    name="guard",
    category="workflow",
    summary="Check breaking-change risk for a symbol before editing",
    maturity="stable",
    mcp_expose=True,
    mcp_preset=("core",),
    side_effect=False,
    task_required=False,
    destructive=False,
    stale_sensitive=True,
    ai_safe=True,
    requires_index=True,
)
@click.command("guard")
@click.argument("name", metavar="SYMBOL")
@click.pass_context
def guard(ctx, name):
    """Check breaking-change risk for SYMBOL before editing.

    SYMBOL is a symbol identifier (bare name or qualified name).

    Returns a 0-100 risk score with component breakdown (blast radius,
    complexity, centrality, test gap, layer analysis) plus caller/callee
    lists and covering tests -- all within a ~2K token budget.

    Unlike ``preflight`` (which handles files/staged changes and adds
    coupling, convention, and fitness checks), this command provides
    deeper per-symbol analysis with a quantified risk score and
    move-sensitive edge detection.

    \b
    --detail semantics (W22.3 / Pattern 3 documentation):
      Default mode trims caller/callee/test/layer lists to 8/8/8/6 items
      so the envelope stays under the ~2K-token sub-agent budget.
      ``--detail`` raises the caps to 15/15/20/20 but keeps the same
      schema. This is in-place truncation, NOT progressive-disclosure
      (``strip_list_payloads``). Counts in summary always reflect the
      untruncated totals.
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    detail = ctx.obj.get("detail", False) if ctx.obj else False
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0

    caller_cap = _DETAIL_CALLER_CAP if detail else _DEFAULT_CALLER_CAP
    callee_cap = _DETAIL_CALLEE_CAP if detail else _DEFAULT_CALLEE_CAP
    test_cap = _DETAIL_TEST_CAP if detail else _DEFAULT_TEST_CAP
    layer_cap = _DETAIL_LAYER_CAP if detail else _DEFAULT_LAYER_CAP

    ensure_index()

    with open_db(readonly=True) as conn:
        sym = find_symbol(conn, name, scoped_candidates=True)
        if sym and "_scoped_candidates" in sym:
            click.echo(symbol_ambiguity("guard", name, sym, json_mode=json_mode))
            return
        if sym is None:
            click.echo(_handle_unresolved_guard(conn, name, json_mode))
            return

        # W1245 \ W1249 Pattern-2 variant-D: ``find_symbol`` stamps
        # ``_resolution_tier`` so the envelope can distinguish a fully-
        # resolved success from a degraded fuzzy-LIKE-fallback that may
        # have landed on a different symbol. Surfaced on summary + top-
        # level + verdict suffix per the W1244 cmd_diagnose template.
        resolution_tier = sym.get("_resolution_tier", "symbol")
        resolution_block = resolution_disclosure(resolution_tier, target=sym["qualified_name"] or sym["name"])

        signals = _collect_risk_signals_within_caps(
            conn,
            sym,
            task="review",
            caller_cap=caller_cap,
            callee_cap=callee_cap,
            test_cap=test_cap,
            layer_cap=layer_cap,
        )
        context = signals["context"]
        callers = signals["callers"]
        callees = signals["callees"]
        tests = signals["tests"]
        direct_test_files = signals["direct_test_files"]
        total_test_files = signals["total_test_files"]
        blast = signals["blast"]
        symbol_metrics = signals["symbol_metrics"]
        graph_metrics = signals["graph_metrics"]
        layers = signals["layers"]
        risk_score = signals["risk_score"]
        risk_level = signals["risk_level"]
        risk_factors = signals["risk_factors"]

        # Keep deterministic ordering for signal summary.
        major_factors = sorted(
            risk_factors.items(),
            key=lambda item: (-item[1], item[0]),
        )
        signal_summary = [f"{k}={v:.1f}" for k, v in major_factors[:3] if v > 0]
        verdict = f"{risk_level} breaking-change risk ({risk_score}/100) for {sym['qualified_name'] or sym['name']}"
        # W1245 Pattern-2 variant-D: suffix the verdict when the resolver
        # succeeded through a degraded tier so LAW-6 single-line consumers
        # still see the disclosure.
        if resolution_tier == "fuzzy":
            verdict = f"{verdict} [fuzzy resolution]"

        definition = {
            "name": sym["name"],
            "qualified_name": sym["qualified_name"] or sym["name"],
            "kind": sym["kind"],
            "signature": _trim_signature(sym["signature"]),
            "location": loc(sym["file_path"], sym["line_start"]),
            "layer": layers["current_layer"],
        }

        if json_mode:
            payload = json_envelope(
                "guard",
                summary={
                    "verdict": verdict,
                    "risk_score": risk_score,
                    "risk_level": risk_level,
                    "callers": len(context["non_test_callers"]),
                    "caller_metric_definition": CALLER_METRIC_RAW,
                    "callees": len(context["callees"]),
                    "test_files": total_test_files,
                    "layer_violations": layers["violation_count"],
                    "move_sensitive_edges": layers["move_sensitive_count"],
                    "signals": signal_summary,
                    # W1298 Pattern-3a: ``metrics.symbol`` carries raw
                    # cognitive_complexity from symbol_metrics. Risk score
                    # uses it as one of five components but the raw value
                    # still escapes the envelope — disclose the scorer.
                    "complexity_definition": COGNITIVE_COMPLEXITY_DEFINITION,
                    # W1245 Pattern-2 variant-D resolution disclosure.
                    **resolution_block,
                },
                budget=token_budget,
                definition=definition,
                callers=callers,
                callees=callees,
                tests=tests,
                blast_radius=blast,
                metrics={
                    "symbol": symbol_metrics or {},
                    "graph": graph_metrics or {},
                },
                risk={
                    "score": risk_score,
                    "level": risk_level,
                    "factors": risk_factors,
                },
                layer_analysis={
                    "current_layer": layers["current_layer"],
                    "violation_count": layers["violation_count"],
                    "violations": layers["violations"],
                    "move_sensitive_count": layers["move_sensitive_count"],
                    "move_sensitive_edges": layers["move_sensitive_edges"],
                },
                **resolution_block,
            )
            click.echo(to_json(payload))
            return

        click.echo(
            _format_guard_text(
                sym=sym,
                definition=definition,
                risk_score=risk_score,
                risk_level=risk_level,
                signal_summary=signal_summary,
                context=context,
                callers=callers,
                callees=callees,
                tests=tests,
                layers=layers,
                blast=blast,
                direct_test_files=direct_test_files,
                total_test_files=total_test_files,
                token_budget=token_budget,
            )
        )
