"""Find all consumers of a symbol: callers, importers, inheritors.

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because uses outputs are invocation-scoped consumer rankings —
not per-location violations. Editor consumers should use the JSON
envelope directly. See action.yml _SUPPORTED_SARIF allowlist
+ W1175-RESEARCH Bucket B propagation plan + W1148 audit memo.

W607-U -- Twenty-first-in-batch W607 consumer-layer arc. Direct sibling
of W607-T (cmd_impact blast-radius standalone). cmd_uses is the
direct-callers standalone — depth-1 reverse graph via SQL JOIN on edges
+ language-aware JS-family text fallback. Five substrate-call sites are
wrapped with ``_run_check(phase, fn, *args)`` so a raise becomes a
``uses_<phase>_failed:<exc_class>:<detail>`` marker via
``_w607u_warnings_out`` and the envelope still emits cleanly.

Marker family ``uses_*`` -- distinct from W607-T's ``impact_*``,
W607-S's ``diagnose_*``, W607-R's ``preflight_*``, W607-Q's ``pr_risk_*``,
etc. The marker-prefix discipline test pins this closed-enum distinction.

W907 verify-cycle check: no defensive "duplicated to avoid cycle"
docstrings added. The lazy ``import re`` inside ``_test_text_consumers``
predates this wave; it is a deferred-use import (the helper is rarely
called on non-JS-family targets), not a cycle hedge.
"""

from __future__ import annotations

import sqlite3

import click

from roam.analysis.framework_entrypoints import is_framework_entrypoint
from roam.capability import roam_capability
from roam.commands.changed_files import is_test_file
from roam.commands.resolve import _parse_file_hint, ensure_index, symbol_not_found_hint
from roam.db.connection import batched_in, find_project_root, open_db
from roam.languages import JS_FAMILY_LANGUAGES
from roam.languages.registry import get_language_for_file
from roam.observability import log_swallowed
from roam.output.formatter import (
    ENVELOPE_SCHEMA_VERSION,
    abbrev_kind,
    format_table,
    json_envelope,
    loc,
    resolution_disclosure,
    to_json,
)
from roam.output.metric_definitions import CALLER_METRIC_RAW

# Loop5 (2026-06-02): call-line reader. Canonical implementation now lives in
# roam.output.source_context (shared with `roam search`'s body-preview
# reader); thin re-export keeps call sites + tests unchanged.
from roam.output.source_context import read_source_line as _read_call_line


def _test_text_consumers(conn, name: str, existing_files: set[str], target_ids: list[int]) -> list[dict]:
    """Find test-file mentions when no symbol edge could be created.

    JS/Vitest tests often contain only top-level imports and test callbacks,
    leaving the resolver without a concrete source symbol for an edge. This
    fallback looks for an identifier in code in tests with a file edge to
    a defining module. Literals and comments do not count as uses.
    """
    import re

    from roam.catalog.js_idioms import _strip_js_strings_and_comments

    project_root = find_project_root()
    pattern = re.compile(rf"\b{re.escape(name)}\b")
    importers = batched_in(
        conn,
        "SELECT DISTINCT source.path FROM symbols s "
        "JOIN file_edges fe ON fe.target_file_id = s.file_id "
        "JOIN files source ON source.id = fe.source_file_id WHERE s.id IN ({ph})",
        target_ids,
    )
    consumers: list[dict] = []
    for path in sorted({row["path"] for row in importers}):
        if path in existing_files or not is_test_file(path):
            continue
        try:
            source = (project_root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = pattern.search(_strip_js_strings_and_comments(source))
        if not match:
            continue
        line = source.count("\n", 0, match.start()) + 1
        consumers.append(
            {
                "name": path.rsplit("/", 1)[-1],
                "qualified_name": path,
                "kind": "test",
                "line_start": line,
                "path": path,
                "edge_kind": "test",
                "edge_line": line,
                "target_name": name,
            }
        )
    return consumers


_TYPE_EDGE_LIMIT = 2000
_TYPE_DEPTH = 3


def _type_paths(conn, target, *, full):
    """Follow reverse type_ref edges, keeping one shortest witness per consumer.

    A field can expose the referenced type through its containing interface.
    The containment step is explicit and costs no additional type edge.
    Calls, imports and arbitrary properties of executable classes stop here.
    """
    frontier = {target["id"]: []}
    expanded = set()
    seen = {target["id"]}
    paths = []
    remaining = _TYPE_EDGE_LIMIT
    truncated = False
    for depth in range(1, _TYPE_DEPTH + 1):
        if not frontier:
            break
        expanded.update(frontier)
        rows = batched_in(
            conn,
            """SELECT e.target_id, e.line, s.id, s.qualified_name, s.name, s.kind, s.line_start, f.path,
                      p.id AS owner_id, p.qualified_name AS owner_name, p.line_start AS owner_line
               FROM edges e JOIN symbols s ON s.id=e.source_id JOIN files f ON f.id=s.file_id
               LEFT JOIN symbols p ON p.id=s.parent_id AND p.file_id=s.file_id
                    AND s.kind IN ('field', 'property') AND p.kind IN ('interface', 'struct')
               WHERE e.kind='type_ref' AND e.target_id IN ({ph})
               ORDER BY f.path, e.line, s.id, e.target_id LIMIT ?""",
            sorted(frontier),
            post=[remaining + 1],
        )
        rows.sort(key=lambda r: (r["path"], r["line"] or 0, r["id"], r["target_id"]))
        truncated = len(rows) > remaining
        following = {}
        for row in rows[:remaining]:
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            step = {
                "via": "type_ref",
                "symbol": row["qualified_name"] or row["name"],
                "kind": row["kind"],
                "location": loc(row["path"], row["line"]) if row["line"] else None,
                "definition": loc(row["path"], row["line_start"]),
            }
            steps = [*frontier[row["target_id"]], step]
            paths.append(
                {"depth": depth, "scope": "test" if is_test_file(row["path"]) else "production", "steps": steps}
            )
            if row["kind"] in {"interface", "type_alias", "struct", "type", "enum"} and row["id"] not in expanded:
                following[row["id"]] = steps
            owner = row["owner_id"]
            if owner is not None and owner not in expanded and owner not in following:
                following[owner] = [
                    *steps,
                    {"via": "member_of", "symbol": row["owner_name"], "location": loc(row["path"], row["owner_line"])},
                ]
        if truncated:
            break
        remaining -= len(rows)
        frontier = following

    # Direct consumers are already in the normal report. Show new paths first.
    paths.sort(key=lambda item: item["depth"] == 1)
    shown = paths if full else paths[:20]
    return {
        "state": "truncated" if truncated else "complete",
        "target": {
            "symbol": target["qualified_name"] or target["name"],
            "location": loc(target["path"], target["line_start"]),
        },
        "depth_limit": _TYPE_DEPTH,
        "edge_limit": _TYPE_EDGE_LIMIT,
        "edges_examined": _TYPE_EDGE_LIMIT if truncated else _TYPE_EDGE_LIMIT - remaining,
        "path_count": len(paths),
        "indirect_count": sum(item["depth"] > 1 for item in paths),
        "omitted": len(paths) - len(shown),
        "paths": shown,
        "definition": "One shortest indexed type path per consumer symbol. A member_of step records containment. Runtime behavior is unknown.",
    }


def _type_path_summary(report):
    if report["state"] == "unavailable":
        return "type paths unavailable"
    suffix = " (edge limit reached)" if report["state"] == "truncated" else ""
    noun = "path" if report["path_count"] == 1 else "paths"
    return f"{report['path_count']} indexed type {noun}, {report['indirect_count']} indirect{suffix}"


def _show_type_paths(report):
    click.echo(f"-- {_type_path_summary(report)} --")
    if report["state"] == "unavailable":
        return
    click.echo(f"From {report['target']['location']} through at most {report['depth_limit']} type references")
    for item in report["paths"]:
        chain = " -> ".join(
            f"{step['via']} {step['symbol']} ({step['location'] or 'line unknown'})" for step in item["steps"]
        )
        click.echo(f"  {item['scope']}  {chain}")
    if report["omitted"]:
        click.echo(f"  {report['omitted']} more paths. Add --full to show all observed paths.")
    click.echo()


@roam_capability(
    category="exploration",
    summary="Show all consumers of a symbol: callers, importers, inheritors.",
    inputs=["name"],
    outputs=["consumers"],
    examples=[
        "roam uses handleSave",
        "roam uses AuthService --full",
    ],
    tags=["exploration", "consumers"],
    ai_safe=True,
    requires_index=True,
    maturity="stable",
    mcp_expose=True,
    mcp_preset=("core",),
    side_effect=False,
    task_required=False,
    destructive=False,
    stale_sensitive=True,
)
@click.command()
@click.argument("name", metavar="SYMBOL")
@click.option("--full", is_flag=True, help="Show all observed results within the traversal limits.")
@click.option(
    "--type-paths", is_flag=True, help="Follow up to three indexed type references from one exact definition."
)
@click.pass_context
def uses(ctx, name, full, type_paths=False):
    """Show all consumers of SYMBOL: callers, importers, inheritors.

    SYMBOL is a symbol identifier (bare name or qualified name). Unlike
    ``impact`` (which computes transitive blast radius via graph
    traversal), this command lists direct consumers grouped by
    relationship type.

    A bare name covers all matching definitions. Use Class.method for
    Python or the indexed name 'App\\Invoice\\amount' for PHP. Select a
    duplicate definition by its exact repository path, as in
    app.py:Class.method or 'src/Invoice.php:App\\Invoice\\amount'.
    Static edges may miss dynamic dispatch.

    Add --type-paths to follow a type through aliases and interface or
    struct fields. Use an exact name or repository path such as models.ts:Row.
    Each path shows one static dependency chain. Inspect before inferring
    a change in behavior. Direct consumer totals remain separate.

    Also available as ``roam refs <SYMBOL>`` — the grep-familiar alias.

    \b
    Examples:
      roam uses handle_login
      roam refs handle_login
      roam uses UserService.create --full
      roam --json uses authenticate
      roam --json uses models.ts:Row --type-paths

    See also ``impact`` (transitive blast radius), ``deps`` (file-level
    imports), and ``refs-text`` (string-literal audit with verdicts).
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0
    ensure_index()

    # W607-U -- per-substrate marker accumulator. Each substrate call is
    # wrapped with ``_run_check(phase, fn, *args)`` so a raise becomes a
    # ``uses_<phase>_failed:<exc_class>:<detail>`` marker via this list and
    # the envelope still emits the remaining sections cleanly.
    #
    # Marker family ``uses_*`` -- distinct from W607-T's ``impact_*``,
    # W607-S's ``diagnose_*``, W607-R's ``preflight_*``, etc. The
    # marker-prefix discipline test pins this closed-enum distinction.
    #
    # Empty bucket -> byte-identical envelope (no warnings_out key in
    # either summary or top-level, no W607-U-driven partial_success flip).
    _w607u_warnings_out: list[str] = []

    def _run_check(phase: str, fn, *args, default=None, **kwargs):
        """Run one substrate helper with W607-U marker emission.

        On a clean call the result is returned as-is. On an uncaught
        exception (the helper itself raised before producing its own
        floor value), surface a ``uses_<phase>_failed:<exc_class>:<detail>``
        marker via ``_w607u_warnings_out`` and return *default* -- the
        envelope still emits cleanly with the remaining substrates.
        """
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 -- top-level disclosure
            _w607u_warnings_out.append(f"uses_{phase}_failed:{type(exc).__name__}:{exc}")
            return default

    # --- W607-DE: aggregation-phase marker plumbing (additive) -----------
    # cmd_uses is the direct-callers / consumers lookup -- depth-1 reverse
    # graph via SQL JOIN on edges + language-aware JS-family text fallback.
    # W607-U (above) plumbed the substrate-CALL layer (5 boundaries:
    # resolve_symbol_exact / resolve_symbol_fuzzy / fetch_consumers /
    # fetch_target_langs / test_text_consumers). W607-DE adds the
    # AGGREGATION-PHASE layer on top:
    #
    #   score_classify       -- bucket the consumer shape into a state label
    #                           (HAS_USERS / NO_USERS / EMPTY / DEGRADED)
    #   compute_predicate    -- user-count metrics (caller_count +
    #                           callee_count-equivalent + total)
    #   compute_verdict      -- composite verdict-string assembly
    #   serialize_envelope   -- json_envelope("uses", ...) projection
    #
    # Marker family ``uses_*`` -- SAME family as W607-U (additive, not a
    # separate prefix). Empty bucket -> byte-identical envelope on the
    # success path. Both buckets are combined at envelope-emit time so
    # consumers see the full degradation lineage in marker-emission order.
    # The additive bucket stays distinguishable via its phase names
    # (``score_classify`` / ``compute_predicate`` / ``compute_verdict`` /
    # ``serialize_envelope``) which do NOT collide with W607-U substrate
    # phase names.
    #
    # SYMBOL-RELATIONS TRIO pairing analogue -- this is the third leg
    # closure at the aggregation layer:
    #   cmd_uses    (W607-U substrate + W607-DE THIS -- agg added)
    #   cmd_deps    (W607-V substrate + W607-DB landed -- agg added)
    #   cmd_relate  (W607-W substrate + W607-DA landed -- agg added)
    # After DE lands, all 3 members have aggregation-phase layer.
    #
    # W978 KWARG-DEFAULT EAGERNESS TRAP: every ``default=`` kwarg in a
    # ``_run_check_de(...)`` call MUST be a literal constant (not a
    # computed expression like ``len(rows)``). cmd_taint's W607-CJ added
    # the 5th discipline (move ``len()`` INSIDE the closure, not at the
    # kwarg-bind site). cmd_audit_trail_export's W607-CR added the 7th
    # discipline (use bare ``dict[key]`` lookup when the floor dict
    # guarantees the key, NOT ``dict.get(key, expensive_default)`` which
    # evaluates default eagerly).
    #
    # W607-U/DE PHASE-NAME COLLISION CHECK (W978 4th-discipline): W607-U
    # phase names (resolve_symbol_exact / resolve_symbol_fuzzy /
    # fetch_consumers / fetch_target_langs / test_text_consumers) do NOT
    # collide with score_classify / compute_predicate / compute_verdict /
    # serialize_envelope, so no rename is required.
    _w607de_warnings_out: list[str] = []

    def _run_check_de(phase: str, fn, *args, default=None, **kwargs):
        """Run one aggregation-phase boundary with W607-DE marker emission.

        Mirror of ``_run_check`` shape (same
        ``uses_<phase>_failed:`` marker family) but writes into
        ``_w607de_warnings_out`` so the additive bucket stays
        distinguishable in tests + audits.
        """
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 -- top-level disclosure
            _w607de_warnings_out.append(f"uses_{phase}_failed:{type(exc).__name__}:{exc}")
            return default

    with open_db(readonly=True) as conn:
        # A file-qualified request must never silently widen to another file.
        file_hint, lookup = _parse_file_hint(name)
        if file_hint and (
            type_paths
            or get_language_for_file(file_hint) in JS_FAMILY_LANGUAGES
            or file_hint.endswith(".php")
            or file_hint.endswith((".py", ".pyi"))
        ):
            file_hint = file_hint.replace("\\", "/")
        else:
            file_hint, lookup = None, name
        php_qualified = "\\" in lookup or bool(file_hint and file_hint.endswith(".php"))
        if php_qualified:
            lookup = lookup.removeprefix("\\")
        qualified = php_qualified or "." in lookup or bool(file_hint) or type_paths

        def _resolve_exact():
            """Keep exact PHP and Python definitions separate from short-name searches."""
            if file_hint and file_hint.endswith((".py", ".pyi")) and "." not in lookup and not type_paths:
                # Exclude methods and nested functions sharing this short name.
                matches = conn.execute(
                    "SELECT s.id, s.name, s.kind, s.qualified_name, f.path, s.line_start FROM symbols s "
                    "JOIN files f ON f.id = s.file_id "
                    "WHERE s.name = ? AND f.path = ? AND f.language = 'python' AND s.parent_id IS NULL "
                    "AND s.kind IN ('function', 'class') ORDER BY s.line_start, s.id",
                    (lookup, file_hint),
                ).fetchall()
                return matches, True
            if type_paths or (file_hint and not php_qualified and not file_hint.endswith((".py", ".pyi"))):
                matches = conn.execute(
                    "SELECT s.id, s.name, s.kind, s.qualified_name, f.path, s.line_start FROM symbols s "
                    "JOIN files f ON f.id = s.file_id "
                    "WHERE (s.qualified_name = ? OR s.name = ?) AND (? IS NULL OR f.path = ?) "
                    "ORDER BY f.path, s.line_start, s.id",
                    (lookup, lookup, file_hint, file_hint),
                ).fetchall()
                return matches, True
            if qualified:
                matches = conn.execute(
                    "SELECT s.id, s.name, s.kind, s.qualified_name, f.path, s.line_start FROM symbols s "
                    "JOIN files f ON f.id = s.file_id "
                    "WHERE s.qualified_name = ? AND f.language = ? "
                    "AND (f.language = 'php' OR (s.kind IN ('function', 'method') AND s.parent_id IS NOT NULL)) "
                    "AND (? IS NULL OR f.path = ?) ORDER BY f.path, s.line_start, s.id",
                    (lookup, "php" if php_qualified else "python", file_hint, file_hint),
                ).fetchall()
                if matches or file_hint or php_qualified:
                    return matches, True
            # Some languages use literal dots in the indexed name.
            rows = conn.execute("SELECT id, name, kind, qualified_name FROM symbols WHERE name = ?", (name,)).fetchall()
            return rows, False

        targets, exact_definition = _run_check("resolve_symbol_exact", _resolve_exact, default=([], False))

        if not targets and not qualified:
            # Try LIKE search
            def _resolve_fuzzy():
                return conn.execute(
                    "SELECT id, name, kind, qualified_name FROM symbols WHERE name LIKE ? LIMIT 50",
                    (f"%{name}%",),
                ).fetchall()

            targets = _run_check("resolve_symbol_fuzzy", _resolve_fuzzy, default=[]) or []

        if exact_definition and len(targets) > 1:
            # Keep ambiguous definitions separate. A merged list can attribute
            # a caller to the wrong class in another checkout or package.
            candidates = [
                {"symbol": f"{t['path']}:{t['qualified_name'] or lookup}", "line": t["line_start"]}
                for t in targets[:20]
            ]
            verdict = f"'{name}' matches {len(targets)} definitions. No callers selected."
            hint = (
                "Inspect the definitions in this file. The qualified name is still ambiguous."
                if file_hint
                else "Use an exact file path and qualified name, or inspect the listed definitions in source."
            )
            if json_mode:
                disclosure = resolution_disclosure("unresolved", target=name)
                summary = {
                    "verdict": verdict,
                    "error": "ambiguous_symbol",
                    "candidate_count": len(targets),
                    "candidates_truncated": len(candidates) < len(targets),
                    **disclosure,
                }
                click.echo(
                    to_json(
                        json_envelope(
                            "uses",
                            summary=summary,
                            symbol=name,
                            consumers={},
                            candidates=candidates,
                            hint=hint,
                            **disclosure,
                        )
                    )
                )
            else:
                click.echo(f"VERDICT: {verdict} {hint}")
                for candidate in candidates:
                    click.echo(f"  {candidate['symbol']} (line {candidate['line']})")
            raise SystemExit(1)

        if not targets:
            # JSON mode must always emit an envelope — never plaintext.
            # Pre-v12, the plaintext hint was printed unconditionally and
            # downstream parsers (recipe runner, MCP tool wrappers,
            # `roam ask`) crashed on the non-JSON output.
            missing_hint = symbol_not_found_hint(name)
            if php_qualified:
                missing_hint += "\n  For PHP, use the indexed name including its namespace and declaring class."
            elif type_paths or (file_hint and not file_hint.endswith((".py", ".pyi"))):
                missing_hint += "\n  Use the indexed name and exact repository path, for example models.ts:Row."
            elif qualified:
                missing_hint += "\n  For Python methods, check base classes for an inherited definition."
            if json_mode:
                # A2 (Pattern-2): emit the canonical closed-enum resolution
                # disclosure so a consumer branching on `resolution` sees an
                # explicit `"unresolved"` instead of a silent missing key.
                # `uses` was the lone resolver command omitting it
                # (impact/preflight/diagnose/context all emit it).
                unresolved_disclosure = resolution_disclosure("unresolved", target=name or "")
                _nf_summary: dict = {
                    "verdict": f"symbol not found: '{name}'",
                    "total_consumers": 0,
                    "total_files": 0,
                    "error": "symbol_not_found",
                    # Match cmd_impact's W1272 not-found contract: an explicit
                    # closed-enum state so agents distinguish unresolved from
                    # resolved-with-zero-consumers without parsing prose.
                    "state": "not_found",
                    **unresolved_disclosure,
                }
                _nf_kwargs: dict = {
                    "summary": _nf_summary,
                    "symbol": name,
                    "consumers": {},
                    "hint": missing_hint,
                    **unresolved_disclosure,
                }
                # W607-U -- surface substrate-CALL markers on the not-found
                # path. Flip partial_success when any marker landed so
                # consumers can distinguish a clean miss from a degraded
                # resolution attempt.
                if _w607u_warnings_out:
                    _nf_summary["warnings_out"] = list(_w607u_warnings_out)
                    _nf_summary["partial_success"] = True
                    _nf_kwargs["warnings_out"] = list(_w607u_warnings_out)
                    _nf_kwargs["partial_success"] = True
                click.echo(
                    to_json(
                        json_envelope(
                            "uses",
                            **_nf_kwargs,
                        )
                    )
                )
                raise SystemExit(1)
            click.echo(missing_hint)
            # "Make fallback chains loud": if resolution RAISED (rather than
            # cleanly returning zero rows), the exception was captured in
            # _w607u_warnings_out by _run_check and would otherwise be
            # invisible in text mode -- the user sees only "Symbol not found",
            # masking a degraded-resolution failure as a clean miss (Pattern-2
            # silent fallback). Surface the captured marker(s) on stderr so the
            # underlying cause is diagnosable without losing the existing
            # human-facing hint on stdout.
            if _w607u_warnings_out:
                for _marker in _w607u_warnings_out:
                    click.echo(_marker, err=True)
            raise SystemExit(1)

        target_ids = [t["id"] for t in targets]
        report = None
        if type_paths:
            report = _run_check(
                "type_paths", _type_paths, conn, targets[0], full=full, default={"state": "unavailable"}
            )
            if report["state"] == "truncated":
                _w607u_warnings_out.append("uses_type_paths_edge_limit_reached")

        def _add_paths(payload):
            if report is not None:
                payload["type_paths"] = report
                payload["summary"]["verdict"] += f". {_type_path_summary(report)}"

        # Find ALL edges pointing TO these targets. Batched to stay under
        # SQLITE_MAX_VARIABLE_NUMBER (default 999) — a very common bare name can
        # resolve to >999 target symbols, which used to crash a raw IN clause
        # with "too many SQL variables". Edges have a single target_id so the
        # per-batch row sets are disjoint; the ORDER BY is re-applied in Python.
        def _fetch_consumers():
            rows = batched_in(
                conn,
                """SELECT CASE
                           WHEN f.language = 'python' AND s.kind = 'function' AND s.parent_id IS NOT NULL
                           THEN s.qualified_name ELSE s.name
                       END AS name, s.qualified_name, s.kind, s.line_start,
                       f.path, e.kind as edge_kind, e.line as edge_line,
                       t.name as target_name, t.qualified_name as target_qualified_name
                FROM edges e
                JOIN symbols s ON e.source_id = s.id
                JOIN symbols t ON e.target_id = t.id
                JOIN files f ON s.file_id = f.id
                WHERE e.target_id IN ({ph})""",
                target_ids,
            )
            rows.sort(key=lambda r: (r["edge_kind"] or "", r["path"] or "", r["line_start"] or 0))
            return rows

        rows = _run_check("fetch_consumers", _fetch_consumers, default=[]) or []

        # 12.13 perf — only scan test files for text mentions when the
        # target lives in a language where the symbol resolver leaves
        # gaps (JS / TS / Vue / Svelte). Python / Go / Rust resolvers
        # already produce edges for every test reference, so the
        # fallback was just a 4-second-per-call no-op on those repos
        # (590 file reads against this Python repo to find the same
        # answer the edges table already had). Skipping it on
        # languages that don't need it brings ``roam uses`` from
        # ~700ms warm to ~120ms.
        # Batched: a bare name can resolve to >999 targets. Per-batch DISTINCT
        # is fine — the caller re-dedups into a set at the use site below.
        def _fetch_target_langs():
            return batched_in(
                conn,
                "SELECT DISTINCT f.language FROM symbols s JOIN files f ON s.file_id = f.id WHERE s.id IN ({ph})",
                target_ids,
            )

        target_files = _run_check("fetch_target_langs", _fetch_target_langs, default=[]) or []
        target_langs = {(r["language"] or "").lower() for r in target_files}
        if target_langs & set(JS_FAMILY_LANGUAGES):
            extras = (
                _run_check(
                    "test_text_consumers",
                    _test_text_consumers,
                    conn,
                    targets[0]["name"] if exact_definition else name,
                    {r["path"] for r in rows if is_test_file(r["path"])},
                    target_ids,
                    default=[],
                )
                or []
            )
            rows.extend(extras)

        if not rows:
            # A RESOLVED symbol with zero static callers is not necessarily
            # unused. A decorator/registry-dispatched framework
            # entrypoint (an MCP `@_tool` wrapper, etc.) is invoked by the
            # framework's runtime registry, not a literal `foo()` call site, so
            # it correctly has 0 static callers. Consult the SAME classifier
            # `roam dead` uses (W157) and report a distinct `framework_entrypoint`
            # state instead of a misleading "no consumers" -- `roam uses onboard`
            # used to report 0 consumers for a live MCP tool (56/92 @_tool
            # functions affected). Best-effort: any lookup failure degrades to
            # the legacy no_consumers state, never breaking the readonly path.
            _fw_entry = False
            try:
                _tgt_ids = [t["id"] for t in targets]
                if _tgt_ids:
                    _paths = batched_in(
                        conn,
                        "SELECT f.path AS file_path FROM symbols s "
                        "JOIN files f ON s.file_id = f.id WHERE s.id IN ({ph})",
                        _tgt_ids,
                    )
                    _fw_entry = any(is_framework_entrypoint(name, r["file_path"]) for r in _paths)
            except (sqlite3.Error, KeyError, TypeError) as _fw_exc:
                log_swallowed("cmd_uses:framework_entrypoint_lookup", _fw_exc)
                _fw_entry = False
            if json_mode:
                _nr_summary: dict = {
                    "verdict": (
                        f"'{name}' has 0 static callers but is a framework entrypoint "
                        "(decorator/runtime dispatch, e.g. an MCP tool); not unused"
                        if _fw_entry
                        else f"no consumers of '{name}' found"
                    ),
                    "total_consumers": 0,
                    "production_consumers": 0,
                    "test_consumers": 0,
                    "tested": False,
                    "total_files": 0,
                    "caller_metric_definition": CALLER_METRIC_RAW,
                    # Shape parity: a machine-readable state so cross-command
                    # consumers (preflight/critique) switch on a field rather
                    # than regex-grepping the verdict. RESOLVED with zero callers
                    # -- distinct from "not_found", and now from a
                    # "framework_entrypoint" whose 0-count is expected-not-dead.
                    "state": "framework_entrypoint" if _fw_entry else "no_consumers",
                }
                if _fw_entry:
                    _nr_summary["registered_via"] = "framework_dispatch"
                _nr_kwargs: dict = {
                    "summary": _nr_summary,
                    "symbol": name,
                    "consumers": {},
                }
                _add_paths(_nr_kwargs)
                # W607-U -- surface substrate-CALL markers on the no-rows
                # path. Flip partial_success when any marker landed.
                if _w607u_warnings_out:
                    _nr_summary["warnings_out"] = list(_w607u_warnings_out)
                    _nr_summary["partial_success"] = True
                    _nr_kwargs["warnings_out"] = list(_w607u_warnings_out)
                    _nr_kwargs["partial_success"] = True
                click.echo(
                    to_json(
                        json_envelope(
                            "uses",
                            **_nr_kwargs,
                        )
                    )
                )
            elif _fw_entry:
                click.echo(
                    f"VERDICT: '{name}' has 0 static callers but is a framework entrypoint "
                    "(decorator/runtime dispatch); not unused.\n"
                )
                click.echo(
                    f"'{name}' is registered via framework dispatch (e.g. an MCP tool), so a static "
                    "caller count of 0 is expected -- it is not dead code."
                )
            else:
                click.echo(f"VERDICT: no consumers of '{name}' found.\n")
                click.echo(f"No consumers of '{name}' found.")
            if not json_mode and report is not None:
                _show_type_paths(report)
            return

        # Group by edge kind
        by_kind = {}
        for r in rows:
            by_kind.setdefault(r["edge_kind"], []).append(r)

        def _scope(row) -> str:
            return "test" if is_test_file(row["path"]) else "production"

        def _dedupe(items):
            seen = set()
            deduped = []
            for item in items:
                key = (item["qualified_name"], item["path"], item["edge_kind"])
                if key not in seen:
                    seen.add(key)
                    deduped.append(item)
            return deduped

        deduped_rows = _dedupe(rows)
        production_rows = [r for r in deduped_rows if _scope(r) == "production"]
        test_rows = [r for r in deduped_rows if _scope(r) == "test"]

        # Dedup within each group by (name, path)
        kind_labels = {
            "call": "Called by",
            "type_ref": "Referenced as a type by",
            "import": "Imported by",
            "inherits": "Extended by",
            "implements": "Implemented by",
            "uses_trait": "Used by (trait)",
            "template": "Used in template",
            "test": "Mentioned in tests",
        }

        if json_mode:
            json_groups = {}
            for kind, items in by_kind.items():
                deduped = _dedupe(items)
                group_entries = []
                for _i, r in enumerate(deduped):
                    entry = {
                        "name": r["name"],
                        "kind": r["kind"],
                        "location": loc(r["path"], r["line_start"]),
                        "scope": _scope(r),
                    }
                    # Loop5 (2026-06-02): embed the actual call-site line so
                    # the agent doesn't re-grep the symbol (76% of roam_uses
                    # fallbacks). Cap to the first 20 consumers per group to
                    # bound IO; the agent can roam-uses again for more.
                    if _i < 20:
                        edge_line = r["edge_line"] if "edge_line" in r.keys() else None
                        written_name = (
                            r["target_name"]
                            if "target_qualified_name" in r.keys() and lookup == r["target_qualified_name"]
                            else lookup
                            if file_hint
                            else name
                        )
                        call_line = _read_call_line(r["path"], edge_line, written_name)
                        if call_line:
                            entry["call_line"] = call_line
                            entry["call_location"] = loc(r["path"], edge_line)
                    group_entries.append(entry)
                json_groups[kind] = group_entries
            files = set(r["path"] for r in rows)

            # W607-DE -- compute_verdict boundary. Wraps the verdict-string
            # assembly so a downstream f-string format raise (e.g., on a
            # poisoned len() result) surfaces a marker rather than crashing
            # the envelope. Floor literal "uses completed" satisfies LAW 6
            # (one-line standalone verdict).
            #
            # W978 KWARG-DEFAULT EAGERNESS TRAP: raw lists passed as args;
            # ``len()`` lives INSIDE the closure (cmd_taint W607-CJ
            # 5th-discipline anchor). Floor is a literal constant.
            def _build_verdict_str(_name, _production_rows, _test_rows, _files):
                return (
                    f"'{_name}': {len(_production_rows)} production consumers, "
                    f"{len(_test_rows)} test consumers in {len(_files)} files"
                )

            _verdict = _run_check_de(
                "compute_verdict",
                _build_verdict_str,
                name,
                production_rows,
                test_rows,
                files,
                default="uses completed",
            )

            # W607-DE -- score_classify boundary. Wraps the consumer-shape
            # bucketing into a state label (HAS_USERS / NO_USERS / EMPTY /
            # DEGRADED) so a downstream refactor of state-selection logic
            # surfaces a marker rather than crashing. Floor returns
            # "DEGRADED" so downstream serialize_envelope stays non-null.
            #
            # W978 KWARG-DEFAULT EAGERNESS TRAP: raw lists passed as args;
            # ``len()`` lives INSIDE the closure. Floor dict is literal.
            def _score_classify_users(_production_rows, _test_rows):
                _n_prod = len(_production_rows) if _production_rows is not None else 0
                _n_test = len(_test_rows) if _test_rows is not None else 0
                if _n_prod == 0 and _n_test == 0:
                    _state = "EMPTY"
                elif _n_prod > 0:
                    _state = "HAS_USERS"
                else:
                    _state = "TEST_ONLY"
                return {
                    "state": _state,
                    "production_count": _n_prod,
                    "test_count": _n_test,
                }

            _score_dict = _run_check_de(
                "score_classify",
                _score_classify_users,
                production_rows,
                test_rows,
                default={
                    "state": "DEGRADED",
                    "production_count": 0,
                    "test_count": 0,
                },
            )

            # W607-DE -- compute_predicate boundary. Wraps the consumer-count
            # predicate metric extraction (total_consumers + production +
            # test) so a future schema refactor that drops or renames fields
            # on the ``json_groups`` rows surfaces a marker rather than
            # crashing the envelope. Floor to documented zero-counts so
            # downstream summary fields stay non-null.
            #
            # W978 KWARG-DEFAULT EAGERNESS TRAP: raw dict passed as arg;
            # ``sum(len(...))`` lives INSIDE the closure. Floor dict is
            # literal.
            def _compute_predicate_fields(_json_groups, _production_rows, _test_rows) -> dict:
                _total = sum(len(v) for v in _json_groups.values())
                return {
                    "total_consumers": _total,
                    "production_consumers": len(_production_rows),
                    "test_consumers": len(_test_rows),
                }

            _pred_fields = _run_check_de(
                "compute_predicate",
                _compute_predicate_fields,
                json_groups,
                production_rows,
                test_rows,
                default={
                    "total_consumers": 0,
                    "production_consumers": 0,
                    "test_consumers": 0,
                },
            )

            # W978 KWARG-DEFAULT EAGERNESS NOTE (W607-CR 7th-discipline
            # anchor): do NOT use ``_pred_fields.get("total_consumers",
            # sum(...))`` -- the second arg evaluates EAGERLY. _pred_fields
            # ALWAYS carries the keys (either real value or floor 0), so a
            # bare lookup is correct.
            _success_summary: dict = {
                "verdict": _verdict,
                "total_consumers": _pred_fields["total_consumers"],
                "production_consumers": _pred_fields["production_consumers"],
                "test_consumers": _pred_fields["test_consumers"],
                "tested": bool(test_rows),
                "total_files": len(files),
                "caller_metric_definition": CALLER_METRIC_RAW,
                # W607-DE: surface score_classify state on the envelope so
                # consumers can read the consumer-shape classification
                # without re-deriving from raw counts.
                "consumer_state": _score_dict["state"],
            }
            _success_kwargs: dict = {
                "summary": _success_summary,
                "budget": token_budget,
                "symbol": name,
                "consumers": json_groups,
                "total_files": len(files),
            }
            _add_paths(_success_kwargs)
            # W607-U / W607-DE -- surface substrate-CALL markers AND
            # aggregation-phase markers on the success path. Both buckets
            # share the canonical ``uses_*`` marker family (W607-DE is
            # additive, not a separate prefix). The additive bucket stays
            # distinguishable via its phase names.
            _combined_warnings_out = list(_w607u_warnings_out) + list(_w607de_warnings_out)
            if _combined_warnings_out:
                _success_summary["warnings_out"] = list(_combined_warnings_out)
                _success_summary["partial_success"] = True
                _success_kwargs["warnings_out"] = list(_combined_warnings_out)
                _success_kwargs["partial_success"] = True

            # W607-DE -- serialize_envelope boundary. Wraps the envelope
            # serialization itself. A downstream schema-shape refactor that
            # breaks ``json_envelope("uses", ...)`` would otherwise crash
            # AFTER all substrate + aggregation signals were already
            # gathered. Floor to a minimal envelope stub so consumers still
            # receive a parseable JSON object with the marker attached + the
            # canonical command name. Mirror of cmd_relate W607-DA's
            # serialize_envelope floor pattern.
            _envelope_floor: dict = {
                "command": "uses",
                "schema_version": ENVELOPE_SCHEMA_VERSION,
                "summary": {
                    "verdict": _verdict,
                    "partial_success": True,
                    "warnings_out": list(_combined_warnings_out),
                },
                "warnings_out": list(_combined_warnings_out),
            }
            _envelope = _run_check_de(
                "serialize_envelope",
                json_envelope,
                "uses",
                default=_envelope_floor,
                **_success_kwargs,
            )
            # W607-DE -- if ``serialize_envelope`` raised AFTER the combined
            # bucket was already snapshotted, the new
            # ``uses_serialize_envelope_failed:`` marker was appended to
            # ``_w607de_warnings_out`` and the floor stub carries only the
            # pre-raise combined list. Rebuild the floor stub's
            # warnings_out so the new marker reaches the JSON output.
            if _envelope is _envelope_floor and _w607de_warnings_out:
                _combined_warnings_out = list(_w607u_warnings_out) + list(_w607de_warnings_out)
                _envelope_floor["summary"]["warnings_out"] = list(_combined_warnings_out)
                _envelope_floor["warnings_out"] = list(_combined_warnings_out)
                _envelope = _envelope_floor

            click.echo(to_json(_envelope))
            return

        total = 0
        # Compute totals for verdict
        _files_set = set(r["path"] for r in rows)
        suffix = f". {_type_path_summary(report)}" if report is not None else ""
        click.echo(
            f"VERDICT: '{name}': {len(production_rows)} production consumers, "
            f"{len(test_rows)} test consumers in {len(_files_set)} files{suffix}\n"
        )
        if report is not None:
            _show_type_paths(report)
        click.echo(f"=== Consumers of '{name}' ===\n")

        # Show in a consistent order, then any remaining kinds
        display_order = ["call", "import", "template", "inherits", "implements", "uses_trait"]
        remaining = [k for k in by_kind if k not in display_order]
        for kind in display_order + remaining:
            items = by_kind.get(kind)
            if not items:
                continue

            deduped = _dedupe(items)

            label = kind_labels.get(kind, kind)
            total += len(deduped)

            table_rows = []
            for r in deduped:
                table_rows.append(
                    [
                        abbrev_kind(r["kind"]),
                        r["name"],
                        loc(r["path"], r["line_start"]),
                        _scope(r),
                    ]
                )

            click.echo(f"-- {label} ({len(deduped)}) --")
            click.echo(
                format_table(
                    ["Kind", "Name", "Location", "Scope"],
                    table_rows,
                    budget=0 if full else 20,
                )
            )
            click.echo()

        # File summary: which files depend on this symbol
        files = set()
        for r in rows:
            files.add(r["path"])
        click.echo(f"Total: {total} consumers across {len(files)} files")
