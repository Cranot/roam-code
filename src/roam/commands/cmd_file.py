"""Show file skeleton: all definitions with signatures.

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because file-skeleton outputs are invocation-scoped definition
summaries — not per-location violations. See action.yml
_SUPPORTED_SARIF allowlist + W1175-RESEARCH Bucket B propagation plan
+ W1148 audit memo.
"""

from __future__ import annotations

from collections import Counter

import click

from roam.capability import roam_capability
from roam.commands.changed_files import get_changed_files
from roam.commands.resolve import ensure_index, file_not_found_hint
from roam.db.connection import find_project_root, open_db
from roam.db.queries import FILE_BY_PATH, SYMBOLS_IN_FILE
from roam.output.formatter import abbrev_kind, format_signature, json_envelope, to_json

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# How many imports/importers the text renderer shows before it truncates with
# a ``(+N)`` marker. ``--full`` lifts the cap entirely. JSON output is never
# truncated, so this is a text-mode display constant only.
_DEPS_PREVIEW = 8


def _resolve_file(conn, path):
    """Resolve a file path to its DB row. Returns (frow_or_None, was_fuzzy).

    W805-N Bug 2: the secondary LIKE %{path} fallback is a degraded
    resolution; callers check was_fuzzy to disclose it.
    """
    path = path.replace("\\", "/")
    frow = conn.execute(FILE_BY_PATH, (path,)).fetchone()
    if frow is None:
        frow = conn.execute(
            "SELECT * FROM files WHERE path LIKE ? LIMIT 1",
            (f"%{path}",),
        ).fetchone()
        return frow, frow is not None
    return frow, False


def _get_changed_files():
    """Get list of uncommitted changed file paths from git (staged + unstaged)."""
    root = find_project_root()
    unstaged = get_changed_files(root)
    staged = get_changed_files(root, staged=True)
    return sorted(set(unstaged) | set(staged))


def _get_deps_of_file(conn, frow):
    """Get file paths that the given file imports (outgoing file edges)."""
    rows = conn.execute(
        "SELECT f.path FROM file_edges fe "
        "JOIN files f ON fe.target_file_id = f.id "
        "WHERE fe.source_file_id = ? "
        "ORDER BY f.path",
        (frow["id"],),
    ).fetchall()
    return [r["path"] for r in rows]


def _get_importers_of_file(conn, frow):
    """Get file paths that import the given file (incoming file edges)."""
    rows = conn.execute(
        "SELECT f.path FROM file_edges fe "
        "JOIN files f ON fe.source_file_id = f.id "
        "WHERE fe.target_file_id = ? "
        "ORDER BY f.path",
        (frow["id"],),
    ).fetchall()
    return [r["path"] for r in rows]


def _build_file_skeleton(conn, frow):
    """Build the skeleton data for a single file row.

    Returns (frow, symbols, kind_counts, parent_ids).
    Enriches frow with file_stats data (cognitive_load, health_score).
    """
    symbols = conn.execute(SYMBOLS_IN_FILE, (frow["id"],)).fetchall()
    kind_counts = Counter(abbrev_kind(s["kind"]) for s in symbols)
    parent_ids = {s["id"]: s["parent_id"] for s in symbols}

    # Enrich frow with file_stats
    stats = conn.execute(
        "SELECT cognitive_load, health_score FROM file_stats WHERE file_id = ?",
        (frow["id"],),
    ).fetchone()
    # Build a mutable dict from the sqlite3.Row
    enriched = dict(frow)
    if stats:
        enriched["cognitive_load"] = stats["cognitive_load"]
        enriched["health_score"] = stats["health_score"]
    else:
        enriched["cognitive_load"] = None
        enriched["health_score"] = None

    enriched["imports"] = _get_deps_of_file(conn, frow)
    enriched["importers"] = _get_importers_of_file(conn, frow)

    return enriched, symbols, kind_counts, parent_ids


def _skeleton_to_json(frow, symbols, kind_counts, parent_ids):
    """Convert a single file skeleton to a JSON-serializable dict."""

    def _depth(s):
        level = 0
        pid = s["parent_id"]
        while pid is not None and pid in parent_ids:
            level += 1
            pid = parent_ids[pid]
        return level

    return {
        "path": frow["path"],
        "language": frow["language"],
        "line_count": frow["line_count"],
        "symbol_count": len(symbols),
        "kind_summary": dict(kind_counts.most_common()),
        "cognitive_load": frow.get("cognitive_load"),
        "health_score": frow.get("health_score"),
        "imports": frow.get("imports", []),
        "importers": frow.get("importers", []),
        "symbols": [
            {
                "name": s["name"],
                **(
                    {"qualified_name": s["qualified_name"]}
                    if frow["language"] == "python" and s["kind"] == "function" and s["parent_id"] is not None
                    else {}
                ),
                "kind": s["kind"],
                "signature": s["signature"] or "",
                "line_start": s["line_start"],
                "line_end": s["line_end"],
                "depth": _depth(s),
            }
            for s in symbols
        ],
    }


def _render_skeleton_text(frow, symbols, kind_counts, parent_ids, header=None, full=False):
    """Render a single file skeleton as text lines.

    If *header* is provided, use it instead of the default file header.

    *full* disables the dependency-list truncation. Without it the
    imports/importers lines are capped at :data:`_DEPS_PREVIEW` entries with a
    ``(+N)`` marker — which is exactly what ``--full`` exists to switch off.
    """
    lines = []

    if header:
        lines.append(header)
    else:
        meta = f"{frow['language'] or '?'}, {frow['line_count']} lines"
        cl = frow.get("cognitive_load")
        hs = frow.get("health_score")
        if cl is not None:
            meta += f", load={cl:.0f}/100"
        if hs is not None:
            meta += f", health={hs}/10"
        lines.append(f"{frow['path']}  ({meta})")
    lines.append("")

    def _dep_line(label: str, paths: list[str]) -> str:
        if full or len(paths) <= _DEPS_PREVIEW:
            return f"{label} ({len(paths)}): {', '.join(paths)}"
        shown = ", ".join(paths[:_DEPS_PREVIEW])
        return f"{label} ({len(paths)}): {shown} (+{len(paths) - _DEPS_PREVIEW})"

    def _append_deps(out):
        imports = frow.get("imports") or []
        importers = frow.get("importers") or []
        if not imports and not importers:
            return
        out.append("")
        if imports:
            out.append(_dep_line("imports", imports))
        if importers:
            out.append(_dep_line("importers", importers))

    if not symbols:
        lines.append("  (no symbols)")
        _append_deps(lines)
        return lines

    summary_parts = [f"{k}:{v}" for k, v in kind_counts.most_common()]
    lines.append("  ".join(summary_parts))
    lines.append("")

    for s in symbols:
        level = 0
        if s["parent_id"] is not None:
            level = 1
            pid = s["parent_id"]
            while pid in parent_ids and parent_ids[pid] is not None:
                level += 1
                pid = parent_ids[pid]

        prefix = "  " * level
        kind = abbrev_kind(s["kind"])
        sig = format_signature(s["signature"])
        line_info = f"L{s['line_start']}"
        if s["line_end"] and s["line_end"] != s["line_start"]:
            line_info += f"-{s['line_end']}"

        name = s["name"]
        if frow["language"] == "python" and s["kind"] == "function" and s["parent_id"] is not None:
            name = s["qualified_name"]
        parts = [kind, name]
        if sig:
            parts.append(sig)
        parts.append(line_info)
        lines.append(f"{prefix}{'  '.join(parts)}")

    _append_deps(lines)
    return lines


# ---------------------------------------------------------------------------
# CLI command
# ---------------------------------------------------------------------------


@roam_capability(
    name="file",
    category="exploration",
    summary="Show file skeleton: all definitions with signatures",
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
@click.command("file")
@click.argument("paths", nargs=-1)
@click.option(
    "--full",
    is_flag=True,
    help=f"Show the complete imports/importers lists instead of the first {_DEPS_PREVIEW} plus a (+N) marker.",
)
@click.option(
    "--changed",
    is_flag=True,
    default=False,
    help="Show skeletons of all uncommitted changed files",
)
@click.option(
    "--deps-of",
    "deps_of",
    type=str,
    default=None,
    help="Show skeleton of <PATH> plus all files it imports",
)
@click.pass_context
def file_cmd(ctx, paths, full, changed, deps_of):
    """Show file skeleton: all definitions with signatures.

    Unlike ``context`` (which provides change-oriented analysis for a symbol),
    this command shows the structural skeleton of a file: all definitions with
    signatures and line ranges.

    Accepts one or more file paths.  With --changed, shows skeletons of all
    uncommitted changed files.  With --deps-of PATH, shows the skeleton of
    PATH plus every file it imports.

    \b
    Examples:
      roam file src/auth.py
      roam file src/auth.py src/session.py --full
      roam file --changed
      roam file --deps-of src/auth.py

    See also ``context`` (files + line ranges for a symbol),
    ``deps`` (raw imports/imported-by), and ``module`` (package-level
    skeleton).
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    ensure_index()

    # Collect target paths from all sources
    target_paths = list(paths)

    if changed:
        target_paths.extend(_get_changed_files())

    if deps_of:
        # Always include the deps-of file itself, plus its imports
        target_paths.append(deps_of)

    # If nothing to do, print help.
    # Pattern-1C: in --json mode emit a structured usage-error envelope
    # instead of Click help text so JSON consumers never receive
    # unparseable USAGE/HELP output.
    if not target_paths and not deps_of:
        if json_mode:
            click.echo(
                to_json(
                    json_envelope(
                        "file",
                        summary={
                            "verdict": "Pass a file PATH (or --changed / --deps-of PATH) to show a skeleton.",
                            "state": "usage_error",
                            "partial_success": True,
                        },
                        status="usage_error",
                        isError=True,
                        error_code="USAGE_ERROR",
                        error="Pass a file PATH (or --changed / --deps-of PATH) to show a skeleton.",
                        hint="Pass one or more file PATHS, or use --changed / --deps-of PATH.",
                    )
                )
            )
            raise SystemExit(2)
        # Text mode shows the help (useful) but must NOT report success:
        # `--json` already exits 2 here, so returning 0 made the same input
        # succeed or fail depending only on the output format. No skeleton was
        # produced; the exit status has to say so.
        click.echo(ctx.get_help())
        raise SystemExit(2)

    with open_db(readonly=True) as conn:
        deps_resolution = None
        # Resolve --deps-of imports
        if deps_of:
            dep_path = deps_of.replace("\\", "/")
            dep_frow, deps_fuzzy = _resolve_file(conn, dep_path)
            if deps_fuzzy:
                deps_resolution = dep_frow["path"]
            if dep_frow is not None:
                dep_paths = _get_deps_of_file(conn, dep_frow)
                target_paths.extend(dep_paths)

        # Deduplicate while preserving order
        seen = set()
        unique_paths = []
        for p in target_paths:
            norm = p.replace("\\", "/")
            resolved, _ = _resolve_file(conn, norm)
            if resolved is not None:
                norm = resolved["path"]
            if norm not in seen:
                seen.add(norm)
                unique_paths.append(p)

        # --- Single-file mode (backward compat) ---
        if len(unique_paths) == 1:
            frow, _fuzzy = _resolve_file(conn, unique_paths[0])
            if frow is None:
                if json_mode:
                    click.echo(
                        to_json(
                            json_envelope(
                                "file",
                                summary={
                                    "verdict": f"file not found: '{unique_paths[0]}'",
                                    "error": "file_not_found",
                                    # W805-N Bug 1c: promote to canonical state field.
                                    "state": "file_not_found",
                                    "partial_success": True,
                                },
                                file=unique_paths[0],
                                hint=file_not_found_hint(unique_paths[0]),
                            )
                        )
                    )
                    # Same nonzero exit as text mode: the MCP bridge
                    # (_maybe_pass_through_structured_json) keeps the
                    # structured stdout and annotates isError.
                    raise SystemExit(1)
                # W805-N Bug 1b: emit a VERDICT: line in non-json mode for consistency.
                click.echo(f"VERDICT: file not found: '{unique_paths[0]}'")
                click.echo(file_not_found_hint(unique_paths[0]))
                raise SystemExit(1)

            frow, symbols, kind_counts, parent_ids = _build_file_skeleton(conn, frow)

            if json_mode:
                obj = _skeleton_to_json(frow, symbols, kind_counts, parent_ids)
                _fname = frow["path"].split("/")[-1] if "/" in frow["path"] else frow["path"]
                _kind_str = ", ".join(f"{c} {k}" for k, c in kind_counts.most_common(3))
                _file_verdict = f"{_fname}: {len(symbols)} symbols ({_kind_str}), {frow['line_count']} LOC"
                _summary: dict = {
                    "verdict": _file_verdict,
                    "symbols": len(symbols),
                    "line_count": frow["line_count"],
                }
                # W805-N Bug 3: 0-symbol file must disclose empty state.
                if len(symbols) == 0:
                    _summary["state"] = "no_symbols"
                    _summary["partial_success"] = True
                    _summary["verdict"] = f"file {frow['path']} empty: 0 symbols indexed"
                # W805-N Bug 2: fuzzy-suffix fallback must disclose resolution.
                if _fuzzy:
                    _summary.setdefault("partial_success", True)
                    _summary["resolution"] = "fuzzy_substring"
                if deps_resolution:
                    _summary.update(resolution="fuzzy_substring", partial_success=True)
                    _summary["verdict"] += f"; fuzzy --deps-of {deps_of} resolved to {deps_resolution}"
                click.echo(
                    to_json(
                        json_envelope(
                            "file",
                            summary=_summary,
                            path=obj["path"],
                            language=obj["language"],
                            line_count=obj["line_count"],
                            kind_summary=obj["kind_summary"],
                            cognitive_load=obj.get("cognitive_load"),
                            health_score=obj.get("health_score"),
                            imports=obj["imports"],
                            importers=obj["importers"],
                            symbols=obj["symbols"],
                        )
                    )
                )
                return

            _fname_txt = frow["path"].split("/")[-1] if "/" in frow["path"] else frow["path"]
            _kind_str_txt = ", ".join(f"{c} {k}" for k, c in kind_counts.most_common(3))
            _file_verdict_txt = f"{_fname_txt}: {len(symbols)} symbols ({_kind_str_txt}), {frow['line_count']} LOC"
            if deps_resolution:
                _file_verdict_txt += f"; fuzzy --deps-of {deps_of} resolved to {deps_resolution}"
            click.echo(f"VERDICT: {_file_verdict_txt}")
            click.echo()
            text_lines = _render_skeleton_text(frow, symbols, kind_counts, parent_ids, full=full)
            click.echo("\n".join(text_lines))
            return

        # --- Multi-file mode ---
        file_results = []
        missing = []
        for p in unique_paths:
            frow, _ = _resolve_file(conn, p)
            if frow is None:
                missing.append(p)
                continue
            frow, symbols, kind_counts, parent_ids = _build_file_skeleton(conn, frow)
            file_results.append((frow, symbols, kind_counts, parent_ids))

        if json_mode:
            files_json = []
            for frow, symbols, kind_counts, parent_ids in file_results:
                files_json.append(_skeleton_to_json(frow, symbols, kind_counts, parent_ids))
            total_symbols = sum(f["symbol_count"] for f in files_json)
            _multi_verdict = f"{len(files_json)} files, {total_symbols} total symbols" + (
                f", {len(missing)} not indexed" if missing else ""
            )
            click.echo(
                to_json(
                    json_envelope(
                        "file",
                        summary={
                            "verdict": _multi_verdict,
                            "files": len(files_json),
                            "total_symbols": total_symbols,
                            "missing": missing,
                            **(
                                {
                                    "resolution": "fuzzy_substring",
                                    "partial_success": True,
                                    "verdict": _multi_verdict
                                    + f"; fuzzy --deps-of {deps_of} resolved to {deps_resolution}",
                                }
                                if deps_resolution
                                else {}
                            ),
                        },
                        files=files_json,
                    )
                )
            )
            return

        # Text output
        _total_syms_txt = sum(len(s) for _, s, _, _ in file_results)
        _multi_verdict_txt = f"{len(file_results)} files, {_total_syms_txt} total symbols" + (
            f", {len(missing)} not indexed" if missing else ""
        )
        if deps_resolution:
            _multi_verdict_txt += f"; fuzzy --deps-of {deps_of} resolved to {deps_resolution}"
        click.echo(f"VERDICT: {_multi_verdict_txt}")
        click.echo()
        if missing:
            for m in missing:
                click.echo(f"(not indexed: {m})")
            click.echo()

        first = True
        for frow, symbols, kind_counts, parent_ids in file_results:
            if not first:
                click.echo()

            header = f"--- {frow['path']} ({len(symbols)} symbols) ---"
            text_lines = _render_skeleton_text(
                frow,
                symbols,
                kind_counts,
                parent_ids,
                header=header,
                full=full,
            )
            click.echo("\n".join(text_lines))
            first = False
