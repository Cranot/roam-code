"""Show indexed dependents a symbol change could affect."""

from __future__ import annotations

import time

import click

from roam.capability import roam_capability
from roam.commands.resolve import _parse_file_hint, ensure_index, find_symbol, symbol_candidates, symbol_not_found
from roam.db.connection import batched_in, find_project_root, open_db
from roam.db.queries import SYMBOL_BY_NAME, SYMBOL_BY_QUALIFIED

# W607-T -- hoisted from inside ``impact()`` so monkeypatch on
# ``roam.commands.cmd_impact.build_symbol_graph`` works the same way the
# sibling W607-S guard works on cmd_diagnose. The graph builder is imported
# lazily everywhere it's used; the hoisting is import-time only and changes
# no observable behavior beyond making the function patchable at the
# module-attribute boundary.
from roam.graph.builder import build_symbol_graph
from roam.output.formatter import (
    abbrev_kind,
    format_table,
    json_envelope,
    loc,
    resolution_disclosure,
    to_json,
)
from roam.output.metric_definitions import (
    BLAST_RADIUS_AFFECTED_FILES,
    BLAST_RADIUS_AFFECTED_SYMBOLS,
    BLAST_RADIUS_AFFECTED_TOTAL,
    REACH_PCT_DEFINITION,
    WEIGHTED_IMPACT_DEFINITION,
)
from roam.output.risk import normalize_risk_level, risk_rank
from roam.runs.helpers import auto_log


# W641-followup-A — domain blast-radius tier to canonical risk-LEVEL projection.
# cmd_impact has no pre-existing risk_level emit; the canonical bucket is
# derived from the same polarity ``_impact_verdict`` already uses for the
# verdict prefix (Large / Moderate / Small / No dependents). Thresholds:
#
#   reach_pct >= 10  OR  affected_symbols >= 50  -> Large    -> "high"
#   reach_pct >= 2   OR  affected_symbols >= 10  -> Moderate -> "medium"
#   affected_symbols > 0                          -> Small    -> "low"
#   affected_symbols == 0                         -> None     -> "low"
#
# Polarity matches the canonical W631 ``higher = worse`` rank polarity, so
# downstream consumers can call ``risk_rank(summary['risk_level_canonical'])
# >= 3`` to gate on high-or-worse without re-deriving the threshold table at
# the call site (same Pattern-3a discipline as W632 / W641).
def _impact_risk_level(affected_symbols: int, reach_pct: float) -> str:
    """Project blast-radius metrics onto the canonical W631 risk-LEVEL set.

    Returns a string in :data:`roam.output.risk.RISK_LEVELS`
    (``critical``/``high``/``medium``/``low``). ``critical`` is reserved for
    a future weighted_impact-aware tier; today the helper saturates at
    ``high`` for any blast that meets the large-radius threshold.

    Thresholds are conservative and mirror the existing verdict polarity in
    :func:`_impact_verdict` so an agent reading the verdict prefix
    (``Large``/``Moderate``/``Small``/``No``) sees a consistent canonical
    rank. Conservative: do NOT escalate to ``critical`` on weighted_impact
    alone — graph size makes that signal unstable, and the W531 CI-safety
    lesson is that a wobbly threshold MUST NOT promote a finding into a
    CI-gating rank.
    """
    if reach_pct >= 10 or affected_symbols >= 50:
        return "high"
    if reach_pct >= 2 or affected_symbols >= 10:
        return "medium"
    return "low"


def _bounded_bfs(
    RG,
    sym_id,
    *,
    max_depth: int | None,
    max_callers: int | None,
    deadline: float | None,
):
    """Bounded BFS over reverse graph from ``sym_id``.

    Caps applied:

    - ``max_depth``: traversal stops past ``max_depth`` hops (None = unlimited)
    - ``max_callers``: total distinct dependents retained across frontiers
    - ``deadline``: cutoff in ``time.monotonic()`` units, checked on entry
      and every 1000 edges, including edges to already visited nodes.

    Returns ``(dependents_set, hit_caller_cap, hit_depth_cap, hit_timeout)``.
    """
    dependents: set = set()
    if sym_id not in RG:
        return dependents, False, False, False
    if deadline is not None and time.monotonic() >= deadline:
        return dependents, False, False, True

    frontier = [sym_id]
    depth = 0
    edges_seen = 0
    while frontier:
        at_limit = max_depth is not None and depth >= max_depth
        next_frontier = []
        for node in frontier:
            for succ in RG.successors(node):
                if deadline is not None:
                    edges_seen += 1
                    if edges_seen % 1000 == 0 and time.monotonic() >= deadline:
                        return dependents, False, False, True
                if succ == sym_id or succ in dependents:
                    continue
                # A nonempty terminal frontier can contain only leaves or
                # cycle edges. Report a cap only when it hides a new node.
                if at_limit:
                    return dependents, False, True, False
                if max_callers is not None and len(dependents) >= max_callers:
                    return dependents, True, False, False
                dependents.add(succ)
                next_frontier.append(succ)
        frontier = next_frontier
        depth += 1
    return dependents, False, False, False


def _collect_dependents(
    G,
    RG,
    sym_id,
    conn,
    max_hops: int | None = None,
    *,
    max_callers: int | None = None,
    deadline: float | None = None,
):
    """Collect affected files, direct callers by kind, and SF test files.

    When ``max_hops`` is set, the BFS is bounded to that many hops instead
    of expanding to the full transitive descendants set. Additional caps
    (``max_callers``, ``deadline``) bound fan-out / wall-clock for
    high-fan-in symbols (e.g. shared hooks with 500+ callers).

    Returns the legacy 5-tuple plus a trailing ``state`` dict tracking
    which caps fired so the caller can surface ``partial_success`` /
    ``truncated`` envelope flags.
    """
    import networkx as nx

    state = {"hit_caller_cap": False, "hit_depth_cap": False, "hit_timeout": False}

    if max_hops is None and max_callers is None and deadline is None:
        dependents = nx.descendants(RG, sym_id)
    else:
        dependents, hit_cap, hit_depth, hit_to = _bounded_bfs(
            RG, sym_id, max_depth=max_hops, max_callers=max_callers, deadline=deadline
        )
        state["hit_caller_cap"] = hit_cap
        state["hit_depth_cap"] = hit_depth
        state["hit_timeout"] = hit_to
    affected_files = set()
    # Intersect against adjacency in place. A capped display of one row
    # should never allocate a set of every direct caller of a popular API.
    direct_callers = {dep for dep in dependents if RG.has_edge(sym_id, dep)}
    by_kind: dict[str, list] = {}

    for dep_id in dependents:
        node = G.nodes.get(dep_id, {})
        if not node:
            continue
        affected_files.add(node.get("file_path", "?"))
        if dep_id in direct_callers:
            edge_data = G.edges.get((dep_id, sym_id), {})
            edge_kind = edge_data.get("kind", "unknown")
            kind = node.get("kind", "?")
            path = node.get("file_path", "?")
            name = node.get("name", "?")
            qualified_name = node.get("qualified_name") or name
            if kind in ("function", "method") and (
                (path.endswith((".py", ".pyi")) and "." in qualified_name)
                or (path.lower().endswith(".php") and "\\" in qualified_name)
            ):
                name = qualified_name
            by_kind.setdefault(edge_kind, []).append([abbrev_kind(kind), name, loc(path, None)])

    # Apex tests conventionally follow the owning type, not a method
    # name shared by unrelated classes or languages. Batch the candidates.
    test_names = set()
    for dep_id in dependents | {sym_id}:
        node = G.nodes.get(dep_id, {})
        if not (node.get("file_path") or "").lower().endswith((".cls", ".trigger")):
            continue
        if node.get("kind") in ("class", "interface", "trigger", "enum"):
            owner = node.get("name")
        else:
            owner = (node.get("qualified_name") or "").rpartition(".")[0].split(".")[0]
        if owner:
            test_names.update((f"{owner}Test", f"{owner}_Test"))
    sf_test_files = {
        row["path"]
        for row in batched_in(
            conn,
            "SELECT f.path FROM symbols s JOIN files f ON s.file_id = f.id "
            "WHERE s.name IN ({ph}) AND s.kind = 'class' AND f.language = 'apex'",
            sorted(test_names),
        )
    }

    return dependents, affected_files, direct_callers, by_kind, sf_test_files, state


def _uncapped_blast_total(G, RG, sym_id, own_file_path):
    """Compute the TRUE uncapped blast radius for ``sym_id``.

    W335/W342 Pattern-3a — ``impact``'s default ``--max-callers 100`` caps
    the DISPLAYED dependents list for response-size sanity, but the reported
    COUNT must be honest and AGREE with ``preflight``'s blast-radius gate.
    This helper runs the IDENTICAL computation ``cmd_preflight._check_blast_radius``
    uses (``nx.descendants`` over the reverse graph, excluding the target's
    own file from affected_files) so the two commands are provably reporting
    the same metric when used together for change-safety.

    Returns the symbol count and complete set of affected files. Keep this
    set so capped-away direct files cannot reappear as indirect references.
    On any failure the caller's
    ``_run_check`` floor handles disclosure; here we just compute.
    """
    import networkx as nx

    if sym_id not in RG:
        return 0, set()
    deps = nx.descendants(RG, sym_id)
    files: set = set()
    for d in deps:
        fp = G.nodes.get(d, {}).get("file_path")
        if fp and fp != own_file_path:
            files.add(fp)
    return len(deps), files


def _find_indirect_refs(conn, sym, already_affected_files: set, *, limit: int = 50, warnings_out=None) -> list[dict]:
    """Scan source files for string-literal references to a symbol.

    picks up registry-dispatch consumers (e.g. cli's
    ``_COMMANDS = {"foo": ("module.path", "attr_name")}``) that the
    static call graph misses. Excludes the symbol's own file and any
    file already in the directly-affected set so we surface NEW edges,
    not duplicates.
    """
    import re as _re
    from gettext import GNUTranslations

    name = (sym["name"] or "").strip()
    qname = (sym["qualified_name"] or "").strip()
    if not name:
        return []
    own_file = (sym["file_path"] or "").replace("\\", "/")
    affected_norm = {p.replace("\\", "/") for p in already_affected_files}

    # Build a single regex that matches the qname OR the bare name when
    # quoted as a string literal. Bare-name-only matches generate too
    # many false positives, so we require the literal to contain a dot
    # (qualified) OR the symbol name length to be >= 5 to filter out
    # short generic names like "id" or "url".
    candidates = []
    if qname and qname != name:
        candidates.append(qname)
    if len(name) >= 5:
        candidates.append(name)
    if not candidates:
        return []
    pattern = _re.compile(r"""(['"])(?:""" + "|".join(map(_re.escape, candidates)) + r")\1")
    root = find_project_root()

    # Narrow to source files only (exclude tests/docs/data).
    rows = conn.execute(
        "SELECT path FROM files WHERE COALESCE(file_role, 'source') IN ('source','config','scripts') ORDER BY path"
    ).fetchall()
    refs: list[dict] = []
    unreadable = 0
    first_error = ""
    for r in rows:
        rel = (r["path"] or "").replace("\\", "/")
        if rel == own_file or rel in affected_norm:
            continue
        full = root / rel
        try:
            if not full.is_file():
                raise OSError("Indexed path is unavailable")
            if full.suffix.lower() == ".mo":
                # Compiled gettext catalogs can be indexed as unknown source.
                # Require the binary signature before excluding a file.
                with full.open("rb") as stream:
                    magic = int.from_bytes(stream.read(4), "little")
                if magic in (GNUTranslations.LE_MAGIC, GNUTranslations.BE_MAGIC):
                    continue
            text = full.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            unreadable += 1
            if not first_error:
                first_error = f"{type(exc).__name__}:{rel}"
            continue
        # A quoted match requires the literal itself. Check after decoding
        # so an unreadable file still contributes to the warning count.
        if not any(candidate in text for candidate in candidates):
            continue
        line_no = 1
        previous = 0
        for m in pattern.finditer(text):
            line_no += text.count("\n", previous, m.start())
            previous = m.start()
            refs.append({"file": rel, "line": line_no, "match": m.group(0)})
            if len(refs) >= limit:
                break
        if len(refs) >= limit:
            break
    if unreadable and warnings_out is not None:
        warnings_out.append(f"impact_indirect_refs_failed:{first_error} ({unreadable} unreadable files)")
    return refs


def _impact_verdict(dependents, affected_files, total_syms, *, affected_count=None, affected_files_count=None):
    """Generate blast radius verdict string.

    W335/W342 Pattern-3a — the verdict COUNT must reflect the TRUE uncapped
    blast radius so it agrees with ``preflight``. When ``affected_count`` /
    ``affected_files_count`` are supplied (the honest uncapped totals), the
    verdict reports them instead of the bounded ``len(dependents)`` /
    ``len(affected_files)``. Reach-pct is likewise computed from the true
    total. Callers that don't pass the counts (legacy / floored paths) fall
    back to the bounded set lengths so behavior is unchanged on those paths.
    """
    sym_count = affected_count if affected_count is not None else len(dependents)
    file_count = affected_files_count if affected_files_count is not None else len(affected_files)
    reach_pct = (sym_count / total_syms * 100) if total_syms > 0 else 0
    if reach_pct >= 10 or sym_count >= 50:
        return (
            f"Large blast radius — {sym_count} symbols ({reach_pct:.1f}%) in {file_count} files affected",
            reach_pct,
        )
    if reach_pct >= 2 or sym_count >= 10:
        return (
            f"Moderate blast radius — {sym_count} symbols ({reach_pct:.1f}%) in {file_count} files affected",
            reach_pct,
        )
    if sym_count > 0:
        return (
            f"Small blast radius — {sym_count} symbols in {file_count} files affected",
            reach_pct,
        )
    return "No dependents found in the index", reach_pct


def _impact_target(conn, name):
    """Keep a single blast radius tied to one indexed declaration.

    The general navigation resolver ranks duplicates and treats a path as
    a hint. For impact a mistyped path must never widen the search.
    """
    path, lookup = _parse_file_hint(name)
    if path:
        path = path.replace("\\", "/").removeprefix("./")
        if path.endswith(".php"):
            lookup = lookup.removeprefix("\\")
    else:
        best = find_symbol(conn, name)
        if not best or not best.get("_ambiguous") or best.get("_resolution_tier") == "fuzzy":
            return best, [], 0

    # Apply the path *inside* each resolver tier. A module-level helper
    # takes precedence over Class.helper, but two classes still need a choice.
    for query in (SYMBOL_BY_QUALIFIED, SYMBOL_BY_NAME):
        rows = conn.execute(
            f"""SELECT *, COUNT(*) OVER () AS match_count FROM ({query})
                WHERE ? IS NULL OR file_path = ?
                ORDER BY file_path, line_start, id LIMIT 20""",
            (lookup, path, path),
        ).fetchall()
        if rows:
            break
    else:
        return None, [], 0
    count = rows[0]["match_count"]
    if count == 1:
        return dict(rows[0]), [], 0
    return None, symbol_candidates(rows), count


@roam_capability(
    category="exploration",
    summary="Show indexed dependents a symbol change could affect.",
    inputs=["name"],
    outputs=["affected_symbols", "verdict"],
    examples=[
        "roam impact handleSave",
        "roam impact AuthService --hops 3",
    ],
    tags=["exploration", "blast", "agent"],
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
@click.command(name="impact")
@click.argument("name", metavar="SYMBOL")
@click.option(
    "--hops",
    type=int,
    default=None,
    help=(
        "limit displayed dependents to N hops (legacy alias for --depth). "
        "``--hops 1`` mirrors ``roam uses``; ``--hops 2`` shows callers "
        "of callers; useful to scope a refactor to a controlled radius."
    ),
)
@click.option(
    "--depth",
    type=int,
    default=3,
    show_default=True,
    help=(
        "cap BFS depth (number of hops). Conservative default keeps the "
        "command bounded for high-fan-in symbols (e.g. shared hooks with "
        "500+ callers). Use ``--hops 0`` or a large ``--depth`` for the "
        "full transitive radius."
    ),
)
@click.option(
    "--max-callers",
    type=int,
    default=100,
    show_default=True,
    help=(
        "display up to N dependents with full totals. When exceeded, the envelope sets "
        "``truncated: true`` and ``partial_success: true``; the first N "
        "callers are returned."
    ),
)
@click.option(
    "--timeout",
    type=float,
    default=30.0,
    show_default=True,
    help=(
        "time budget in seconds for the displayed traversal. Full totals, "
        "ranking and indirect references may require additional time."
    ),
)
@click.pass_context
def impact_cmd(ctx, name, hops, depth, max_callers, timeout):
    """Show indexed dependents a change to SYMBOL could affect.

    SYMBOL accepts a bare name, qualified name or exact repo path and name
    such as src/models.ts:Row. Disambiguate duplicates before measuring. Unlike
    ``uses`` (which lists direct callers), this command computes the
    transitive blast radius (bounded by default) including affected
    files and PageRank-weighted importance. Indexed reachability identifies
    investigation targets, not proven breakage or every possible runtime caller.
    Inspect traversal limits and partial-result fields before acting.

    \b
    Examples:
      roam impact handle_login
      roam impact User --depth 5
      roam impact useThemeClasses --max-callers 200 --timeout 60
      roam --json impact MyClass.method

    See also ``uses`` (direct callers only), ``preflight`` (full
    pre-change checklist), and ``trace`` (k-shortest call paths).
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    sarif_mode = ctx.obj.get("sarif") if ctx.obj else False
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0
    ensure_index()

    # ``--hops`` is the legacy alias; if user passed it, it overrides
    # ``--depth`` (preserves prior behavior of explicit unbounded
    # opt-in via large --hops). 0 means unbounded.
    if hops is not None:
        effective_depth = None if hops <= 0 else int(hops)
    else:
        effective_depth = None if depth <= 0 else int(depth)
    effective_max_callers = None if max_callers <= 0 else int(max_callers)
    deadline = (time.monotonic() + float(timeout)) if timeout and timeout > 0 else None

    # W607-T -- substrate-CALL-boundary warnings_out accumulator. cmd_impact
    # composes 4-5 substrate consumers (find_symbol resolution, the
    # build_symbol_graph builder, _collect_dependents BFS / sf-test lookup,
    # personalized_pagerank weighting, _find_indirect_refs registry scan).
    # Each helper has its own internal floors for the common-case error
    # shapes (the W336 ImportError swallow on personalized_pagerank is
    # preserved -- it's a distinct floor, NOT a substrate failure to
    # disclose), but a helper itself can still raise BEFORE producing a
    # safe floor (downstream SQL-shape refactor, networkx blowing up on a
    # corrupted edge row, build_symbol_graph import-time failure,
    # sqlite3.OperationalError on a missing table). The outer call sites in
    # ``impact()`` previously had no guards, so the envelope crashed whole.
    # W607-T wraps each substrate boundary with ``_run_check(phase, fn, *args)``
    # so the raise becomes a ``impact_<phase>_failed:<exc_class>:<detail>``
    # marker via ``_w607t_warnings_out`` and the envelope still emits the
    # remaining sections cleanly.
    #
    # Marker family ``impact_*`` -- distinct from W607-S's ``diagnose_*``,
    # W607-R's ``preflight_*``, W607-Q's ``pr_risk_*``, W607-P's ``audit_*``,
    # W607-O's ``dashboard_*``, W607-N's ``doctor_*``, W607-M's ``health_*``,
    # W607-L's ``minimap_*``, W607-K's ``describe_*``. The marker-prefix
    # discipline test pins this closed-enum distinction.
    #
    # Empty bucket -> byte-identical envelope (no warnings_out key in
    # either summary or top-level, no W607-T-driven partial_success flip;
    # the W1242 resolution-disclosure path still flips partial_success on
    # its own axis).
    _w607t_warnings_out: list[str] = []

    def _run_check(phase: str, fn, *args, default=None, **kwargs):
        """Run one substrate helper with W607-T marker emission.

        On a clean call the result is returned as-is. On an uncaught
        exception (the helper itself raised before producing its own
        floor value), surface a ``impact_<phase>_failed:<exc_class>:<detail>``
        marker via ``_w607t_warnings_out`` and return *default* -- the
        envelope still emits cleanly with the remaining substrates.
        """
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 -- top-level disclosure
            _w607t_warnings_out.append(f"impact_{phase}_failed:{type(exc).__name__}:{exc}")
            return default

    # W607-BB -- ADDITIVE plumbing on top of the W607-T substrate-CALL
    # markers. W607-T already wrapped the five substrate-helper boundaries
    # (resolve_symbol / build_graph / collect_dependents / indirect_refs /
    # verdict_synthesis); W607-BB extends marker coverage to the
    # AGGREGATION-PHASE boundaries that W607-T left unguarded:
    #
    #   - ``weighted_impact``    -- ``sum(...) + round(..., 6)`` rollup
    #                               (W336/W439 weighted-impact rounding axis)
    #   - ``risk_classify``      -- ``_impact_risk_level(...)`` domain tier
    #   - ``risk_normalize``     -- ``normalize_risk_level(...) + risk_rank(...)``
    #                               canonical-projection cluster
    #   - ``auto_log``           -- active-run ledger write (silent no-op if
    #                               no run is active, but the underlying
    #                               ``auto_log`` can still raise on HMAC
    #                               chain misshape or filesystem failures)
    #   - ``serialize_sarif``    -- ``impact_to_sarif(...)`` projection
    #                               (only fires on --sarif paths)
    #
    # cmd_impact is the BLAST-RADIUS COMPANION to cmd_preflight (the
    # AGENT-OS PRE-EDIT SAFETY GATE) per CLAUDE.md LAW 1. cmd_preflight
    # delegates to the same blast-radius substrate cmd_impact owns. A
    # silent crash inside an aggregation-phase boundary here would either
    # (a) propagate up through preflight and defeat the change-safety gate,
    # or (b) crash the standalone blast-radius envelope after all five
    # substrate signals were already gathered. W607-BB wraps the post-
    # compute boundaries so the envelope still surfaces a marker even
    # when the aggregation phase itself raises.
    #
    # Marker family ``impact_*`` -- same family as W607-T (additive, not a
    # separate prefix). Empty bucket -> byte-identical envelope.
    _w607bb_warnings_out: list[str] = []

    def _run_check_bb(phase: str, fn, *args, default=None, **kwargs):
        """Run one aggregation-phase boundary with W607-BB marker emission.

        Mirror of ``_run_check`` shape (same ``impact_<phase>_failed:``
        marker family) but writes into ``_w607bb_warnings_out`` so the
        additive bucket stays distinguishable in tests + audits.
        """
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 -- top-level disclosure
            _w607bb_warnings_out.append(f"impact_{phase}_failed:{type(exc).__name__}:{exc}")
            return default

    with open_db(readonly=True) as conn:
        sym, candidates, candidate_count = _run_check(
            "resolve_symbol", _impact_target, conn, name, default=(None, [], 0)
        )
        if sym is None:
            # W1272 — Pattern-2c Convention (c): unresolved is a real
            # success of "I tried and there's nothing to analyze". The
            # envelope discloses resolution=unresolved + partial_success
            # so downstream agents see the degraded outcome explicitly,
            # but the exit code stays 0 so CI doesn't conflate a
            # name-typo with a tool/IO failure. Pre-W1272 this branch
            # auto-logged the miss + raised SystemExit(1); per the
            # W1268 audit the auto-log is reserved for success-path
            # blast-radius events and exit-0 is the canonical
            # Convention (c) shape (cf. cmd_dead --extinction).
            #
            # W1277 — RESTORE auto_log on the unresolved path. The W1276
            # "no auto_log on not-found" stance created a signal-loss
            # risk on the replay-narration surface: when an agent runs
            # ``roam impact <typo>`` and gets a Convention-c envelope
            # back, the run ledger no longer carried any trace that the
            # attempt happened. Under Convention (c), unresolved IS a
            # real success (of the "nothing to analyze" kind), so it
            # belongs in the agent-decision timeline alongside resolved
            # attempts. The envelope's partial_success=True + the
            # ``resolution: unresolved`` field on summary let the
            # replay-narrator render "agent tried to impact <name> →
            # unresolved" rather than rendering silence.
            unresolved_disclosure = resolution_disclosure("unresolved", target=name or "")
            # Keep the W641 compatibility floor on every envelope. No risk
            # assessment was performed for a missing or ambiguous definition.
            _not_found_canonical = normalize_risk_level("low") or "low"
            _nf_summary: dict = {
                "verdict": f"Symbol '{name}' not found. Impact was not measured.",
                "partial_success": True,
                "state": "not_found",
                "risk_classification": "unknown",
                "risk_level_canonical": _not_found_canonical,
                "risk_rank": risk_rank(_not_found_canonical),
                **unresolved_disclosure,
            }
            _nf_kwargs: dict = {
                "summary": _nf_summary,
                "symbol": name or "",
                "risk_classification": "unknown",
                "risk_level_canonical": _not_found_canonical,
                "risk_rank": risk_rank(_not_found_canonical),
                **unresolved_disclosure,
            }
            if candidates:
                hint = "Use the exact file path and qualified name. If these repeat, check the listed lines."
                _nf_summary.update(
                    state="ambiguous",
                    verdict=f"Ambiguous symbol '{name}' matches {candidate_count} definitions. Impact was not measured.",
                    candidate_count=candidate_count,
                    candidates_truncated=len(candidates) < candidate_count,
                )
                _nf_kwargs.update(candidates=candidates, hint=hint)
            # W607-T -- surface substrate-CALL markers on the not-found path.
            # partial_success is already True on this branch (unresolved
            # disclosure), but we still thread warnings_out top-level +
            # summary mirror so consumers see the raise that landed us here.
            # W607-T + W607-BB — combine substrate-CALL and aggregation-phase
            # buckets BEFORE threading into the envelope so consumers see the
            # full degradation lineage in marker-emission order. Empty
            # combined bucket on the not-found path collapses to no
            # warnings_out keys (no envelope-shape change).
            _combined_nf = list(_w607t_warnings_out) + list(_w607bb_warnings_out)
            if _combined_nf:
                _nf_summary["warnings_out"] = list(_combined_nf)
                _nf_kwargs["warnings_out"] = list(_combined_nf)
            not_found_env = json_envelope("impact", **_nf_kwargs)
            # W1277 — auto-log the unresolved attempt for replay-narration
            # provenance. Silent no-op if no active run.
            # W607-BB — wrap the active-run write so HMAC chain-misshape /
            # filesystem failures / .roam/runs corruption surface as
            # ``impact_auto_log_failed:...`` instead of crashing the
            # envelope after it was already built.
            _run_check_bb(
                "auto_log",
                auto_log,
                not_found_env,
                action="impact",
                target=name or "",
                default=None,
            )
            # W607-BB — if ``auto_log`` raised, rebuild the not-found envelope
            # so the marker reaches the JSON output. Empty bucket (clean
            # auto_log) -> not_found_env stays byte-identical to the version
            # already built above.
            if _w607bb_warnings_out and not any(
                m.startswith("impact_auto_log_failed:") for m in (_nf_summary.get("warnings_out") or [])
            ):
                _combined_nf = list(_w607t_warnings_out) + list(_w607bb_warnings_out)
                _nf_summary["warnings_out"] = list(_combined_nf)
                _nf_kwargs["warnings_out"] = list(_combined_nf)
                not_found_env = json_envelope("impact", **_nf_kwargs)
            if sarif_mode:
                from roam.output.sarif import impact_to_sarif, with_sarif_disclosures, write_sarif

                report = with_sarif_disclosures(impact_to_sarif(not_found_env), [_nf_summary["verdict"]])
                click.echo(write_sarif(report))
            elif json_mode:
                click.echo(to_json(not_found_env))
            elif candidates:
                click.echo(f"VERDICT: {_nf_summary['verdict']} {hint}")
                for candidate in candidates:
                    click.echo(f"  {candidate['symbol']} (line {candidate['line']})")
            else:
                # Preserve the suggestion list in text mode — it remains
                # the most useful next step for a human user staring at a
                # typo. ``symbol_not_found`` is text-only here (json_mode
                # is False).
                click.echo(symbol_not_found(conn, name, json_mode=False))
            return
        sym_id = sym["id"]
        # W1242 / W1249 — Pattern-2 variant-D: ``find_symbol`` stamps
        # ``_resolution_tier`` on the returned row so the envelope can
        # distinguish a fully-resolved success from a degraded fuzzy-match
        # success that may have landed on a different target. Drives the
        # resolution disclosure merged into every envelope branch below +
        # the optional verdict suffix.
        resolution_tier = sym.get("_resolution_tier", "symbol")
        resolution_block = resolution_disclosure(resolution_tier, target=sym["qualified_name"] or sym["name"])
        resolution_block["target_location"] = loc(sym["file_path"], sym["line_start"])

        if not json_mode and not sarif_mode:
            click.echo(
                f"{abbrev_kind(sym['kind'])}  {sym['qualified_name'] or sym['name']}  {loc(sym['file_path'], sym['line_start'])}"
            )
            click.echo()

        # W607-T -- the graph builder is the next substrate. Floor to an
        # empty ``nx.DiGraph()`` so the isolated/in-graph branch catches a
        # failure uniformly (sym_id is never in an empty graph -> the
        # not_in_graph envelope path fires with the marker attached).
        # ``build_symbol_graph`` is imported at module top-level (hoisted
        # from the old lazy ``try/except ImportError`` block per W607-T) so
        # tests can monkeypatch it at the module-attribute boundary.
        import networkx as _nx_for_floor

        G = _run_check(
            "build_graph",
            build_symbol_graph,
            conn,
            default=_nx_for_floor.DiGraph(),
        )
        if sym_id not in G:
            # W641-followup-A — canonical risk-LEVEL projection. A symbol
            # outside the dependency graph has no measurable blast radius —
            # rank "low" by W631 polarity. Emitted unconditionally so a
            # downstream agent reading the envelope can floor-compare without
            # branching on the not-in-graph state.
            _ngraph_canonical = normalize_risk_level("low") or "low"
            verdict = f"Symbol '{name}' exists in the index but is not in the dependency graph."
            if resolution_tier == "fuzzy":
                verdict = f"{verdict} [fuzzy resolution -- target '{sym['qualified_name'] or sym['name']}' may not be what you meant]"
            if _w607t_warnings_out:
                verdict = f"Dependency graph unavailable for '{name}'. Impact was not measured."
            tip = f"Run `roam index` to rebuild the graph, or use `roam symbol {name}` to view raw symbol data."
            _ng_summary: dict = {
                "verdict": verdict,
                "affected_symbols": 0,
                "affected_files": 0,
                "in_graph": False,
                "risk_classification": "unknown",
                "risk_level_canonical": _ngraph_canonical,
                "risk_rank": risk_rank(_ngraph_canonical),
                # W331: stamp definitions so MCP consumers see the
                # same envelope shape even when the target is not in
                # the dependency graph.
                "affected_symbols_definition": BLAST_RADIUS_AFFECTED_SYMBOLS,
                "affected_files_definition": BLAST_RADIUS_AFFECTED_FILES,
                # W1242 — Pattern-2 variant-D resolution disclosure.
                **resolution_block,
            }
            _ng_kwargs: dict = {
                "budget": token_budget,
                "summary": _ng_summary,
                "symbol": sym["qualified_name"] or sym["name"],
                "tip": tip,
                "direct_dependents": {},
                "affected_file_list": [],
                "indirect_refs": [],
                "risk_classification": "unknown",
                "risk_level_canonical": _ngraph_canonical,
                "risk_rank": risk_rank(_ngraph_canonical),
                **resolution_block,
            }
            # W607-T -- surface substrate-CALL markers on the not-in-graph
            # path (also fires when build_graph failed and floored to an
            # empty DiGraph). partial_success flips True so consumers see
            # the substrate degradation alongside the missing-from-graph
            # state.
            # W607-T + W607-BB — combine both buckets BEFORE threading into
            # the envelope so the not-in-graph degradation lineage is visible
            # in marker-emission order.
            _combined_ng = list(_w607t_warnings_out) + list(_w607bb_warnings_out)
            if _combined_ng:
                _ng_summary["warnings_out"] = list(_combined_ng)
                _ng_summary["partial_success"] = True
                _ng_kwargs["warnings_out"] = list(_combined_ng)
                _ng_kwargs["partial_success"] = True
            not_in_graph_env = json_envelope("impact", **_ng_kwargs)
            # W15.2 — auto-log into the active run. Silent no-op if no run.
            # W607-BB — wrap so HMAC chain-misshape / fs failures surface as
            # ``impact_auto_log_failed:...`` instead of crashing.
            _run_check_bb(
                "auto_log",
                auto_log,
                not_in_graph_env,
                action="impact",
                target=name or "",
                default=None,
            )
            # W607-BB — rebuild on auto_log raise so the marker reaches the
            # JSON output. Empty bucket -> envelope is byte-identical.
            if _w607bb_warnings_out and not any(
                m.startswith("impact_auto_log_failed:") for m in (_ng_summary.get("warnings_out") or [])
            ):
                _combined_ng = list(_w607t_warnings_out) + list(_w607bb_warnings_out)
                _ng_summary["warnings_out"] = list(_combined_ng)
                _ng_summary["partial_success"] = True
                _ng_kwargs["warnings_out"] = list(_combined_ng)
                _ng_kwargs["partial_success"] = True
                not_in_graph_env = json_envelope("impact", **_ng_kwargs)
            if sarif_mode:
                # W1165: SARIF projection for CI / GitHub Code Scanning.
                # The auto_log call above stays identical across formats so
                # the audit ledger is invariant.
                from roam.output.sarif import impact_to_sarif, write_sarif

                click.echo(write_sarif(impact_to_sarif(not_in_graph_env)))
            elif json_mode:
                click.echo(to_json(not_in_graph_env))
            else:
                click.echo(f"{verdict}\n  Tip: {tip}")
            return

        # Traversal and PageRank only read the graph. The builder inserts nodes
        # and incoming sources in ID order, so the view keeps the same first
        # callers as a reversed copy even when the display cap fires.
        RG = G.reverse(copy=False)
        # W607-T -- _collect_dependents composes BFS + sf-test SQL lookups,
        # either of which can raise on a corrupted edge row or SQL-shape
        # regression. Floor to the same 6-tuple shape downstream consumers
        # expect. Keep a failure sentinel so an empty floor cannot become
        # a successful leaf result when the independent full pass fails.
        _collect_floor = (
            set(),  # dependents
            set(),  # affected_files
            set(),  # direct_callers
            {},  # by_kind
            set(),  # sf_test_files
            {"hit_caller_cap": False, "hit_depth_cap": False, "hit_timeout": False, "failed": True},
        )
        (
            dependents,
            affected_files,
            direct_callers,
            by_kind,
            sf_test_files,
            bfs_state,
        ) = _run_check(
            "collect_dependents",
            _collect_dependents,
            G,
            RG,
            sym_id,
            conn,
            max_hops=effective_depth,
            max_callers=effective_max_callers,
            deadline=deadline,
            default=_collect_floor,
        )
        truncated = bfs_state["hit_caller_cap"] or bfs_state["hit_depth_cap"] or bfs_state["hit_timeout"]
        if bfs_state["hit_timeout"]:
            run_state = "timeout"
        elif bfs_state["hit_caller_cap"]:
            run_state = "caller_cap"
        elif bfs_state["hit_depth_cap"]:
            run_state = "depth_cap"
        else:
            run_state = "ok"

        # A complete BFS is the full reverse closure. Count it once, excluding
        # only the target's own file. A cap, timeout or collection failure
        # needs the independent full pass to retain preflight count parity.
        own_file_path = sym["file_path"]
        affected_files.discard(own_file_path)
        total_symbols, total_files = len(dependents), len(affected_files)
        graph_files = affected_files
        collection_failed = bfs_state.get("failed", False)
        total_scope = "exact"
        if truncated or collection_failed:
            totals = _run_check(
                "blast_total",
                _uncapped_blast_total,
                G,
                RG,
                sym_id,
                own_file_path,
            )
            if totals is None:
                total_scope = "unknown" if collection_failed else "lower_bound"
                truncated = True
                run_state = "incomplete"
            else:
                total_symbols, graph_files = totals
                total_files = len(graph_files)
                if collection_failed:
                    run_state = "incomplete"
                    truncated = True
        displayed_symbols = len(dependents)
        displayed_files = len(affected_files)
        cap_applied = total_symbols > displayed_symbols or total_files > displayed_files

        # Personalized PageRank for distance-weighted importance (Gleich 2015).
        # W336 — use the shared ``personalized_pagerank`` helper so we get the
        # numpy-free degree-based fallback when scipy/numpy aren't installed.
        # The bare ``nx.pagerank`` call previously raised ImportError on such
        # environments, the bare ``except`` swallowed it, ppr stayed empty,
        # and weighted_impact silently zeroed regardless of true blast radius.
        ppr: dict[int, float] = {}
        if dependents:
            try:
                from roam.graph.pagerank import personalized_pagerank

                ppr = _run_check(
                    "personalized_pagerank", personalized_pagerank, RG, {sym_id: 1.0}, alpha=0.85, default={}
                )
            except ImportError as _exc:
                from roam.observability import log_swallowed

                log_swallowed("cmd_impact:personalized_pagerank", _exc)

        # A graph leaf may still be dispatched through a string registry
        # (including Roam's own CLI), or have convention-only Apex tests.
        # Request one extra site so exactly 50 matches remain complete.
        indirect_limit = 50
        indirect_refs = _run_check(
            "indirect_refs",
            _find_indirect_refs,
            conn,
            sym,
            graph_files,
            limit=indirect_limit + 1,
            warnings_out=_w607t_warnings_out,
            default=[],
        )
        registry_warnings = [w for w in _w607t_warnings_out if w.startswith("impact_indirect_refs_failed:")]
        indirect_truncated = len(indirect_refs) > indirect_limit
        if indirect_truncated:
            indirect_refs = indirect_refs[:indirect_limit]
            truncated = True
            if run_state == "ok":
                run_state = "indirect_ref_cap"
        if not total_symbols and indirect_refs and run_state == "ok":
            run_state = "indirect_only"
        if not dependents and not truncated and not total_symbols and not indirect_refs and not sf_test_files:
            # W641-followup-A — canonical risk-LEVEL projection. A leaf
            # symbol with zero dependents is the safest possible state:
            # canonical rank "low" (W631 floor). Augment the verdict with
            # the canonical bucket per LAW 6 (verdict line works standalone).
            _no_dep_canonical = normalize_risk_level("low") or "low"
            no_dep_verdict = f"no dependents found in the index (risk_level {_no_dep_canonical})"
            if registry_warnings:
                no_dep_verdict = "No indexed dependents. Indirect reference scan incomplete."
            if resolution_tier == "fuzzy":
                no_dep_verdict = f"{no_dep_verdict} [fuzzy resolution -- target '{sym['qualified_name'] or sym['name']}' may not be what you meant]"
            _nd_summary: dict = {
                "verdict": no_dep_verdict,
                "affected_symbols": 0,
                "affected_files": 0,
                "state": "incomplete" if registry_warnings else "no_dependents",
                "risk_level_canonical": _no_dep_canonical,
                "risk_rank": risk_rank(_no_dep_canonical),
                # W331: even on the leaf-symbol path the consumer
                # still needs to know what these zero counts measure.
                "affected_symbols_definition": BLAST_RADIUS_AFFECTED_SYMBOLS,
                "affected_files_definition": BLAST_RADIUS_AFFECTED_FILES,
                "weighted_impact_definition": WEIGHTED_IMPACT_DEFINITION,
                "reach_pct_definition": REACH_PCT_DEFINITION,
                # W1242 — Pattern-2 variant-D resolution disclosure.
                **resolution_block,
            }
            if registry_warnings:
                _nd_summary["risk_classification"] = "unknown"
            _nd_kwargs: dict = {
                "budget": token_budget,
                "summary": _nd_summary,
                "symbol": sym["qualified_name"] or sym["name"],
                "affected_symbols": 0,
                "affected_files": 0,
                "direct_dependents": {},
                "affected_file_list": [],
                "risk_level_canonical": _no_dep_canonical,
                "risk_rank": risk_rank(_no_dep_canonical),
                **resolution_block,
            }
            if registry_warnings:
                _nd_kwargs["risk_classification"] = "unknown"
            # W607-T -- surface substrate-CALL markers on the leaf path.
            # Empty bucket -> byte-identical envelope. Non-empty bucket ->
            # warnings_out at top-level AND summary mirror, plus
            # partial_success=True so consumers see the substrate
            # degradation even on a no-dependents leaf.
            # W607-T + W607-BB — combine both buckets BEFORE threading into
            # the envelope so the leaf-symbol degradation lineage is visible
            # in marker-emission order.
            _combined_nd = list(_w607t_warnings_out) + list(_w607bb_warnings_out)
            if _combined_nd:
                _nd_summary["warnings_out"] = list(_combined_nd)
                _nd_summary["partial_success"] = True
                _nd_kwargs["warnings_out"] = list(_combined_nd)
                _nd_kwargs["partial_success"] = True
            no_dep_env = json_envelope("impact", **_nd_kwargs)
            # W15.2 — auto-log into the active run. Silent no-op if no run.
            # W607-BB — wrap auto_log so HMAC chain-misshape / fs failures
            # surface as ``impact_auto_log_failed:...`` markers.
            _run_check_bb(
                "auto_log",
                auto_log,
                no_dep_env,
                action="impact",
                target=name or "",
                default=None,
            )
            # W607-BB — rebuild on auto_log raise so the marker reaches the
            # JSON output. Empty bucket -> envelope is byte-identical.
            if _w607bb_warnings_out and not any(
                m.startswith("impact_auto_log_failed:") for m in (_nd_summary.get("warnings_out") or [])
            ):
                _combined_nd = list(_w607t_warnings_out) + list(_w607bb_warnings_out)
                _nd_summary["warnings_out"] = list(_combined_nd)
                _nd_summary["partial_success"] = True
                _nd_kwargs["warnings_out"] = list(_combined_nd)
                _nd_kwargs["partial_success"] = True
                no_dep_env = json_envelope("impact", **_nd_kwargs)
            if sarif_mode:
                # W1165: SARIF projection for CI / GitHub Code Scanning.
                from roam.output.sarif import impact_to_sarif, with_sarif_disclosures, write_sarif

                report = impact_to_sarif(no_dep_env)
                if registry_warnings:
                    report = with_sarif_disclosures(report, [no_dep_verdict])
                click.echo(write_sarif(report))
            elif json_mode:
                click.echo(to_json(no_dep_env))
            else:
                click.echo(f"VERDICT: {no_dep_verdict}")
                for warning in registry_warnings:
                    click.echo(f"Indirect reference scan incomplete. {warning}", err=True)
            return

        # W607-BB — wrap the weighted_impact rollup compute. This is the
        # W336/W439 weighted-impact rounding axis (widened from 4 -> 6
        # decimals so per-node PageRank values on a 20k-symbol graph stay
        # non-zero). A malformed ppr dict (non-float values from a future
        # personalized_pagerank refactor) would raise TypeError on the
        # sum(...) generator; the wrap floors to ``0.0`` so the envelope
        # still emits the raw dependents/affected_files counts alongside
        # the marker. The rounding stays canonical (round(..., 6) per W336),
        # NOT the historical truncation that W439 sealed.
        def _compute_weighted_impact() -> float:
            return sum(ppr.get(d, 0) for d in dependents)

        weighted_impact = _run_check_bb(
            "weighted_impact",
            _compute_weighted_impact,
            default=0.0,
        )

        # W607-T -- the verdict synthesis is the only purely-arithmetic
        # substrate here, but a corrupted graph (len(G) == 0 while
        # dependents is non-empty) would still emit a usable verdict --
        # the wrap is precautionary. Keep synthesis failures distinct
        # from a valid zero.
        verdict, reach_pct = _run_check(
            "verdict_synthesis",
            _impact_verdict,
            dependents,
            affected_files,
            len(G),
            affected_count=total_symbols,
            affected_files_count=total_files,
            default=("Impact verdict unavailable", 0.0),
        )
        if total_scope != "exact":
            verdict = f"Impact total unavailable — {displayed_symbols} dependent symbols observed"
        elif collection_failed:
            verdict += " — dependent listings unavailable"
        elif cap_applied:
            # W335/W342 Pattern-3a — the verdict COUNT above is the honest
            # uncapped total (agrees with preflight); the LISTED dependents are
            # capped for response size. Disclose the display cap LOUDLY so an
            # agent reading only the verdict knows the symbol/file lists are a
            # subset, NOT that the count itself is partial (Pattern-1 variant-D
            # lineage disclosure). Imperative, concrete (LAWs 2, 4).
            _limit_notes = []
            _raise_flags = []
            if bfs_state["hit_timeout"]:
                _limit_notes.append(f"timeout={timeout}s")
                _raise_flags.append("--timeout")
            if bfs_state["hit_caller_cap"]:
                _limit_notes.append(f"max-callers={effective_max_callers}")
                _raise_flags.append("--max-callers")
            if bfs_state["hit_depth_cap"]:
                flag = "hops" if hops is not None else "depth"
                _limit_notes.append(f"{flag}={effective_depth}")
                _raise_flags.append(f"--{flag}")
            _cap_cause = f" ({', '.join(_limit_notes)})" if _limit_notes else ""
            # Name the exact flag(s) that capped the display so the next step is
            # executable (CONSTRAINT 12, LAW 2). Falls back to --max-callers.
            _raise = "/".join(_raise_flags) if _raise_flags else "--max-callers"
            verdict = (
                f"{verdict} — listing {displayed_symbols} of {total_symbols} affected symbols"
                f"{_cap_cause}; raise {_raise} to list more"
            )
        if indirect_truncated:
            verdict += f" — showing the first {indirect_limit} indirect reference candidates"
        elif not total_symbols and indirect_refs:
            verdict += f" — review {len(indirect_refs)} indirect reference site(s)"
        if not total_symbols and sf_test_files:
            verdict += f" — review {len(sf_test_files)} Salesforce convention test(s)"
        # W1242 — Pattern-2 variant-D: surface fuzzy-resolution in the verdict
        # so text-only consumers see the degradation. The exact target the
        # resolver landed on goes into the suffix so an agent can decide to
        # re-run with the precise qualified name.
        if resolution_tier == "fuzzy":
            verdict = (
                f"{verdict} [fuzzy resolution -- "
                f"target '{sym['qualified_name'] or sym['name']}' may not be what you meant]"
            )

        # W641-followup-A — canonical risk-LEVEL projection. The local
        # 4-tier blast-radius polarity (Large/Moderate/Small/None — see
        # ``_impact_verdict`` + ``_impact_risk_level``) projects onto the
        # canonical W631 vocabulary via :func:`normalize_risk_level`. The
        # ``or "low"`` floor mirrors the W531 CI-safety lesson (a typo'd
        # label must NOT promote a finding into a CI-failing rank) and
        # matches the same pattern as cmd_pr_risk's W641 emit. The integer
        # ``risk_rank`` floor lets cross-command consumers compare blast
        # radius against e.g. ``migration_plan --max-risk medium`` without
        # re-deriving the W631 rank table at the call site (Pattern-3a).
        # W607-BB — wrap the domain-tier classify + canonical-projection
        # cluster. A future signature change on ``_impact_risk_level``
        # (e.g. accepting weighted_impact as a third argument) or a
        # ``normalize_risk_level`` regression would raise here; the wrap
        # floors both axes to the W631 "low" rank + integer 1 so the
        # envelope still emits the raw callers/callees lists with a
        # ``risk_level_canonical: "low"`` sentinel and a
        # ``risk_classification: "unknown"`` summary mirror (set below
        # only if classify or normalize raised).
        # W335/W342 — classify on the HONEST uncapped total + true reach_pct
        # so the risk tier agrees with preflight's blast severity rather than
        # being understated by the display cap.
        _impact_domain_level = _run_check_bb(
            "risk_classify",
            _impact_risk_level,
            total_symbols,
            reach_pct,
            default=None,
        )
        # Domain-tier raised -> mark classification unknown so the envelope
        # discloses the degraded outcome.
        _risk_classification_state = "unknown" if _impact_domain_level is None else "classified"
        risk_level_canonical = _run_check_bb(
            "risk_normalize",
            lambda level: normalize_risk_level(level) or "low",
            _impact_domain_level,
            default="low",
        )
        risk_rank_int = _run_check_bb(
            "risk_normalize",
            risk_rank,
            risk_level_canonical,
            default=1,
        )
        # Verdict augmentation per LAW 6 (line works standalone): append the
        # canonical risk_level in a closed-enum parenthesis so a consumer
        # parsing only the verdict string sees the canonical bucket directly.
        if total_scope != "exact" or any(
            marker.startswith(("impact_risk_normalize_failed:", "impact_verdict_synthesis_failed:"))
            for marker in _w607t_warnings_out + _w607bb_warnings_out
        ):
            _risk_classification_state = "unknown"
        if _risk_classification_state == "classified":
            verdict = f"{verdict} (risk_level {risk_level_canonical})"
        else:
            verdict += " (risk classification unknown)"

        # Build the full envelope so we can both auto-log and emit it.
        # Look up global PageRank for dependent symbols (used in JSON path and
        # in text-mode "Affected files" ranking).
        global_pr = {}
        if affected_files:
            pr_rows = _run_check(
                "global_pagerank",
                batched_in,
                conn,
                "SELECT symbol_id, pagerank FROM graph_metrics WHERE symbol_id IN ({ph})",
                dependents,
                default=[],
            )
            global_pr = {r["symbol_id"]: r["pagerank"] for r in pr_rows if r["pagerank"] is not None}

        json_deps = {ek: [{"name": i[1], "kind": i[0], "file": i[2]} for i in items] for ek, items in by_kind.items()}
        # Build affected file list with importance scores.
        # File importance = max PageRank of any dependent symbol in that file.
        file_importance: dict[str, float] = {}
        for dep_id in dependents:
            node = G.nodes.get(dep_id, {})
            fp = node.get("file_path", "?")
            if fp not in affected_files:
                continue
            pr_val = global_pr.get(dep_id, ppr.get(dep_id, 0.0))
            if isinstance(pr_val, (int, float)) and pr_val > file_importance.get(fp, 0.0):
                file_importance[fp] = pr_val

        affected_file_dicts = [
            {"path": fp, "importance": round(file_importance.get(fp, 0.0), 6)} for fp in sorted(affected_files)
        ]
        limits_block = {
            "depth": effective_depth,
            "max_callers": effective_max_callers,
            "timeout_s": float(timeout) if timeout and timeout > 0 else None,
        }
        # W1242 — Pattern-2 variant-D: partial_success is true when EITHER
        # the BFS truncated OR the resolver landed on a fuzzy match. Both
        # conditions degrade the verdict's reliability; agents need to see
        # both via one flag.
        is_partial = truncated or resolution_tier != "symbol"
        # W335/W342 Pattern-3a — cap-disclosure block. The reported COUNT
        # (``affected_symbols`` / ``affected_files``) is now the TRUE uncapped
        # total so it AGREES with preflight; the displayed lists stay capped.
        # ``cap_applied`` + ``displayed`` + ``total`` make the truncation LOUD
        # (Pattern-1 variant-D lineage disclosure) so a consumer comparing
        # impact↔preflight sees the same number AND knows the listed subset is
        # capped. Stamped on both summary and top-level for either reader.
        metric = (
            BLAST_RADIUS_AFFECTED_TOTAL
            if total_scope == "exact"
            else "Displayed dependents only. Full reverse reachability unavailable."
        )
        weight_scope = "displayed" if cap_applied or total_scope == "lower_bound" else "full"
        if (
            (total_symbols and not ppr)
            or total_scope == "unknown"
            or any(m.startswith("impact_weighted_impact_failed:") for m in _w607bb_warnings_out)
        ):
            weight_scope = "unavailable"
        _cap_block: dict = {
            "total_scope": total_scope,
            "weighted_impact_scope": weight_scope,
            "risk_classification": _risk_classification_state,
            "indirect_refs_truncated": indirect_truncated,
            "affected_symbols_total": total_symbols,
            "affected_files_total": total_files,
            "cap_applied": cap_applied,
            "displayed": displayed_symbols,
            "total": total_symbols,
            "displayed_files": displayed_files,
        }
        _success_summary: dict = {
            "verdict": verdict,
            # W335/W342 — TRUE uncapped totals (match preflight). The capped
            # display subset is surfaced via ``displayed`` / ``displayed_files``
            # in the cap-disclosure block below.
            "affected_symbols": total_symbols,
            "affected_files": total_files,
            **_cap_block,
            # W336 — widen rounding from 4 -> 6 decimals. Per-node PageRank
            # values on a 20k-symbol graph fall in the 1e-5 to 1e-3 range,
            # so 4-decimal rounding truncated legitimate small sums to 0
            # even when 100 affected symbols were reached. 6 decimals
            # keeps the value human-readable AND non-zero for any real
            # blast radius.
            "weighted_impact": round(weighted_impact, 6),
            "reach_pct": round(reach_pct, 1),
            # W641-followup-A — canonical W631 risk-LEVEL projection +
            # integer rank. Projected from the local domain blast-radius
            # tier via ``_impact_risk_level`` so cross-command floor
            # comparators ("is this impact worse than migration_plan's
            # ``--max-risk medium``?") work without each consumer
            # re-deriving the threshold table at the call site (Pattern-3a).
            "risk_level_canonical": risk_level_canonical,
            "risk_rank": risk_rank_int,
            # W607-BB -- RISK-CLASSIFY DEGRADATION sentinel. When the
            # ``risk_classify`` boundary raises (and the classify result
            # floors to ``None``), surface ``risk_classification: "unknown"``
            # so the agent sees the degraded outcome alongside the canonical
            # floor ("low") rather than mistaking the floor for a real
            # classification. Empty bucket -> ``"classified"`` (clean path).
            "risk_classification": _risk_classification_state,
            "sf_convention_tests": len(sf_test_files),
            "truncated": truncated,
            "partial_success": is_partial,
            "state": run_state,
            "limits": limits_block,
            # W331: stamp definitions so consumers know exactly what
            # the four blast-radius numbers represent. Strings live
            # in roam.output.metric_definitions to prevent drift
            # between cmd_impact and cmd_preflight.
            "affected_symbols_definition": BLAST_RADIUS_AFFECTED_SYMBOLS,
            "affected_files_definition": BLAST_RADIUS_AFFECTED_FILES,
            # W335/W342 Pattern-3a — name the EXACT computation behind the
            # uncapped totals so impact↔preflight are provably the same
            # metric. Both run nx.descendants over the reverse graph.
            "affected_metric_definition": metric,
            "weighted_impact_definition": WEIGHTED_IMPACT_DEFINITION,
            "reach_pct_definition": REACH_PCT_DEFINITION,
            # W1242 — Pattern-2 variant-D resolution disclosure. The
            # helper sets ``partial_success`` to ``resolution != "symbol"``,
            # so we override above with the combined-OR semantics.
            **{k: v for k, v in resolution_block.items() if k != "partial_success"},
        }
        _success_kwargs: dict = {
            "budget": token_budget,
            "summary": _success_summary,
            "symbol": sym["qualified_name"] or sym["name"],
            # W335/W342 — TRUE uncapped totals (match preflight) at top-level
            # too; cap-disclosure block names the displayed subset.
            "affected_symbols": total_symbols,
            "affected_files": total_files,
            **_cap_block,
            "affected_metric_definition": metric,
            "weighted_impact": round(weighted_impact, 6),
            "reach_pct": round(reach_pct, 1),
            # W641-followup-A — top-level mirror of summary.risk_level_canonical
            # / summary.risk_rank so consumers reading the top-level envelope
            # (not just ``summary``) get the same canonical bucket without
            # re-deriving it. Mirrors the W641 cmd_pr_risk pattern.
            "risk_level_canonical": risk_level_canonical,
            "risk_rank": risk_rank_int,
            "direct_dependents": json_deps,
            "affected_file_list": affected_file_dicts,
            "sf_convention_tests": sorted(sf_test_files),
            "indirect_refs": indirect_refs,
            "truncated": truncated,
            "partial_success": is_partial,
            "state": run_state,
            "limits": limits_block,
            **{k: v for k, v in resolution_block.items() if k != "partial_success"},
        }
        # W607-T -- surface substrate-CALL markers on the success path.
        # Empty bucket -> byte-identical envelope (no warnings_out keys
        # added; no partial_success flip from this axis -- the W1242
        # resolution-disclosure + truncation axes still flip it on their
        # own). Non-empty bucket -> warnings_out at top-level AND summary
        # mirror, plus summary.partial_success=True so the agent can
        # distinguish "clean impact" from "impact ran with substrate
        # degradation" via the summary alone.
        # W607-T + W607-BB -- combine substrate-CALL and aggregation-phase
        # buckets BEFORE threading into the envelope. Both buckets share the
        # ``impact_*`` marker family (W607-BB is additive coverage of
        # aggregation-phase boundaries on top of W607-T's helper-call
        # boundaries). Empty combined bucket -> byte-identical envelope (no
        # warnings_out keys added; no partial_success flip from this axis --
        # the W1242 resolution-disclosure + truncation axes still flip it on
        # their own). Non-empty bucket -> warnings_out at top-level AND
        # summary mirror, plus summary.partial_success=True so the agent can
        # distinguish "clean impact" from "impact ran with substrate
        # degradation" via the summary alone.
        _combined_warnings_out = list(_w607t_warnings_out) + list(_w607bb_warnings_out)
        if _combined_warnings_out:
            _success_summary["warnings_out"] = list(_combined_warnings_out)
            _success_summary["partial_success"] = True
            _success_kwargs["warnings_out"] = list(_combined_warnings_out)
            _success_kwargs["partial_success"] = True
        impact_env = json_envelope("impact", **_success_kwargs)
        # W15.2 — auto-log into the active run (silent no-op if none).
        # W607-BB -- wrap so HMAC chain-misshape / fs failures surface as
        # ``impact_auto_log_failed:...`` markers and the envelope still
        # reaches stdout.
        _run_check_bb(
            "auto_log",
            auto_log,
            impact_env,
            action="impact",
            target=name or "",
            default=None,
        )
        # W607-BB -- if ``auto_log`` raised, rebuild the envelope so the
        # marker reaches the JSON output. Empty bucket (clean auto_log) ->
        # impact_env stays byte-identical to the version built above.
        if _w607bb_warnings_out and not any(
            m.startswith("impact_auto_log_failed:") for m in (_success_summary.get("warnings_out") or [])
        ):
            _combined_warnings_out = list(_w607t_warnings_out) + list(_w607bb_warnings_out)
            _success_summary["warnings_out"] = list(_combined_warnings_out)
            _success_summary["partial_success"] = True
            _success_kwargs["warnings_out"] = list(_combined_warnings_out)
            _success_kwargs["partial_success"] = True
            impact_env = json_envelope("impact", **_success_kwargs)

        if sarif_mode:
            # W1165: SARIF projection for CI / GitHub Code Scanning
            # integration. The auto_log call above stays identical to
            # the JSON / text paths so the audit ledger is invariant
            # across output formats. The --text / --json paths are
            # byte-identical to pre-W1165 (this branch short-circuits
            # before the legacy branches; nothing above it changed shape).
            from roam.output.sarif import impact_to_sarif, write_sarif

            # W607-BB -- wrap the SARIF projection. The helper walks the
            # envelope dict + builds the SARIF result list; a malformed
            # envelope shape (post-refactor field rename) would raise
            # KeyError here. Floor to an empty SARIF stub so CI consumers
            # still receive a valid SARIF document with the marker
            # attached.
            _sarif_floor = {"version": "2.1.0", "$schema": "https://json.schemastore.org/sarif-2.1.0.json", "runs": []}
            sarif_doc = _run_check_bb(
                "serialize_sarif",
                impact_to_sarif,
                impact_env,
                default=_sarif_floor,
            )
            click.echo(write_sarif(sarif_doc))
            return

        if json_mode:
            click.echo(to_json(impact_env))
            return

        click.echo(f"VERDICT: {verdict}\n")
        for warning in registry_warnings:
            click.echo(f"Indirect reference scan incomplete. {warning}", err=True)
        # W335/W342 Pattern-3a — report the HONEST uncapped totals (agree with
        # preflight) and disclose the display cap so the counts never silently
        # contradict the peer command. "100 of 1847 affected symbols (capped)".
        if total_scope != "exact":
            click.echo(f"Observed symbols: {displayed_symbols}  Observed files: {displayed_files}")
        elif cap_applied:
            click.echo(
                f"Affected symbols: {displayed_symbols} of {total_symbols} (capped)  "
                f"Affected files: {displayed_files} of {total_files} (capped)"
            )
        else:
            click.echo(f"Affected symbols: {total_symbols}  Affected files: {total_files}")
        if indirect_refs:
            click.echo(
                f"Indirect refs (registry / string-dispatch): {len(indirect_refs)} site(s) — "
                "agent-blast may be larger than direct call graph indicates"
            )
        click.echo()

        if by_kind:
            for edge_kind in sorted(by_kind.keys()):
                items = by_kind[edge_kind]
                click.echo(f"Direct dependents ({edge_kind}, {len(items)}):")
                click.echo(format_table(["kind", "name", "file"], items, budget=15))
                click.echo()
            if len(dependents) > len(direct_callers):
                click.echo(f"(+{len(dependents) - len(direct_callers)} transitive dependents)")

        if affected_files:
            # Reuse the same indexed importance as JSON. Break ties by
            # path so a different hash seed cannot reshuffle the top 20.
            ranked_files = sorted(affected_files, key=lambda fp: (-file_importance.get(fp, 0.0), fp))
            # W335/W342 — show displayed/total when the BFS cap dropped files.
            _files_hdr = f"{len(affected_files)} of {total_files} (capped)" if cap_applied else str(len(affected_files))
            click.echo(f"\nAffected files ({_files_hdr} — ranked by impact):")
            for fp in ranked_files[:20]:
                click.echo(f"  {fp}")
            if len(affected_files) > 20:
                click.echo(f"  (+{len(affected_files) - 20} more)")

        if sf_test_files:
            click.echo(f"\nSalesforce convention tests ({len(sf_test_files)}):")
            for tf in sorted(sf_test_files):
                click.echo(f"  {tf}")

        # — point at the natural next command.
        from roam.commands.next_steps import format_next_steps_text, suggest_next_steps

        _ns = suggest_next_steps(
            "impact",
            {
                "symbol": name or "",
                "affected_symbols": len(dependents),
            },
        )
        _ns_text = format_next_steps_text(_ns)
        if _ns_text:
            click.echo(_ns_text)
