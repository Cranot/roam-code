"""Find runtime hotspots — symbols with high call_count and/or high p99 latency.

Reads from the ``runtime_stats`` table (populated by ``roam ingest-trace``)
and ranks individual observations by a runtime-cost score:

    score = log10(call_count + 1) * (p99_latency_ms if known, else 1)

Optionally filters to symbols touched by a git diff so a CI step can
gate "is this PR slowing down a hot path?"

Examples
--------
    roam why-slow                         # top 20 slowest symbols
    roam why-slow --top 50                # top 50
    roam why-slow --changed               # only symbols in `git diff`
    roam why-slow --changed --base main   # vs main branch
    roam why-slow --json                  # structured output

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because why-slow outputs are invocation-scoped runtime-hotspot
aggregates (per-symbol call_count / p99_latency_ms scalars derived
from ingested traces, ranked by runtime-cost score) — not per-location
code violations. The ranking describes neutral runtime telemetry
measurement rather than defects at source coordinates; symbols
appearing on the hot-path are not findings to remediate. When SARIF-
shaped per-finding hotspot rows ARE wanted, run the dedicated detector
``roam hotspots --sarif`` (W1210) — why-slow itself is the human-
facing ranking surface. See action.yml _SUPPORTED_SARIF allowlist +
W1175-RESEARCH propagation plan + W1224-audit memo.
"""

from __future__ import annotations

import math

import click

from roam.capability import roam_capability
from roam.commands.changed_files import get_changed_files_status
from roam.commands.resolve import ensure_index
from roam.db.connection import find_project_root, open_db
from roam.output.formatter import format_table, json_envelope, loc, to_json


def _runtime_score(call_count: int, p99: float | None) -> float:
    """Rank observed latency and log volume. Use a 1 ms proxy only for missing latency."""
    if not call_count:
        return 0.0
    if p99 is None:
        p99 = 1.0
    return math.log10(call_count + 1) * p99


def _query_hotspots(conn, min_calls: int, changed_files: set[str] | None):
    """Return rows joined with symbol metadata.

    A row may have NULL symbol_id (trace name didn't resolve to an
    indexed symbol). Those still surface — the user might want to
    know about un-mapped hot paths.
    """
    rows = conn.execute(
        """
        SELECT
            rs.symbol_name AS name,
            rs.file_path AS file_path,
            rs.call_count AS call_count,
            rs.p50_latency_ms AS p50,
            rs.p99_latency_ms AS p99,
            rs.error_rate AS error_rate,
            rs.trace_source AS source,
            rs.last_seen AS last_seen,
            s.id AS symbol_id,
            s.qualified_name AS qname,
            s.line_start AS line_start,
            f.path AS resolved_path
        FROM runtime_stats rs
        LEFT JOIN symbols s ON rs.symbol_id = s.id
        LEFT JOIN files f ON s.file_id = f.id
        WHERE rs.call_count > 0 AND rs.call_count >= ?
        """,
        (min_calls,),
    ).fetchall()

    scored = []
    for r in rows:
        path = r["resolved_path"] or r["file_path"] or ""
        if changed_files is not None and path not in changed_files:
            continue
        scored.append(
            {
                "name": r["qname"] or r["name"] or "<unknown>",
                "file_path": path,
                "line_start": r["line_start"],
                "call_count": r["call_count"] or 0,
                "p50_ms": r["p50"],
                "p99_ms": r["p99"],
                "error_rate": r["error_rate"] or 0.0,
                "source": r["source"],
                "last_seen": r["last_seen"],
                "score": _runtime_score(r["call_count"] or 0, r["p99"]),
                "indexed": r["symbol_id"] is not None,
                "symbol_id": r["symbol_id"],
            }
        )

    scored.sort(key=lambda x: (-x["score"], x["file_path"], x["name"], x["source"] or ""))
    return scored


@roam_capability(
    name="why-slow",
    category="health",
    summary="Find runtime hotspots — symbols slow under real production traffic",
    maturity="stable",
    mcp_expose=True,
    mcp_preset=("core", "debug"),
    side_effect=False,
    task_required=False,
    destructive=False,
    stale_sensitive=True,
    ai_safe=True,
    requires_index=True,
)
@click.command()
@click.option("--top", default=20, type=click.IntRange(min=1), help="Limit to top <N> observations (default 20)")
@click.option("--changed", is_flag=True, help="Filter to symbols in changed files (vs base branch)")
@click.option("--base", default="HEAD~1", help="Base ref for --changed (default HEAD~1)")
@click.option("--min-calls", default=0, type=int, help="Filter out symbols below this call_count")
@click.pass_context
def why_slow(ctx, top: int, changed: bool, base: str, min_calls: int):
    """Rank runtime observations from imported traces.

    Run ``roam ingest-trace`` first with OpenTelemetry, Jaeger, Zipkin
    or generic JSON. Sources stay separate. Check unmatched rows before editing.
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    ensure_index()

    with open_db(readonly=True) as conn:
        total_traced = conn.execute("SELECT COUNT(*) FROM runtime_stats WHERE call_count > 0").fetchone()[0]

        if total_traced == 0:
            verdict = "NO RUNTIME DATA"
            message = (
                "No positive call counts. Run `roam ingest-trace <file>` "
                "with an OpenTelemetry, Jaeger, Zipkin, or generic JSON "
                "trace dump to populate runtime_stats."
            )
            if json_mode:
                click.echo(
                    to_json(
                        json_envelope(
                            "why-slow",
                            summary={"verdict": verdict, "total_traced": 0, "hotspots": 0},
                            message=message,
                            hotspots=[],
                        )
                    )
                )
                return
            click.echo(f"VERDICT: {verdict}")
            click.echo(message)
            return

        changed_files: set[str] | None = None
        if changed:
            project_root = find_project_root()
            _paths, _git_error = get_changed_files_status(project_root, commit_range=f"{base}..HEAD")
            changed_files = set(_paths)
            if not changed_files:
                if json_mode:
                    _summary: dict = {
                        "verdict": "NO CHANGES",
                        "base": base,
                        "total_traced": total_traced,
                        "hotspots": 0,
                    }
                    if _git_error is not None:
                        _summary["git_error"] = _git_error
                        _summary["state"] = _git_error
                        _summary["partial_success"] = True
                        _summary["verdict"] = f"Changed files unavailable (git error: {_git_error})"
                    click.echo(
                        to_json(
                            json_envelope(
                                "why-slow",
                                summary=_summary,
                                hotspots=[],
                            )
                        )
                    )
                    return
                if _git_error is not None:
                    click.echo(f"VERDICT: Changed files unavailable (git error: {_git_error}) vs {base}")
                else:
                    click.echo(f"VERDICT: NO CHANGES vs {base}")
                return

        eligible = _query_hotspots(conn, min_calls, changed_files)
        hotspots = eligible[:top]
        unmatched = sum(not h["indexed"] for h in eligible)
        verdict = "No runtime observations match the filters" if not hotspots else f"{len(hotspots)} HOTSPOT(S)"
        if len(eligible) > top:
            verdict += f" shown of {len(eligible)} eligible observations"
        if unmatched:
            verdict += f". {unmatched} eligible observations lack a matched symbol."

        if json_mode:
            click.echo(
                to_json(
                    json_envelope(
                        "why-slow",
                        summary={
                            "verdict": verdict,
                            "total_traced": total_traced,
                            "hotspots": len(hotspots),
                            "eligible": len(eligible),
                            "truncated": len(eligible) > top,
                            "unmatched_observations": unmatched,
                            "total_traced_definition": "Positive-count rows before filters, separate per trace source",
                            "score_definition": "log10(call_count + 1) times p99 in ms, using 1 ms for missing p99",
                            "filtered_changed": changed,
                            "min_calls": min_calls,
                        },
                        hotspots=hotspots,
                    )
                )
            )
            return

        click.echo(f"VERDICT: {verdict}")
        click.echo(f"Total runtime observations: {total_traced}")
        if changed:
            click.echo(f"Filtered to changed files vs {base}: {len(changed_files or [])}")
        click.echo()

        if not hotspots:
            return

        rows = []
        for h in hotspots:
            location = loc(h["file_path"], h["line_start"]) if h["line_start"] else h["file_path"]
            p99 = f"{h['p99_ms']:.1f}ms" if h["p99_ms"] is not None else "unknown"
            err = f"{h['error_rate'] * 100:.1f}%" if h["error_rate"] else "0%"
            rows.append(
                [
                    h["name"][:40],
                    h["source"] or "-",
                    "yes" if h["indexed"] else "no",
                    f"{h['call_count']:,}",
                    p99,
                    err,
                    f"{h['score']:.1f}",
                    location[:40] if location else "",
                ]
            )
        click.echo(format_table(["Symbol", "Source", "Indexed", "Calls", "p99", "Errs", "Score", "Location"], rows))
