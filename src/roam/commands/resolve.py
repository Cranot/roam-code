"""Shared symbol resolution and index helpers for all roam commands."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

import click

from roam.db.connection import (
    batched_in,
    db_exists,
    find_project_root,
    get_index_lock_path,
    get_index_state_path,
)
from roam.db.queries import SEARCH_SYMBOLS_ORDER, SEARCH_SYMBOLS_WHERE, SYMBOL_BY_NAME, SYMBOL_BY_QUALIFIED

if TYPE_CHECKING:
    from roam.index.indexer import Indexer


def index_status() -> dict | None:
    """Return the legacy projection of the shared freshness observation."""
    from roam.db.freshness import project_index_freshness, query_index_freshness

    freshness = query_index_freshness() or project_index_freshness(find_project_root())
    return freshness.legacy_status() if freshness is not None else None


# Maximum suggestions returned by fts_suggestions()
_MAX_FTS_SUGGESTIONS = 5


def _existing_index_recovery_state(root: Path | None = None) -> str | None:
    """Return ``active`` or ``incomplete`` for an unsafe existing index.

    Older Roam versions did not publish ``index.state``. Preserve those
    completed indexes as valid by default, while treating a stale numeric
    ``index.lock`` as evidence that an old indexer died mid-run. New indexers
    publish a generation-bound owner before mutating SQLite and publish
    completion only after the database crosses its durability barrier.
    """
    if root is None:
        try:
            root = find_project_root()
        except Exception as exc:  # noqa: BLE001 — project discovery is best-effort
            from roam.observability import log_swallowed

            log_swallowed("resolve:index_recovery_state:find_project_root", exc)
            return None

    lock_path = get_index_lock_path(root, create=False)
    state_path = get_index_state_path(root, create=False)

    from roam.index.indexer import (
        _decode_index_lock,
        _decode_index_state,
        _IndexOwner,
        _owner_liveness,
        _pid_is_running,
        _read_control_text,
    )

    try:
        state_raw = _read_control_text(state_path)
    except (OSError, UnicodeError):
        return "incomplete"
    state_kind, state_owner = _decode_index_state(state_raw)

    # Completion is authoritative over a leftover lock record. A new writer
    # must durably replace this marker before its first database mutation, so
    # a stale PID (including a reused live PID) cannot block a completed DB.
    if state_kind == "complete":
        return None
    if state_kind == "in_progress" and isinstance(state_owner, _IndexOwner):
        liveness = _owner_liveness(state_owner)
        return "incomplete" if liveness is False else "active"
    if state_kind == "legacy_in_progress" and isinstance(state_owner, int):
        return "active" if _pid_is_running(state_owner) else "incomplete"
    if state_kind == "unknown":
        return "incomplete"

    try:
        lock_raw = _read_control_text(lock_path)
    except (OSError, UnicodeError):
        # An unreadable lock cannot prove that mutation has stopped.
        return "active"
    lock_kind, lock_owner = _decode_index_lock(lock_raw)
    if lock_kind == "owned" and isinstance(lock_owner, _IndexOwner):
        liveness = _owner_liveness(lock_owner)
        return "incomplete" if liveness is False else "active"
    if lock_kind == "legacy" and isinstance(lock_owner, int):
        return "active" if _pid_is_running(lock_owner) else "incomplete"
    if lock_kind == "unknown":
        return "incomplete"

    # Backward-compatible crash recovery for pre-marker versions: a dead
    # numeric lock alongside an existing DB is the durable evidence that the
    # writer did not reach its normal cleanup path. ``released`` is the
    # documented successful fallback when lock deletion is unavailable.
    return None


def auto_index_disabled() -> bool:
    """Honor an explicit opt-out of implicit builds; explicit init/index still work."""
    return os.environ.get("ROAM_NO_AUTO_INDEX", "").strip().lower() in {"1", "true", "yes", "on"}


def _refuse_implicit_index(recovery_state: str | None) -> None:
    from roam.exit_codes import EXIT_INDEX_MISSING, IndexMissingError
    from roam.output.formatter import json_envelope, to_json

    state = "incomplete" if recovery_state == "incomplete" else "not_initialized"
    reason = "The existing index is incomplete" if state == "incomplete" else "No index exists"
    message = (
        f"{reason}; ROAM_NO_AUTO_INDEX disables automatic indexing. Run `roam index` to build the index explicitly."
    )
    ctx = click.get_current_context(silent=True)
    if ctx is not None and ctx.obj and ctx.obj.get("json"):
        click.echo(
            to_json(
                json_envelope(
                    ctx.command.name or "index",
                    persist_response=False,
                    include_index_metadata=False,
                    summary={"verdict": message, "state": state, "partial_success": True},
                    error_code="INDEX_MISSING",
                    error=message,
                    next_command="roam index",
                )
            )
        )
        ctx.exit(EXIT_INDEX_MISSING)
    raise IndexMissingError(message)


def ensure_index(
    quiet: bool = False,
    suppress_cold_start_advisory: bool = False,
    *,
    explicit_build: bool = False,
    project_root: Path | None = None,
    refresh: bool = False,
) -> Indexer | None:
    """Build a missing or incomplete index, or request an incremental refresh; return the indexer that ran.

    Args:
        quiet: If True, suppress progress output during indexing.
        suppress_cold_start_advisory: If True, skip the "No roam index found.
            Run `roam init`..." advisory before building. Set this from
            commands whose PURPOSE is to build the index (``roam init``) — the
            user just asked to create the index, so recommending they run the
            command they're already running is confusing first-time UX (W1291).
        explicit_build: Bypass ROAM_NO_AUTO_INDEX for an intentional init build.
        project_root: Use this project in place of the current working directory.
        refresh: Run incremental indexing using the completed index's discovery options.
    """
    index_exists = db_exists() if project_root is None else db_exists(project_root)
    recovery_state = _existing_index_recovery_state(project_root) if index_exists else None
    if recovery_state == "active":
        raise click.ClickException(
            "The roam index is currently being built by another process. Retry after that index run completes."
        )
    if not index_exists or recovery_state == "incomplete" or refresh:
        if auto_index_disabled() and not explicit_build:
            _refuse_implicit_index(recovery_state)
        if not quiet and not suppress_cold_start_advisory and (not index_exists or recovery_state == "incomplete"):
            if recovery_state == "incomplete":
                click.echo(
                    "Incomplete roam index detected after an interrupted build. Rebuilding it before analysis.",
                    err=True,
                )
            else:
                click.echo(
                    "No roam index found. Run `roam init` to create one.\n"
                    "  Tip: If you already ran `roam init`, your current directory may be\n"
                    "       outside the project root. cd into the project root and retry.\n"
                    "  If this looks unexpected, run `roam doctor` to diagnose your install.",
                    err=True,
                )
        from roam.index.indexer import Indexer

        indexer = Indexer() if project_root is None else Indexer(project_root)
        if recovery_state == "incomplete":
            completed = indexer.run(force=True, quiet=quiet)
        elif index_exists and refresh:
            from roam.db.connection import open_db
            from roam.index.manifest import latest_manifest_includes_excluded

            with open_db(readonly=True, project_root=project_root, disclose_freshness=False) as conn:
                include_excluded = latest_manifest_includes_excluded(conn)
            completed = indexer.run(quiet=quiet, include_excluded=include_excluded)
        else:
            completed = indexer.run(quiet=quiet)
        if completed is False:
            raise click.ClickException(
                "The roam index could not be claimed for a complete build. Retry after the active indexer exits."
            )
        return indexer
    return None


def require_index() -> None:
    """Raise IndexMissingError if the index does not exist.

    Use this instead of ``ensure_index()`` in CI / gate commands where
    auto-building is not appropriate and the caller needs a clear exit code.
    """
    if not db_exists():
        from roam.exit_codes import IndexMissingError

        raise IndexMissingError()


def empty_corpus_state(conn: sqlite3.Connection) -> dict | None:
    """Return the canonical Pattern-2 empty-corpus disclosure when the index
    holds zero symbols, else ``None``.

    Analysis commands (``cycles`` / ``dashboard`` / ``verify`` / ``debt`` / …)
    run their graph/metric logic over the symbol table; on a 0-symbol corpus
    that logic produces a vacuously "clean" / "PASS" / "HEALTHY" verdict —
    a Pattern-2 silent SAFE (absent state read as a clean result). Calling this
    early in the JSON branch lets a command emit an explicit
    ``state: "empty_corpus"`` + ``partial_success: True`` instead. Mirrors the
    guard already shipped in ``cmd_health`` so the state vocabulary is identical
    across commands (Pattern-3 cross-command consistency).

    Returns a dict to spread into ``summary`` (``state`` + ``partial_success``);
    the caller supplies its own ``verdict`` so the LAW-4 fact terminal stays
    command-appropriate.

    Canonical signal: ``state == "empty_corpus"`` is consistent across EVERY
    adopter — agents should branch on it. ``partial_success`` is intentionally
    NOT uniform: most commands treat an empty corpus as a degraded input
    (``True``), but a few (e.g. ``dead``) treat "scanned everything, found
    nothing to flag" as a fully-resolved result and override it to ``False``
    (see ``test_w802_dead_empty_corpus`` for that command's reasoning). Callers
    may therefore overwrite ``partial_success`` after spreading this dict; the
    ``state`` field is the cross-command-stable disclosure.
    """
    try:
        row = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()
    except sqlite3.OperationalError:
        # symbols table absent (index never built / partial) — let the caller's
        # normal not_initialized handling speak; do not assert empty_corpus.
        return None
    if row is not None and row[0] == 0:
        return {"state": "empty_corpus", "partial_success": True}
    return None


# ---------------------------------------------------------------------------
# Remediation hint helpers — produce actionable error messages for agents
# ---------------------------------------------------------------------------


def symbol_not_found_hint(name: str) -> str:
    """Return a user-facing error message with remediation steps for a missing symbol.

    Produces a multi-line message pointing agents toward ``roam search`` and
    ``roam index`` so they can self-recover without human intervention.

    Example output::

        Symbol not found: "foo"
          Tip: Run `roam search foo` to find similar symbols.
               If the symbol was recently added, run `roam index` to refresh the index.
    """
    # Strip file hint prefix for the search suggestion (e.g. "src/foo.py:bar" -> "bar")
    search_term = name.split(":", 1)[-1] if (":" in name and "::" not in name) else name
    return (
        f'Symbol not found: "{name}"\n'
        f"  Tip: Run `roam search {search_term}` to find similar symbols.\n"
        f"       If the symbol was recently added, run `roam index` to refresh the index."
    )


def file_not_found_hint(path: str) -> str:
    """Return a user-facing error message with remediation steps for a missing file.

    Example output::

        File not found in index: "src/foo.py"
          Tip: Run `roam index` if the file was recently added.
               Use a partial path or check spelling with `roam file <path>`.
    """
    return (
        f'File not found in index: "{path}"\n'
        f"  Tip: Run `roam index` if the file was recently added.\n"
        f"       Use a partial path or check spelling -- e.g. `roam file {path}`."
    )


# Path-priority bias when multiple symbols share a name. A bench script
# in dev/ that defines its own ``open_db`` shouldn't shadow the canonical
# library's ``open_db`` — the canonical one lives under src/ or lib/.
# Higher rank wins. Negative ranks are penalised paths (test/dev/example).
_PATH_PRIORITY = (
    ("/src/", 3),
    ("/lib/", 3),
    ("src/roam/", 3),  # roam-internal canonical path
    ("/dev/", -2),
    ("/scripts/", -2),
    ("/examples/", -2),
    ("/tests/", -1),
    ("/test/", -1),
)


def _path_rank(path: str | None) -> int:
    if not path:
        return 0
    p = path.replace("\\", "/")
    for needle, rank in _PATH_PRIORITY:
        if needle in p:
            return rank
    return 0


def _parse_file_hint(name):
    """Parse 'file:symbol' syntax into (file_hint, symbol_name).

    If no colon is present, returns (None, name).
    """
    if ":" not in name or "::" in name:
        return None, name
    # Skip a Windows drive separator. A bare drive path has no symbol hint.
    start = 2 if len(name) > 2 and name[1] == ":" and name[2] in "/\\" else 0
    sep = name.find(":", start)
    if sep <= 0 or sep == len(name) - 1:
        return None, name
    hint, symbol = name[:sep], name[sep + 1 :]
    path = Path(hint)
    if path.is_absolute():
        root = find_project_root()
        # Leave outside paths absolute so a matching basename cannot win.
        if path.is_relative_to(root):
            hint = path.relative_to(root).as_posix()
            if "/" not in hint:
                hint = "./" + hint  # Preserve root-only scope even when the file is absent.
    return hint, symbol


def _file_constraint(conn: sqlite3.Connection, file_hint: str | None) -> tuple[str, tuple]:
    """Apply the same file scope before ranking or limiting any lookup tier."""
    if not file_hint:
        return "", ()
    hint = file_hint.replace("\\", "/")
    path = hint.removeprefix("./")
    # Keep explicit repo paths exact, including ./name for a root-only lookup.
    if "/" in hint or conn.execute("SELECT 1 FROM files WHERE path = ?", (path,)).fetchone():
        return " AND f.path = ?", (path,)
    if "." in hint:
        # A basename matches a whole path component, never other_handlers.py for handlers.py.
        suffix = "/" + path
        return " AND substr('/' || f.path, -length(?)) = ? COLLATE NOCASE", (suffix, suffix)
    # Preserve extensionless shorthand such as file_b:deleteRow.
    return " AND instr(lower(f.path), lower(?)) > 0", (path,)


def _ambiguity_ranker(conn: sqlite3.Connection, rows: list):
    """Fetch scoring inputs in bounded batches, shared by both resolver projections."""
    signals = {
        row["id"]: (row["refs"], row["pr"] or 0, row["cc"] or 0, row["churn"] or 0)
        for row in batched_in(
            conn,
            """SELECT s.id, (SELECT count(*) FROM edges WHERE target_id = s.id) AS refs,
                      gm.pagerank AS pr, sm.cognitive_complexity AS cc, fs.total_churn AS churn
               FROM symbols s
               LEFT JOIN graph_metrics gm ON gm.symbol_id = s.id
               LEFT JOIN symbol_metrics sm ON sm.symbol_id = s.id
               LEFT JOIN file_stats fs ON fs.file_id = s.file_id
               WHERE s.id IN ({ph})""",
            [row["id"] for row in rows],
        )
    }

    def rank(row):
        return (*signals.get(row["id"], (0, 0, 0, 0)), _path_rank(row["file_path"]), -row["id"])

    return rank


def _stamp_tier(row, tier: str) -> dict:
    """W1249: convert a sqlite3.Row to a dict and stamp ``_resolution_tier``.

    ``find_symbol`` / ``find_symbol_with_alternatives`` walk a 3-tier chain
    (qualified-name exact -> simple-name exact -> fuzzy LIKE). The returned
    row carries no tier metadata, so prior callers re-derived it by comparing
    ``row["name"]`` / ``row["qualified_name"]`` against the input (W1242 /
    W1244) or by re-querying (W1248). W1249 hoists that boilerplate into the
    resolver itself: the boundary stamps the tier on every returned row, and
    callers read ``row.get("_resolution_tier", "symbol")``.

    sqlite3.Row is immutable so we widen to ``dict`` at the boundary; all
    existing key-access patterns (``row["id"]``, ``row.keys()``,
    ``dict(row)``) keep working on the wider type.

    Tier vocabulary aligns with W1241's ``_RESOLUTION_KINDS`` closed enum
    (``symbol`` / ``fuzzy`` / ``unresolved``; the ``file`` kind is owned by
    caller-side file-path resolution and is not stamped here).
    """
    out = dict(row)
    out["_resolution_tier"] = tier
    return out


def resolve_file_symbols(
    conn: sqlite3.Connection, raw_input: str
) -> tuple[int | None, set[int], str | None, str | None]:
    """Resolve a file-path-like target to its file row + owned symbols + tier.

    Pattern-1 Variant D substrate (Wave A of the
    ``(internal memo)`` remediation): replaces
    three drifted lookalike helpers that lived inline in
    ``cmd_safe_zones`` (returned ``(file_id, sym_ids)``),
    ``cmd_affected_tests`` (returned ``(sym_ids, file_paths)``), and
    ``cmd_metrics`` (returned ``(kind, id, row)`` with the file-substring
    path silently undisclosed). Each helper silently fell back to a
    ``LIKE %name`` substring match without surfacing the degradation, and
    callers then emitted a fully-resolved success verdict — the canonical
    Variant D failure shape.

    The canonical contract:

    1. Try an exact-path match (``files.path = ?``). Returns ``tier="file"``.
    2. On miss, try a ``LIKE %name`` substring match (``files.path LIKE ?``).
       Returns ``tier="file_substring"`` so callers can disclose the
       degradation via :func:`roam.output.formatter.resolution_disclosure`
       (the W1309 ``file_substring`` enum member already lives in
       ``_RESOLUTION_KINDS``).
    3. On miss, return ``(None, set(), None, None)`` so callers can route
       to ``unresolved`` disclosure / "target not found" envelopes.

    The path-separator normalisation (Windows ``\\`` -> POSIX ``/``) is
    applied once at the boundary so consumer call sites stay agnostic.

    Args:
        conn: A live ``sqlite3.Connection`` from ``open_db``.
        raw_input: The user-supplied target string. May contain either
            POSIX or Windows path separators; both are normalised.

    Returns:
        A 4-tuple ``(file_id, sym_ids, file_path, tier)``:

        - ``file_id``: The resolved ``files.id`` value, or ``None`` on miss.
        - ``sym_ids``: ``set[int]`` of symbol ids owned by ``file_id``.
          Empty set on miss OR on a file with zero indexed symbols (both
          tier-disclosable; the empty-set + ``tier="file"`` shape is a
          valid resolution).
        - ``file_path``: The canonical ``files.path`` value as stored in
          the index (may differ from ``raw_input`` after substring match),
          or ``None`` on miss.
        - ``tier``: One of ``"file"`` (exact match), ``"file_substring"``
          (LIKE %name fallback), or ``None`` (no match). The tier is a
          member of ``_RESOLUTION_KINDS`` so callers can pass it directly
          to ``resolution_disclosure(tier, target=raw_input)``.

    Caller pattern (post-Wave B adoption template)::

        file_id, sym_ids, fpath, tier = resolve_file_symbols(conn, target)
        if file_id is None:
            # ... unresolved disclosure ...
            return
        disclosure = resolution_disclosure(tier, target=target)
        # disclosure["partial_success"] is True when tier == "file_substring"
    """
    normalized = raw_input.replace("\\", "/")

    # Tier 1: exact-path match.
    row = conn.execute(
        "SELECT id, path FROM files WHERE path = ?",
        (normalized,),
    ).fetchone()
    tier: str | None
    if row is not None:
        tier = "file"
    else:
        # Tier 2: LIKE %name substring fallback. ORDER BY path keeps the
        # result deterministic when multiple files share a basename suffix
        # (e.g. ``service.py`` matches both ``src/service.py`` and
        # ``tests/service.py``); LIMIT 1 mirrors the legacy single-row
        # behaviour all three helpers shared.
        row = conn.execute(
            "SELECT id, path FROM files WHERE path LIKE ? ORDER BY path LIMIT 1",
            (f"%{normalized}",),
        ).fetchone()
        if row is None:
            return None, set(), None, None
        tier = "file_substring"

    file_id = row["id"]
    file_path = row["path"]
    syms = conn.execute(
        "SELECT id FROM symbols WHERE file_id = ?",
        (file_id,),
    ).fetchall()
    return file_id, {s["id"] for s in syms}, file_path, tier


def _matching_symbol_rows(conn: sqlite3.Connection, name: str):
    """Return all raw rows at the first successful tier, before ranking or copying."""
    file_hint, symbol_name = _parse_file_hint(name)
    scope, values = _file_constraint(conn, file_hint)

    # Tier per query position; ``SYMBOL_BY_QUALIFIED`` and ``SYMBOL_BY_NAME``
    # are both exact-match rungs (the W1242/W1244/W1248 detection helpers all
    # collapsed them to ``symbol``); ``SEARCH_SYMBOLS`` is the LIKE fallback.
    for query, params, tier in (
        (SYMBOL_BY_QUALIFIED + scope, (symbol_name, *values), "symbol"),
        (SYMBOL_BY_NAME + scope, (symbol_name, *values), "symbol"),
        (SEARCH_SYMBOLS_WHERE + scope + SEARCH_SYMBOLS_ORDER, (f"%{symbol_name}%", *values, 10), "fuzzy"),
    ):
        rows = conn.execute(query, params).fetchall()
        if rows:
            return rows, tier, file_hint
    return [], None, file_hint


def find_symbol_with_alternatives(conn: sqlite3.Connection, name: str) -> tuple[dict | None, list[dict]]:
    """Find a symbol with disambiguation, returning the best plus alternatives.

    Same lookup chain as :func:`find_symbol`, but also returns the other
    matches at the same lookup tier so callers can surface
    ``did_you_mean`` hints. Alternatives are sorted by the same importance
    score used to choose the winner.

    W1249: every returned row (best + alternatives) carries the
    ``_resolution_tier`` key per the closed enum
    (``symbol`` for the two exact-name rungs, ``fuzzy`` for the LIKE
    fallback). Callers read ``row.get("_resolution_tier", "symbol")``;
    the default keeps backwards compatibility for any code path that
    constructs row-like dicts independently.
    """
    rows, tier, _ = _matching_symbol_rows(conn, name)
    if not rows:
        return None, []
    if len(rows) > 1:
        rows.sort(key=_ambiguity_ranker(conn, rows), reverse=True)
    return _stamp_tier(rows[0], tier), [_stamp_tier(row, tier) for row in rows[1:]]


def symbol_candidates(rows) -> list[dict]:
    """Format a bounded set of definitions for an exact, ambiguous target."""
    return [
        {"symbol": f"{row['file_path']}:{row['qualified_name'] or row['name']}", "line": row["line_start"]}
        for row in rows
    ]


def symbol_ambiguity(command: str, name: str, sym: dict, *, json_mode: bool) -> str:
    """Explain why a file-qualified target still needs a declaration choice."""
    from roam.output.formatter import json_envelope, resolution_disclosure, to_json

    count = 1 + sym["_alternatives_count"]
    candidates = sym["_scoped_candidates"]
    verdict = f"Ambiguous symbol '{name}' matches {count} definitions. Analysis skipped."
    hint = "Use the exact file path and qualified name. If these repeat, check the listed lines."
    if json_mode:
        disclosure = resolution_disclosure("unresolved", target=name)
        return to_json(
            json_envelope(
                command,
                summary={
                    "verdict": verdict,
                    "state": "ambiguous",
                    "candidate_count": count,
                    "candidates_truncated": len(candidates) < count,
                    **disclosure,
                },
                symbol=name,
                candidates=candidates,
                hint=hint,
                **disclosure,
            )
        )
    lines = [f"VERDICT: {verdict} {hint}"]
    lines.extend(f"  {item['symbol']} (line {item['line']})" for item in candidates)
    return "\n".join(lines)


def find_symbol(conn: sqlite3.Connection, name: str, *, scoped_candidates: bool = False) -> dict | None:
    """Find a symbol by name with disambiguation.

    Lookup chain:
    1. Restrict every tier to the specified file if a file:symbol hint is present
    2. Try qualified_name match (fetchall)
    3. Try simple name match (fetchall)
    4. Try fuzzy LIKE match (limit 10)
    5. At each step: if multiple matches -> rank by importance signals

    Always returns a single row or None. With scoped_candidates enabled,
    ambiguous exact file:symbol lookups carry a bounded candidate list.
    Callers must check it before analyzing the ranked row.

    W1249: the returned row carries ``_resolution_tier`` (``"symbol"`` for
    exact-name matches, ``"fuzzy"`` for LIKE-fallback matches). Callers read
    ``row.get("_resolution_tier", "symbol")``; the default keeps backwards
    compatibility for callers that build row-like dicts independently.
    """
    rows, tier, hint = _matching_symbol_rows(conn, name)
    if not rows:
        return None
    if len(rows) == 1:
        return _stamp_tier(rows[0], tier)

    # Single-result consumers need the full denominator, but only one
    # materialized row. Only the explicit alternatives API ranks the full list.
    best = _stamp_tier(max(rows, key=_ambiguity_ranker(conn, rows)), tier)
    best["_ambiguous"] = True
    best["_alternatives_count"] = len(rows) - 1
    if scoped_candidates and tier == "symbol" and hint:
        from heapq import nsmallest

        preview = nsmallest(20, rows, key=lambda row: (row["file_path"], row["line_start"] or 0, row["id"]))
        best["_scoped_candidates"] = symbol_candidates(preview)
    return best


def fts_suggestions(conn, name: str, limit: int = _MAX_FTS_SUGGESTIONS) -> list:
    """Return FTS5-ranked suggestions for a symbol name that was not found.

    Queries the ``symbol_fts`` virtual table (FTS5/BM25) with a prefix match
    on each token derived from *name*, falling back to a LIKE match when FTS5
    is not available or the term syntax produces an error.

    Returns a list of dicts with keys: name, qualified_name, kind, file_path,
    line_start.  At most *limit* entries are returned.
    """
    _, symbol_name = _parse_file_hint(name)
    if not symbol_name:
        return []

    rows: list = []

    # --- FTS5 path: BM25-ranked full-text search ---
    try:
        # Tokenise the query: split on underscores and dots so that e.g.
        # "FlaskAp" matches "Flask_App" via porter stemming, and "flask_app"
        # matches "FlaskApp" via the unicode61 tokenizer's camelCase handling.
        tokens = symbol_name.replace("_", " ").replace(".", " ").split()
        if tokens:
            fts_query = " OR ".join(f'"{t}"*' for t in tokens)
        else:
            fts_query = f'"{symbol_name}"*'
        rows = conn.execute(
            "SELECT s.name, s.qualified_name, s.kind, f.path as file_path, s.line_start "
            "FROM symbol_fts sf "
            "JOIN symbols s ON sf.rowid = s.id "
            "JOIN files f ON s.file_id = f.id "
            "WHERE symbol_fts MATCH ? "
            "ORDER BY rank "
            "LIMIT ?",
            (fts_query, limit),
        ).fetchall()
    except Exception as _exc:  # noqa: BLE001 — defensive
        # FTS5 unavailable / MATCH-syntax error is the documented trigger
        # for the LIKE fallback below — make the degradation loud.
        from roam.observability import log_swallowed

        log_swallowed("resolve:fts_suggestions:fts5_query", _exc)
        rows = []

    # --- Fallback: LIKE match when FTS5 is unavailable or returned nothing ---
    if not rows:
        try:
            rows = conn.execute(
                "SELECT s.name, s.qualified_name, s.kind, f.path as file_path, s.line_start "
                "FROM symbols s JOIN files f ON s.file_id = f.id "
                "WHERE s.name LIKE ? COLLATE NOCASE "
                "ORDER BY s.name "
                "LIMIT ?",
                (f"%{symbol_name}%", limit),
            ).fetchall()
        except Exception as _exc:  # noqa: BLE001 — defensive
            # Both lookup paths failed -> zero suggestions returned;
            # surface the cause so it isn't mistaken for "no matches".
            from roam.observability import log_swallowed

            log_swallowed("resolve:fts_suggestions:like_fallback", _exc)
            rows = []

    return [
        {
            "name": r["name"],
            "qualified_name": r["qualified_name"],
            "kind": r["kind"],
            "file_path": r["file_path"],
            "line_start": r["line_start"],
        }
        for r in rows
    ]


def _batch_barrel_counts_to_avoid_n1(conn: sqlite3.Connection, file_ids: list[int]) -> dict[int, int]:
    """Batch definition counts so index.* barrel filtering avoids N+1 I/O."""
    counts = {file_id: 0 for file_id in file_ids}
    rows = batched_in(
        conn,
        """
        SELECT file_id, COUNT(*) AS own_defs
        FROM symbols
        WHERE file_id IN ({ph})
          AND kind IN ('function', 'class', 'method')
        GROUP BY file_id
        """,
        file_ids,
    )
    counts.update({r["file_id"]: r["own_defs"] for r in rows})
    return counts


def detect_entry_points(conn: sqlite3.Connection) -> list:
    """Detect project entry points from conventional filenames, main() functions, and route decorators.

    Returns a list of dicts: [{"path": str, "reason": str}]

    Detection strategy (applied in order, duplicates suppressed):
    1. Conventional filenames — well-known project entry file names.
    2. Barrel-file filtering — index.* files with <=2 own definitions are
       skipped (they are re-export barrels, not real entry points).
    3. main() functions — files that define a top-level ``main`` function.
    4. Route/command decorators — files that contain ``@route`` or ``@command``
       style decorators, indicating a web or CLI entry point.
    """
    import os

    _ENTRY_NAMES = {
        "main.py",
        "__main__.py",
        "__init__.py",
        "index.js",
        "index.ts",
        "main.go",
        "main.rs",
        "app.py",
        "app.js",
        "app.ts",
        "mod.rs",
        "lib.rs",
        "setup.py",
        "manage.py",
        "server.py",
        "handler.go",
    }

    results: list = []
    seen_paths: set = set()

    # Fetch all files with id so we can do the barrel check
    files = conn.execute("SELECT id, path FROM files").fetchall()

    # Build a path -> id map for barrel checking
    path_to_id: dict = {f["path"]: f["id"] for f in files}

    # 1. Conventional filenames
    conventional_paths = [f["path"] for f in files if os.path.basename(f["path"]) in _ENTRY_NAMES]
    barrel_counts = _batch_barrel_counts_to_avoid_n1(
        conn,
        [path_to_id[path] for path in conventional_paths if os.path.basename(path).startswith("index.")],
    )

    # 2. Barrel-file filtering: skip index.* files with <=2 own definitions
    for path in conventional_paths:
        bn = os.path.basename(path)
        if bn.startswith("index."):
            file_id = path_to_id[path]
            own_defs = barrel_counts[file_id]
            if own_defs <= 2:
                continue  # barrel file — skip
        if path not in seen_paths:
            seen_paths.add(path)
            results.append({"path": path, "reason": "conventional filename"})

    # 3. main() function lookup
    main_files = conn.execute(
        "SELECT DISTINCT f.path FROM symbols s JOIN files f ON s.file_id = f.id "
        "WHERE s.name = 'main' AND s.kind = 'function'",
    ).fetchall()
    for r in main_files:
        if r["path"] not in seen_paths:
            seen_paths.add(r["path"])
            results.append({"path": r["path"], "reason": "main() function"})

    # 4. Route/command decorator detection
    decorated_files = conn.execute(
        "SELECT DISTINCT f.path FROM symbols s JOIN files f ON s.file_id = f.id "
        "WHERE s.kind = 'decorator' AND (s.name LIKE '%route%' OR s.name LIKE '%command%')",
    ).fetchall()
    for r in decorated_files:
        if r["path"] not in seen_paths:
            seen_paths.add(r["path"])
            results.append({"path": r["path"], "reason": "route/command decorator"})

    return results


def symbol_not_found(conn: sqlite3.Connection, name: str, *, json_mode: bool = False) -> str:
    """Build a 'symbol not found' error message with FTS5-powered suggestions.

    In text mode returns a multi-line string like::

        Symbol 'FlaskAp' not found. Did you mean:
          cls    Flask_App  (src/app.py:12)
          fn     flask_app  (src/factory.py:5)

    In JSON mode returns a JSON string (roam envelope) with fields:
    ``error``, ``query``, and ``suggestions`` (list of name/kind/location dicts).

    Callers should ``click.echo`` the result and then ``raise SystemExit(1)``.
    """
    from roam.output.formatter import abbrev_kind, json_envelope, loc, to_json

    suggestions = fts_suggestions(conn, name)

    if json_mode:
        suggestion_dicts = [
            {
                "name": s["name"],
                "qualified_name": s["qualified_name"],
                "kind": s["kind"],
                "location": loc(s["file_path"], s["line_start"]),
            }
            for s in suggestions
        ]
        return to_json(
            json_envelope(
                "error",
                summary={
                    "error": f"Symbol not found: {name}",
                    "suggestions_count": len(suggestion_dicts),
                },
                error=f"Symbol not found: {name}",
                query=name,
                suggestions=suggestion_dicts,
            )
        )

    # Text mode
    lines = [f"Symbol '{name}' not found."]
    if suggestions:
        lines.append("Did you mean:")
        for s in suggestions:
            kind_str = abbrev_kind(s["kind"])
            location = loc(s["file_path"], s["line_start"])
            label = s["qualified_name"] or s["name"]
            lines.append(f"  {kind_str:<6s} {label}  ({location})")
    return "\n".join(lines)
