"""Python-specific anti-pattern detectors.

The
existing ``src/roam/catalog/detectors.py`` covers language-agnostic algorithm
patterns (O(n²) string concat, sort-to-take, IO-in-loop). This module
adds Python-canonical anti-patterns that don't generalise to other
languages and would muddy the detector registry there.

Each detector returns a list of ``(symbol_id, pattern_id, severity,
description, fix_hint)`` tuples — same shape as the algorithm
detectors so they plug into the same ``roam math`` / ``roam smells``
plumbing.

Initial detectors (most-cited Python footguns):

1. **Mutable default argument** — ``def foo(x=[])`` / ``def bar(d={})``.
   The list/dict is created *once* at definition time and shared
   across calls. Classic source of "why does my list keep growing?".
2. **Bare except** — ``except:`` with no exception type. Catches
   ``SystemExit`` and ``KeyboardInterrupt``, masking critical
   shutdown signals. PEP 8 explicitly discourages this.
3. **Comparison to None with ``==``** — should use ``is None``.
   Not just style: ``__eq__`` overrides can do anything.
4. **f-string in logger calls** — ``logger.info(f"x={x}")`` evaluates
   the format string even if the log level is below INFO. Use
   ``logger.info("x=%s", x)`` for lazy evaluation.

Many checks use line-anchored regexes. Checks that need the enclosing
loop, receiver or match binding also parse Python source with ast.
"""

from __future__ import annotations

import ast
import hashlib
import os.path
import re
import sqlite3
from bisect import bisect_left
from collections import Counter, defaultdict
from collections import OrderedDict as _OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property
from pathlib import PurePosixPath

from roam.catalog._shared import is_test_path
from roam.db.edge_kinds import CALL_EDGE_KINDS

__all__ = [
    # Detector registry (consumed by detectors._iter_registered_detectors).
    "DEFAULT_PYTHON_IDIOM_DETECTORS",
    "EXPERIMENTAL_PYTHON_IDIOM_DETECTOR_NAMES",
    "PYTHON_IDIOM_DETECTORS",
    # Helpers used by external command modules (e.g. cmd_context).
    "first_match_lookups",
    "has_decorator",
    "fixture_kind",
    "is_model_class",
    # Detector functions (alphabetical).
    "detect_async_not_awaited",
    "detect_async_with_missing",
    "detect_bare_except",
    "detect_dict_keys_iter",
    "detect_django_n1",
    "detect_fastapi_depends",
    "detect_first_result",
    "detect_flask_debug_true",
    "detect_flask_secret_key_literal",
    "detect_lambda_in_loop",
    "detect_lock_without_with",
    "detect_logger_fstring",
    "detect_mutable_default_arg",
    "detect_none_eq",
    "detect_open_without_with",
    "detect_pandas_iterrows",
    "detect_prefix_recount",
    "detect_window_count",
    "detect_sqlalchemy_lazy",
    "detect_star_import",
    "detect_sync_calls_async_via_graph",
    "detect_sync_in_async",
    "detect_type_eq",
]

# ---------------------------------------------------------------------------
# Pattern regexes (compiled once)
# ---------------------------------------------------------------------------

# def foo(x=[]) — also matches dict, set literal, function calls like list()
# Skips ``=None`` and immutable literals (``=0``, ``=""``, ``=()``).
_MUTABLE_DEFAULT_RE = re.compile(
    r"def\s+\w+\s*\([^)]*?(\w+)\s*=\s*"
    r"(\[\s*\]|\{\s*\}|\{\s*[^}:]+\s*\}|list\(\s*\)|dict\(\s*\)|set\(\s*\))",
)

# bare except — matches ``except:`` with optional whitespace,
# but NOT ``except SomeError:`` or ``except (A, B):``.
_BARE_EXCEPT_RE = re.compile(r"^\s*except\s*:", re.MULTILINE)

# == None or != None at end-of-expression positions. The leading
# ``\b`` doesn't apply (operators aren't word chars); we anchor on
# the comparison operator and require ``None`` followed by a non-word
# character to avoid matching ``Nonetype`` etc.
_NONE_EQ_RE = re.compile(r"(==|!=)\s*None\b")

# logger.<level>(f"..."): logger / log / logging variants
_LOGGER_FSTRING_RE = re.compile(
    r"\b(?:logger|log|logging|self\.logger|self\.log)\.(?:debug|info|warning|warn|error|critical|exception)\s*\(\s*f[\"']",
)

# Sync-IO-in-async: blocking calls inside ``async def`` bodies that
# starve the event loop. Each entry is (regex, suggested replacement).
# Detector iterates over async functions only (via is_async column).
_SYNC_IN_ASYNC_PATTERNS: list[tuple[re.Pattern, str]] = [
    (
        re.compile(r"\brequests\.(?:get|post|put|delete|patch|head|options|request)\("),
        "Use httpx.AsyncClient or aiohttp. HTTPX does not follow redirects by default and raise_for_status() rejects 3xx.",
    ),
    (re.compile(r"\btime\.sleep\("), "use ``await asyncio.sleep(...)``"),
    (re.compile(r"\burllib\.request\.urlopen\("), "use httpx.AsyncClient or aiohttp"),
    (
        re.compile(r"\bsubprocess\.(?:run|call|check_call|check_output|Popen)\("),
        "use ``await asyncio.create_subprocess_exec/_shell``",
    ),
    (re.compile(r"\bsocket\.(?:recv|send|sendall|recvfrom|sendto)\("), "use asyncio streams (open_connection, etc.)"),
    (re.compile(r"\bpsycopg2\.connect\("), "use asyncpg.connect"),
    # ``open(...)`` in async without ``async with`` — pattern-only match
    # below (open without enclosing ``async with``) requires AST. Skip
    # at the regex stage.
]

# ``open(...)`` without ``with`` enclosing — file resource leak.
# Match any ``open(`` call; the caller already strips lines containing
# ``with `` / ``async with`` so we only see uses outside those. Skip
# ``os.open`` (low-level descriptor) and ``codecs.open`` (legitimately
# different lifecycle in some legacy code).
_OPEN_WITHOUT_WITH_RE = re.compile(
    r"(?<!\.)\bopen\s*\(",
)

# ``from X import *`` — pollutes the namespace, masks shadowing,
# breaks ``mypy --strict``.
_STAR_IMPORT_RE = re.compile(r"^\s*from\s+[\w.]+\s+import\s+\*", re.MULTILINE)

# ``for k in d.keys():`` — redundant, slower than ``for k in d``
_DICT_KEYS_ITER_RE = re.compile(r"\bfor\s+\w+\s+in\s+\w+\.keys\(\s*\)\s*:")

# ``"x = {}".format(x)`` / ``"x = %s" % x`` when an f-string is
# preferred (PEP 498 / Python 3.6+).
_OLD_FORMAT_RE = re.compile(r"[\"']\s*\.format\s*\(")

# ``async with`` missing on aiofiles / httpx.AsyncClient — async
# resource leak. ``aiofiles.open(...)`` and ``httpx.AsyncClient()``
# return async context managers and must be entered with
# ``async with``. A bare assignment ``f = aiofiles.open(...)`` leaks.
_ASYNC_OPEN_RE = re.compile(r"\baiofiles\.open\s*\(")
_HTTPX_CLIENT_RE = re.compile(r"\bhttpx\.AsyncClient\s*\(")

# Comparing types with ``type(x) == X`` instead of ``isinstance``.
# Misses subclasses + obscures the intent.
_TYPE_EQ_RE = re.compile(r"\btype\(\w+\)\s*==\s*\w+")

# ``DataFrame.iterrows()`` yields Series rows, erases dtype consistency, and
# is slower than ``itertuples()`` for row-wise iteration. Prefer vectorized
# pandas operations when possible; ``itertuples()`` is the conservative local
# rewrite when a row loop is truly needed.
_PANDAS_ITERROWS_RE = re.compile(r"\.iterrows\s*\(")

# ``isinstance(x, int)`` matches True/False (bool is a subclass of int).
# Pattern: ``isinstance(VAR, int)`` without prior ``not isinstance(VAR, bool)``.
# Detector below uses regex + per-line context check (caller pre-strips
# strings).
_ISINSTANCE_INT_RE = re.compile(r"\bisinstance\s*\(\s*(\w+)\s*,\s*int\s*\)")

# ``__all__ = [...]`` — module-level export list.
_ALL_DECLARATION_RE = re.compile(r"^__all__\s*=\s*[\[(]([^\])]*)[\])]", re.MULTILINE)

# Threading.Lock without ``with`` — risk of unreleased lock on exception.
_LOCK_ACQUIRE_RE = re.compile(r"\b(\w+)\.acquire\s*\(\s*\)")

# Magic numbers — literal numeric constants in code (excluding 0, 1, -1,
# typical loop bounds). Conservative: only flag floats > 1.0 and ints
# > 100 since most common magic-number false positives are loop indexes.
# Caller skips lines containing ``=`` at start (constant declaration is
# legitimate).
_MAGIC_NUMBER_RE = re.compile(
    r"(?<![\w.])(?:[2-9][0-9]{2,}|\d+\.\d+)\b",
)

# Recursion: ``def fn(...): ... fn(...)`` — detected by checking if the
# function name appears in its own body. Done in detector loop, not
# regex.

# Django ORM N+1: ``.filter(...)`` then ``for x in qs:`` then access
# of related field (e.g. ``x.author.name``). The simplified detector
# below catches the canonical pattern: ``.all()`` immediately
# followed by ``for x in qs`` in the same function body.
_DJANGO_ALL_THEN_FOR = re.compile(
    r"\.\s*all\s*\(\s*\)[^\n]*\n[^\n]*for\s+\w+\s+in\s+\w+\s*:",
)
# Calling ``.objects.filter(...)`` inside a loop — N+1.
_DJANGO_FILTER_IN_LOOP = re.compile(
    r"^\s+.*\.objects\.\s*(?:filter|get)\s*\(",
    re.MULTILINE,
)

# SQLAlchemy: ``.all()`` then iterate accessing a relationship attribute.
# Simplified pattern: ``.all()`` in any function with ``relationship``
# imported. Caller needs to verify it's worth flagging.
_SQLALCHEMY_RELATIONSHIP = re.compile(r"=\s*relationship\s*\(")
_SQLALCHEMY_ALL_THEN_DOT = re.compile(
    r"\.\s*all\s*\(\s*\)[^\n]*\n[^\n]*\bfor\b[^\n]*\n[^\n]*\.\w+",
)

# FastAPI Depends() — dependency injection chain.
_FASTAPI_DEPENDS_RE = re.compile(r"\bDepends\s*\(\s*(\w+)\s*\)")

# Flask. Known anti-patterns (``debug=True`` to ``app.run``, hard-coded
# ``SECRET_KEY``, raw query parameters into SQL, missing CSRF protection).
# ``app.run(debug=True)`` — leaks the Werkzeug debugger to anyone who
# can reach the host. Real-world CVE class.
_FLASK_DEBUG_TRUE_RE = re.compile(
    r"\.run\s*\([^)]*\bdebug\s*=\s*True",
)
# ``app.config['SECRET_KEY'] = '...'`` or
# ``app.secret_key = '...'`` with a string literal. Flagged because
# a literal SECRET_KEY in source is the canonical session-forgery
# vector. Reads from env (``os.environ``, ``config(...)``) are safe.
_FLASK_SECRET_KEY_LITERAL_RE = re.compile(
    r"""(?:
        (?:app|application)\.config\s*\[\s*[\"']SECRET_KEY[\"']\s*\]\s*=\s*[\"'][^\"']+[\"']
        |
        (?:app|application)\.secret_key\s*=\s*[\"'][^\"']+[\"']
    )""",
    re.VERBOSE,
)

# Late-binding closure: ``lambda x: i*x`` inside a loop where ``i``
# changes per iteration. Pattern: ``for i in ...:\n  ... lambda``
# in same body. Caller verifies same-loop scope.
_LAMBDA_IN_LOOP_RE = re.compile(
    r"^\s+for\s+(\w+)\s+in\s[^\n]+:\s*\n[\s\S]{0,200}?lambda\b",
    re.MULTILINE,
)

# ``async for`` missing on async iterators (StreamReader, async generators)
# — heuristic: ``for X in <name>`` where the iterator type hint suggests
# async (AsyncIterator, AsyncGenerator, AsyncIterable).
_ASYNC_ITER_HINT = re.compile(r"AsyncIterator|AsyncGenerator|AsyncIterable")


def _project_root_for_conn(conn: sqlite3.Connection) -> str:
    """Resolve the project root for ``conn`` by inspecting its
    sqlite database file path — paths in the index are stored
    relative to ``<project_root>``, so we need the project root to
    open them regardless of the caller's cwd.

    Returns the empty string when the DB is in-memory or the path
    can't be derived; callers fall back to relative-path open().
    """
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
    except sqlite3.Error:
        return ""
    db_path = row[2] if row else ""
    if not db_path:
        return ""
    # ``.roam/index.db`` → project root is the dir containing ``.roam/``
    parent = os.path.dirname(db_path)
    if os.path.basename(parent) == ".roam":
        return os.path.dirname(parent)
    return parent


# Reuse the first read across detectors in one pass. A path identifies
# a file, not its contents on the next scan (even with equal mtime).
# Standalone callers read directly and never retain a failed read.
#
# KEY DISCIPLINE (2026-07 CI flake root cause): the key is the RESOLVED
# file path — the identity of the thing actually read from disk. It must
# NOT include ``id(conn)``: CPython recycles a dead connection's address,
# so the old ``(id(conn), file_id)`` key let a NEW connection alias a dead
# connection's entries and silently serve ANOTHER project's cached text
# (observed as ``detect_js_shift_in_loop: expected {bugShift}, got set()``
# — the JS e2e test's fresh in-memory conn landed on a recycled id and
# scanned a python-idiom test's cached PYTHON source). ``sqlite3.Connection``
# is not weakref-able, so identity-checking the conn isn't possible;
# path-keying removes conn identity from the equation entirely.
_FILE_TEXT_CACHE: ContextVar[_OrderedDict[tuple[str, str | None], str | None] | None] = ContextVar(
    "roam_file_text", default=None
)
_FILE_TEXT_CACHE_MAX = 4096
_SCAN_REPORTS: ContextVar[dict | None] = ContextVar("roam_idiom_scan_reports", default=None)


@contextmanager
def file_text_scan() -> Iterator[dict]:
    """Share raw text across Python and JS idioms until this scan exits."""
    token = _FILE_TEXT_CACHE.set(_OrderedDict())
    strip_token = _STRIP_CACHE.set(_OrderedDict())
    reports = {}
    report_token = _SCAN_REPORTS.set(reports)
    try:
        yield reports
    finally:
        _SCAN_REPORTS.reset(report_token)
        _STRIP_CACHE.reset(strip_token)
        _FILE_TEXT_CACHE.reset(token)


def _clear_file_text_cache() -> None:
    """Clear the file-text cache. Call from tests that want clean state."""
    for cache in (_FILE_TEXT_CACHE.get(), _STRIP_CACHE.get()):
        if cache is not None:
            cache.clear()


class SourceMismatch(ValueError):
    """Source bytes differ from the index that supplies the candidate's owner."""


def _file_text(conn: sqlite3.Connection, file_id: int, *, expected_hash: str | None = None) -> str | None:
    """Read the source text of a file via roam.index — but the index
    doesn't store source. Instead we read from disk via the file path
    resolved against the project root (paths in the index are
    project-relative, so a bare ``open(path)`` fails when the caller
    isn't sitting at the project root).

    Reuses disk reads within file_text_scan. A missing row or unreadable
    file returns ``None``. An empty file returns ``""``. Pass expected_hash to
    verify the exact bytes being parsed before joining to indexed symbols.
    """
    row = conn.execute("SELECT path FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        return None
    path = row[0]
    if not path:
        return None
    return _read_source_text(os.path.join(_project_root_for_conn(conn), path), expected_hash)


def _read_source_text(path: str, expected_hash: str | None = None) -> str | None:
    """Share the same path and hash keyed reader for standalone and list-based scans."""
    cache = _FILE_TEXT_CACHE.get()
    key = (path, expected_hash)
    if cache is not None and key in cache:
        cache.move_to_end(key)
        return cache[key]
    text: str | None
    try:
        if expected_hash is None:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        else:
            with open(path, "rb") as f:
                source = f.read()
            if hashlib.sha256(source).hexdigest() != expected_hash:
                raise SourceMismatch(path)
            # Match text-mode universal newlines after checking the original bytes.
            text = source.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    except OSError:
        text = None
    if cache is not None:
        cache[key] = text
        if len(cache) > _FILE_TEXT_CACHE_MAX:
            cache.popitem(last=False)
    return text


# Triple-quoted strings (greedy across newlines), single/double quoted
# strings (per-line), and ``#`` comments. Replaced with spaces of the
# same length so line numbers and column offsets stay stable for
# downstream regex matching.
_TRIPLE_QUOTE_RE = re.compile(
    r'(""".*?"""|\'\'\'.*?\'\'\')',
    re.DOTALL,
)
_SINGLE_QUOTE_RE = re.compile(r'("(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\')')
_COMMENT_RE = re.compile(r"#[^\n]*")


_STRIP_CACHE: ContextVar[_OrderedDict | None] = ContextVar("roam_masked_source", default=None)
_STRIP_CACHE_MAX = 4096


def _strip_strings_and_comments(text: str) -> str:
    """Replace strings + comments with same-length whitespace so the
    detector regexes don't false-match inside docstrings or comments.

    Length-preserving so ``text.count("\n", 0, match.start())`` still
    yields the original line number. Cached because all detectors
    that strip apply the same transform — without caching we re-strip
    once per detector per file.
    """
    if not text:
        return text
    # Match the raw reader's lifetime. Long-running hosts must release
    # both the original and the masked source even when a scan raises.
    cache = _STRIP_CACHE.get()
    if cache is not None and text in cache:
        cache.move_to_end(text)
        return cache[text]

    def _blank_multiline(match: re.Match) -> str:
        # Per-SEGMENT instead of per-character: O(lines) not O(chars).
        # The per-char generator join was ~25% of the whole `roam algo`
        # wall time (424K matches × char-wise join on a full sweep).
        return "\n".join(" " * len(seg) for seg in match.group(0).split("\n"))

    def _blank_inline(match: re.Match) -> str:
        # Single-line strings and comments can't contain newlines.
        return " " * (match.end() - match.start())

    out = _TRIPLE_QUOTE_RE.sub(_blank_multiline, text)
    out = _SINGLE_QUOTE_RE.sub(_blank_inline, out)
    out = _COMMENT_RE.sub(_blank_inline, out)
    if cache is not None:
        cache[text] = out
        if len(cache) > _STRIP_CACHE_MAX:
            cache.popitem(last=False)
    return out


# Call-scoped file filter (mirrors `_INCLUDE_TESTS_OVERRIDE`). When set to a set
# of file_ids, the idiom detectors analyze ONLY those files — turning the whole-
# project sweep (17s on roam-code) into a changed-files sweep (sub-second), which
# is what makes `roam verify --deep` viable as a post-edit review. None = all
# files (the default whole-project behavior is unchanged).
_SCOPE_FILE_IDS: set[int] | None = None


def _coerce_idiom_scope(file_ids) -> set[int] | None:
    """Return the module-global scope value for an idiom detector pack."""
    return set(file_ids) if file_ids is not None else None


def _set_idiom_scope_value(scope_globals: dict[str, object], file_ids) -> None:
    """Set an idiom detector pack's module-global file scope."""
    scope_globals["_SCOPE_FILE_IDS"] = _coerce_idiom_scope(file_ids)


def set_idiom_scope(file_ids) -> None:
    """Restrict subsequent idiom-detector runs to ``file_ids`` (None = all).

    Callers MUST reset to None in a ``finally`` (the scope is a module global, so
    a leaked scope would silently narrow an unrelated later run)."""
    _set_idiom_scope_value(globals(), file_ids)


def _idiom_file_rows(conn, languages, scope, *, with_hash=False):
    """Fetch optional content hashes in the same scoped, batched path query."""
    placeholders = ",".join("?" for _ in languages)
    columns = "id, path, hash" if with_hash else "id, path"
    query = f"SELECT {columns} FROM files WHERE language IN ({placeholders})"
    if scope is None:
        return conn.execute(query, languages).fetchall()
    from roam.db.connection import batched_in

    return batched_in(conn, query + " AND id IN ({ph}) ORDER BY id", sorted(scope), pre=languages)


def _idiom_files(conn: sqlite3.Connection, languages: tuple[str, ...], scope: set[int] | None) -> list[tuple[int, str]]:
    """Restrict the SQL read itself when reviewing a subset of files."""
    return [(int(row[0]), row[1]) for row in _idiom_file_rows(conn, languages, scope)]


def _python_files(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    return _idiom_files(conn, ("python",), _SCOPE_FILE_IDS)


def _python_sources(conn: sqlite3.Connection) -> Iterator[tuple[int, str, str | None]]:
    """Use paths from this query and resolve the project root once per detector."""
    files = _python_files(conn)
    if not files:
        return
    root = _project_root_for_conn(conn)
    for file_id, path in files:
        yield file_id, path, _read_source_text(os.path.join(root, path)) if path else None


def _line_to_symbol(conn: sqlite3.Connection, file_id: int) -> list[tuple[int, int, int, str]]:
    """``(symbol_id, line_start, line_end, name)`` for symbols in
    ``file_id`` ordered by line. Used to attribute regex matches to
    the enclosing symbol."""
    return [
        (int(r[0]), int(r[1] or 0), int(r[2] or 0), r[3])
        for r in conn.execute(
            "SELECT id, line_start, line_end, name FROM symbols WHERE file_id = ? ORDER BY line_start",
            (file_id,),
        ).fetchall()
    ]


class _FileSymbols:
    """Look up owners on the first candidate and reuse even an empty result for that file."""

    def __init__(self, conn: sqlite3.Connection, file_id: int):
        self.conn = conn
        self.file_id = file_id

    @cached_property
    def rows(self) -> list[tuple[int, int, int, str]]:
        return _line_to_symbol(self.conn, self.file_id)

    def enclosing(self, line: int) -> tuple[int, str] | None:
        return _enclosing_symbol(line, self.rows)


def _enclosing_symbol(line_no: int, sym_index: list[tuple[int, int, int, str]]) -> tuple[int, str] | None:
    """Return the innermost ``(symbol_id, name)`` whose line range
    contains ``line_no``, or ``None``. Innermost = max line_start."""
    best: tuple[int, str] | None = None
    best_start = -1
    for sid, start, end, name in sym_index:
        if start <= line_no <= end and start > best_start:
            best = (sid, name)
            best_start = start
    return best


# ---------------------------------------------------------------------------
# Detectors
# ---------------------------------------------------------------------------


def _idiom_finding(
    *,
    task_id: str,
    detected_way: str,
    symbol_id: int,
    symbol_name: str,
    file_path: str,
    line_no: int,
    reason: str,
    confidence: str = "high",
    fix: str | None = None,
) -> dict:
    """Build a finding dict in the shape ``catalog.detectors._finding``
    produces, so the same downstream calibration / display works."""
    return {
        "task_id": task_id,
        "detected_way": detected_way,
        "suggested_way": detected_way,
        "symbol_id": symbol_id,
        "symbol_name": symbol_name,
        "kind": "function",
        "location": f"{file_path}:{line_no}",
        "confidence": confidence,
        "reason": reason,
        "fix": fix or "",
    }


def detect_mutable_default_arg(conn: sqlite3.Connection) -> list[dict]:
    """Find ``def foo(x=[])`` / ``def foo(d={})`` patterns."""
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if text:
            text = _strip_strings_and_comments(text)
        if not text:
            continue
        sym_index = _FileSymbols(conn, file_id)
        for match in _MUTABLE_DEFAULT_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            param = match.group(1)
            findings.append(
                _idiom_finding(
                    task_id="py-mutable-default-arg",
                    detected_way="default-mutable",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason=(f"Mutable default arg: ``{param}={match.group(2)}`` is shared across calls"),
                    confidence="high",
                    fix=f"def fn({param}=None): ...; if {param} is None: {param} = [] / {{}} / set()",
                )
            )
    return findings


def detect_bare_except(conn: sqlite3.Connection) -> list[dict]:
    """Find ``except:`` (no exception type)."""
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if not text or "except" not in text:
            continue
        text = _strip_strings_and_comments(text)
        sym_index = _FileSymbols(conn, file_id)
        for match in _BARE_EXCEPT_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-bare-except",
                    detected_way="catch-all",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason="bare ``except:`` catches SystemExit/KeyboardInterrupt — shutdown signals masked",
                    confidence="high",
                    fix="except Exception:  # or the specific class you mean to handle",
                )
            )
    return findings


def detect_none_eq(conn: sqlite3.Connection) -> list[dict]:
    """Find ``x == None`` / ``x != None``."""
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if text:
            text = _strip_strings_and_comments(text)
        if not text:
            continue
        sym_index = _FileSymbols(conn, file_id)
        for match in _NONE_EQ_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            op = match.group(1)
            replacement = "is" if op == "==" else "is not"
            findings.append(
                _idiom_finding(
                    task_id="py-none-eq",
                    detected_way="eq-not-is",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason=f"``{op} None`` invokes ``__eq__``; use ``{replacement} None`` (idiomatic, faster)",
                    confidence="medium",
                    fix=f"x {replacement} None",
                )
            )
    return findings


def _match_in_doc_or_comment(text: str, start: int) -> bool:
    """True if the match at ``start`` is inside a ``#`` comment or a triple-
    quoted docstring. Used by the detectors that must scan RAW text (they need
    intact quotes — e.g. the ``f"`` indicator, or a ``"|"`` separator) and so
    can't pre-strip strings: this keeps them from self-flagging their own
    documentation / example prose."""
    line_begin = text.rfind("\n", 0, start) + 1
    if text[line_begin:start].lstrip().startswith("#"):
        return True
    head = text[:start]
    return head.count('"""') % 2 == 1 or head.count("'''") % 2 == 1


def _logger_fstring_finding(text: str, match, sym_index, path: str) -> dict | None:
    """Map one logger-fstring regex match to a finding, or None when it's in a
    docstring/comment (self-doc) or has no enclosing symbol."""
    if _match_in_doc_or_comment(text, match.start()):
        return None
    line_no = text.count("\n", 0, match.start()) + 1
    sym = sym_index.enclosing(line_no)
    if sym is None:
        return None
    return _idiom_finding(
        task_id="py-logger-fstring",
        detected_way="eager-format",
        symbol_id=sym[0],
        symbol_name=sym[1],
        file_path=path,
        line_no=line_no,
        reason="f-string in logger call evaluates even when level discards the message",
        confidence="high",
        fix='logger.info("x=%s", x)',
    )


def detect_logger_fstring(conn: sqlite3.Connection) -> list[dict]:
    """Find ``logger.info(f"...")`` — eager-format anti-pattern.

    Doesn't pre-strip strings/comments because the f-string indicator
    (``f"`` / ``f'``) requires the opening quote to be intact — the
    stripper blanks it out. Instead `_match_in_doc_or_comment` (in the
    per-match helper) skips matches inside docstrings/comments so a detector
    documenting ``logger.info(f"...")`` in its own docstring won't self-flag.
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if not text:
            continue
        sym_index = _FileSymbols(conn, file_id)
        for match in _LOGGER_FSTRING_RE.finditer(text):
            f = _logger_fstring_finding(text, match, sym_index, path)
            if f is not None:
                findings.append(f)
    return findings


def _async_function_ranges(conn: sqlite3.Connection, file_id: int) -> list[tuple[int, int, int, str]]:
    """``(symbol_id, line_start, line_end, name)`` for async functions
    in ``file_id`` only. Used by sync-in-async detector to scope its
    scan to coroutine bodies."""
    return [
        (int(r[0]), int(r[1] or 0), int(r[2] or 0), r[3])
        for r in conn.execute(
            "SELECT id, line_start, line_end, name FROM symbols WHERE file_id = ? AND is_async = 1 ORDER BY line_start",
            (file_id,),
        ).fetchall()
    ]


def detect_sync_in_async(conn: sqlite3.Connection) -> list[dict]:
    """Find blocking sync IO calls inside ``async def`` bodies.

    Canonical Python production bug: ``requests.get`` / ``time.sleep`` /
    ``subprocess.run`` inside an async coroutine blocks the event
    loop, starving every other task on the loop. The fixes are
    well-known (``httpx.AsyncClient``, ``asyncio.sleep``, etc.) — this
    detector flags the exact line + suggests the swap.

    Scope: scan source text within the line range of every
    ``is_async=1`` symbol. Skip files with no async symbols.
    """
    findings: list[dict] = []
    for file_id, path in _python_files(conn):
        async_ranges = _async_function_ranges(conn, file_id)
        if not async_ranges:
            continue
        text = _file_text(conn, file_id)
        if text:
            text = _strip_strings_and_comments(text)
        if not text:
            continue
        lines = text.splitlines()
        for sym_id, start, end, sym_name in async_ranges:
            # Slice the body lines (1-indexed).
            body = "\n".join(lines[max(start - 1, 0) : end])
            for pattern, suggestion in _SYNC_IN_ASYNC_PATTERNS:
                for match in pattern.finditer(body):
                    # Compute 1-indexed line within the file.
                    body_offset = body.count("\n", 0, match.start())
                    line_no = start + body_offset
                    findings.append(
                        _idiom_finding(
                            task_id="py-sync-in-async",
                            detected_way="blocking-call",
                            symbol_id=sym_id,
                            symbol_name=sym_name,
                            file_path=path,
                            line_no=line_no,
                            reason=(
                                f"blocking ``{match.group(0)}`` inside ``async def {sym_name}`` starves the event loop"
                            ),
                            confidence="high",
                            fix=suggestion,
                        )
                    )
    return findings


def detect_star_import(conn: sqlite3.Connection) -> list[dict]:
    """Find ``from X import *`` — namespace pollution.

    These can shadow names silently and make ``mypy --strict`` /
    ``ruff F401`` impossible to use. Surfaces ALL star imports
    (low confidence: many codebases legitimately re-export this way
    in ``__init__.py``).
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if not text or "*" not in text:
            continue
        text = _strip_strings_and_comments(text)
        sym_index = _FileSymbols(conn, file_id)
        for match in _STAR_IMPORT_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            # Star imports are typically at module level — sym may be None
            # (no enclosing fn). Synthesise a module-level handle.
            if sym is None:
                # Use the first symbol in the file as the anchor
                if not sym_index.rows:
                    continue
                sym = (sym_index.rows[0][0], "<module>")
            findings.append(
                _idiom_finding(
                    task_id="py-star-import",
                    detected_way="namespace-pollution",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason="``from X import *`` shadows names silently and breaks static analysis",
                    confidence="low",
                    fix="from X import explicit_name1, explicit_name2",
                )
            )
    return findings


def detect_dict_keys_iter(conn: sqlite3.Connection) -> list[dict]:
    """Find ``for k in d.keys():`` — redundant, slower than ``for k in d``.

    Iterating a dict yields keys by default; ``.keys()`` allocates
    a view and adds a function-call cost on every iteration.
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if not text or ".keys(" not in text:
            continue
        text = _strip_strings_and_comments(text)
        sym_index = _FileSymbols(conn, file_id)
        for match in _DICT_KEYS_ITER_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-dict-keys-iter",
                    detected_way="redundant-keys",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason="``for k in d.keys()`` is redundant — iterating ``d`` yields keys directly",
                    confidence="high",
                    fix="for k in d:",
                )
            )
    return findings


def detect_async_with_missing(conn: sqlite3.Connection) -> list[dict]:
    """Find ``aiofiles.open(...)`` / ``httpx.AsyncClient(...)`` not
    inside an ``async with`` — async resource leak.

    Both are common in modern async Python. The async resource must
    be explicitly entered with ``async with`` or the connection /
    file pool isn't released.
    """
    findings: list[dict] = []
    patterns = [
        (_ASYNC_OPEN_RE, "aiofiles.open(...)", "async with aiofiles.open(...) as f:"),
        (_HTTPX_CLIENT_RE, "httpx.AsyncClient(...)", "async with httpx.AsyncClient() as client:"),
    ]
    for file_id, path, text in _python_sources(conn):
        if not text or ("aiofiles.open" not in text and "httpx.AsyncClient" not in text):
            continue
        text = _strip_strings_and_comments(text)
        sym_index = _FileSymbols(conn, file_id)
        for line_no, line in enumerate(text.splitlines(), 1):
            if "async with " in line:
                continue
            for pattern, what, fix in patterns:
                if pattern.search(line):
                    sym = sym_index.enclosing(line_no)
                    if sym is None:
                        continue
                    findings.append(
                        _idiom_finding(
                            task_id="py-async-with-missing",
                            detected_way="async-resource-leak",
                            symbol_id=sym[0],
                            symbol_name=sym[1],
                            file_path=path,
                            line_no=line_no,
                            reason=f"``{what}`` not entered with ``async with`` — connection pool may leak",
                            confidence="high",
                            fix=fix,
                        )
                    )
    return findings


def detect_type_eq(conn: sqlite3.Connection) -> list[dict]:
    """Find ``type(x) == X`` — should be ``isinstance(x, X)``.

    ``type() ==`` only matches the exact class; doesn't catch
    subclasses. ``isinstance`` is what users almost always want.
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if not text or "type(" not in text:
            continue
        text = _strip_strings_and_comments(text)
        sym_index = _FileSymbols(conn, file_id)
        for match in _TYPE_EQ_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-type-eq",
                    detected_way="type-not-isinstance",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason="``type(x) == X`` misses subclasses; use ``isinstance(x, X)``",
                    confidence="high",
                    fix="isinstance(x, X)",
                )
            )
    return findings


def detect_pandas_iterrows(conn: sqlite3.Connection) -> list[dict]:
    """Find pandas ``DataFrame.iterrows()`` row loops.

    This is a Python-specific performance idiom rather than a universal
    complexity-class detector: pandas documents that ``itertuples()`` is
    generally faster and preserves dtypes better when row iteration is
    unavoidable.
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if text:
            text = _strip_strings_and_comments(text)
        if not text or "iterrows" not in text:
            continue
        sym_index = _FileSymbols(conn, file_id)
        for match in _PANDAS_ITERROWS_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-pandas-iterrows",
                    detected_way="series-row-loop",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason="pandas DataFrame.iterrows() yields Series rows; prefer vectorized ops or itertuples()",
                    confidence="medium",
                    fix="for row in df.itertuples(index=False): ...",
                )
            )
    return findings


def detect_async_not_awaited(conn: sqlite3.Connection) -> list[dict]:
    """Find calls to async functions that aren't ``await``ed.

    Calling an async function without ``await`` returns a coroutine
    object that's never executed — the call silently does nothing.
    This is a top-3 cause of "why doesn't my async code run?" on
    StackOverflow.

    Approach: build the set of known async function NAMES from the
    index. For each Python file, scan source text (after stripping
    strings/comments) for ``<name>(`` calls. If the call isn't
    preceded by ``await ``, ``asyncio.gather(``, ``asyncio.create_task(``,
    ``asyncio.run(``, ``loop.run_until_complete(``, ``ensure_future(``,
    or ``= `` (assignment to coroutine for later use), flag it.

    Conservative: requires the called name to be known-async via the
    index, so we don't false-flag every `foo()` call when `foo` happens
    to share a name with an async function elsewhere (the index has
    the actual symbol — we're asking ``is THIS name async-only?``).
    """
    findings: list[dict] = []
    # Build set of known async function names. Filter to names that are
    # ONLY defined as async (no sync overload) to keep precision high.
    rows = conn.execute(
        "SELECT name, SUM(is_async) AS n_async, COUNT(*) AS n_total "
        "FROM symbols WHERE kind IN ('function', 'method') GROUP BY name"
    ).fetchall()
    async_names = {r[0] for r in rows if r[0] and r[1] and r[1] == r[2]}
    if not async_names:
        return findings

    if len(async_names) > 1000:
        return findings
    # Match each bare call once, independent of how many async names the
    # index contains. Foreign extractors can supply non-word names. Those
    # require the original escaped alternatives and boundary semantics.
    if all(re.fullmatch(r"\w+", name) for name in async_names):
        name_pattern = re.compile(r"\b(\w+)\s*\(")
    else:
        alternatives = "|".join(re.escape(n) for n in sorted(async_names, key=len, reverse=True))
        name_pattern = re.compile(r"(?<![\w.])(" + alternatives + r")\s*\(")
    safe_prefixes = (
        "await ",
        "asyncio.gather(",
        "asyncio.create_task(",
        "asyncio.run(",
        "asyncio.ensure_future(",
        "asyncio.wait(",
        "asyncio.wait_for(",
        "ensure_future(",
        "create_task(",
        "loop.run_until_complete(",
        "self.loop.run_until_complete(",
        # Function definition prefix — ``async def NAME(`` is a
        # declaration, not a call. Without this guard we false-flag
        # the function being defined as if it were calling itself.
        "def ",
    )

    for file_id, path, text in _python_sources(conn):
        if text:
            text = _strip_strings_and_comments(text)
        if not text:
            continue
        sym_index = _FileSymbols(conn, file_id)
        for match in name_pattern.finditer(text):
            if match.group(1) not in async_names or (match.start() and text[match.start() - 1] == "."):
                continue
            # Look at the 80 chars before the match to check for safe prefixes
            # or assignment patterns.
            start = max(0, match.start() - 80)
            preceding = text[start : match.start()]
            # Skip if it's awaited/gathered/etc.
            if any(sp in preceding[-30:] for sp in safe_prefixes):
                continue
            # Skip if it's a coroutine assignment (=) within the last 5 chars
            # ``coro = some_async_fn(...)`` — legitimate "save for later".
            tail = preceding[-5:].strip()
            if tail.endswith("="):
                continue
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-async-not-awaited",
                    detected_way="missing-await",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason=(
                        f"call to async function ``{match.group(1)}`` not awaited — returns a coroutine that never runs"
                    ),
                    confidence="medium",
                    fix=f"await {match.group(1)}(...)",
                )
            )
    return findings


def detect_lambda_in_loop(conn: sqlite3.Connection) -> list[dict]:
    """Find ``lambda`` in a ``for``-loop body — classic late-binding bug.

    The lambda captures the loop variable by reference, so all
    lambdas end up bound to the LAST value of the variable. Fix:
    add ``i=i`` default argument or use functools.partial.
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if not text or "lambda" not in text:
            continue
        text = _strip_strings_and_comments(text)
        sym_index = _FileSymbols(conn, file_id)
        for match in _LAMBDA_IN_LOOP_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            var = match.group(1)
            # Precision: the late-binding bug requires the lambda to CAPTURE the
            # loop variable. A lambda whose body never references `var` — e.g. a
            # sort key `sort(key=lambda c: -len(c))` that happens to sit within
            # 200 chars of an unrelated `for nb in …:` — is safe. Check the
            # lambda's tail on its own line (strings/comments already blanked).
            lam_end = match.end()
            line_end = text.find("\n", lam_end)
            tail = text[lam_end : (line_end if line_end != -1 else len(text))]
            if not re.search(rf"\b{re.escape(var)}\b", tail):
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-lambda-in-loop",
                    detected_way="late-binding-closure",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason=(
                        f"``lambda`` inside ``for {var} in …`` loop — late binding: "
                        f"all lambdas bind to the LAST value of {var}"
                    ),
                    confidence="medium",
                    fix=f"lambda x, {var}={var}: ...  # capture by default arg",
                )
            )
    return findings


def detect_django_n1(conn: sqlite3.Connection) -> list[dict]:
    """Find Django ORM N+1 patterns:

    EXPERIMENTAL / opt-in: measured 17% blind precision on stranger repos as
    of 2026-07-13; excluded by default until context-aware rework measures >=70%.

    * ``.objects.filter(...)`` / ``.get(...)`` *inside* a loop body.
    * ``.all()`` immediately followed by ``for x in qs:`` (suggests
      ``.select_related()`` / ``.prefetch_related()``).
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if text:
            text = _strip_strings_and_comments(text)
        if not text:
            continue
        # Require a Django ORM hint anywhere in the file. Without
        # ``.objects.`` (the manager indicator) or an explicit Django
        # import, a ``.all()`` shape might be a custom collection or a
        # different ORM — firing would be a false positive.
        has_django_hint = ".objects." in text or "from django" in text or "import django" in text
        if not has_django_hint:
            continue
        sym_index = _FileSymbols(conn, file_id)
        for match in _DJANGO_ALL_THEN_FOR.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            # Suppress when the queryset chain already eager-loads via
            # select_related or prefetch_related. Look back from the
            # ``.all()`` call to the assignment (or 200 chars max) for
            # those calls. They defuse the N+1 — firing here would be a
            # false positive.
            chain_start = max(0, match.start() - 200)
            chain = text[chain_start : match.start()]
            if "select_related(" in chain or "prefetch_related(" in chain:
                continue
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-django-n1",
                    detected_way="all-then-for",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason="``.all()`` then iterate — likely N+1; use ``.select_related()`` / ``.prefetch_related()``",
                    confidence="medium",
                    fix=".all().select_related('fk_field')",
                )
            )
        # filter/get inside loop: detect by walking lines, tracking
        # indent depth from preceding ``for``/``while``.
        lines = text.splitlines()
        for i, line in enumerate(lines, 1):
            if not _DJANGO_FILTER_IN_LOOP.search("\n" + line):
                continue
            # Look back up to 20 lines for ``for X in`` at lesser indent
            current_indent = len(line) - len(line.lstrip())
            in_loop = False
            for back in range(max(0, i - 20), i - 1):
                prev = lines[back]
                prev_indent = len(prev) - len(prev.lstrip())
                if prev_indent < current_indent and (
                    prev.lstrip().startswith("for ") or prev.lstrip().startswith("while ")
                ):
                    in_loop = True
                    break
            if not in_loop:
                continue
            sym = sym_index.enclosing(i)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-django-n1",
                    detected_way="query-in-loop",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=i,
                    reason="Django ORM query inside loop — N+1; lift the query out or use ``.in_bulk()``",
                    confidence="high",
                    fix="ids = [x.id for x in items]; lookup = Model.objects.in_bulk(ids)",
                )
            )
    return findings


def detect_sqlalchemy_lazy(conn: sqlite3.Connection) -> list[dict]:
    """Find SQLAlchemy ``.all()`` then iterate-with-attribute patterns.

    Heuristic: the file has ``relationship(`` (so it defines models)
    AND the ``.all()`` call is immediately followed by a ``for``-loop
    that accesses an attribute on each item. The accessed attribute
    is likely a relationship that triggers a lazy SELECT per row.
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if text:
            text = _strip_strings_and_comments(text)
        if not text:
            continue
        # Quick reject: must have at least one relationship() declaration
        if not _SQLALCHEMY_RELATIONSHIP.search(text):
            continue
        sym_index = _FileSymbols(conn, file_id)
        for match in _SQLALCHEMY_ALL_THEN_DOT.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            # Suppress when the query expression already eager-loads via
            # joinedload / selectinload / contains_eager. Look back from
            # the ``.all()`` call to the start of the statement (or 200
            # chars, whichever is shorter).
            chain_start = max(0, match.start() - 200)
            chain = text[chain_start : match.start()]
            if (
                "joinedload(" in chain
                or "selectinload(" in chain
                or "contains_eager(" in chain
                or "subqueryload(" in chain
            ):
                continue
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-sqlalchemy-lazy",
                    detected_way="lazy-load-in-loop",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason=".all() then for-loop accessing attr — likely lazy-load N+1",
                    confidence="medium",
                    fix=".options(selectinload(Model.relationship)).all()",
                )
            )
    return findings


def detect_fastapi_depends(conn: sqlite3.Connection) -> list[dict]:
    """Inventory FastAPI ``Depends(X)`` provider chain.

    EXPERIMENTAL / opt-in: measured 0% blind precision on stranger repos as
    of 2026-07-13; excluded by default until context-aware rework measures >=70%.

    Not strictly an anti-pattern; surfaces as info-level findings so
    agents can discover the dependency graph for FastAPI apps.
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if text:
            text = _strip_strings_and_comments(text)
        if not text:
            continue
        if "Depends(" not in text:
            continue
        sym_index = _FileSymbols(conn, file_id)
        seen: set[tuple[int, str]] = set()
        for match in _FASTAPI_DEPENDS_RE.finditer(text):
            provider = match.group(1)
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            key = (sym[0], provider)
            if key in seen:
                continue
            seen.add(key)
            findings.append(
                _idiom_finding(
                    task_id="py-fastapi-depends",
                    detected_way="dependency-provider",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason=f"FastAPI dependency: depends on ``{provider}``",
                    confidence="high",
                    fix="",
                )
            )
    return findings


def detect_flask_debug_true(conn: sqlite3.Connection) -> list[dict]:
    """Find ``app.run(debug=True)`` — leaks the Werkzeug debugger.

    Real-world CVE class. The Werkzeug debugger exposes an interactive
    Python REPL bound to the HTTP port; anyone who can reach the host
    can run arbitrary code in the application's process.
    """
    findings: list[dict] = []
    for file_id, path in _python_files(conn):
        # Test fixtures intentionally enable debug mode and are not production exposure risks.
        if is_test_path(path):
            continue
        text = _file_text(conn, file_id)
        if text:
            text = _strip_strings_and_comments(text)
        if not text:
            continue
        if ".run(" not in text:
            continue
        sym_index = _FileSymbols(conn, file_id)
        for match in _FLASK_DEBUG_TRUE_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-flask-debug-true",
                    detected_way="debug-true",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason="``debug=True`` exposes the Werkzeug debugger; gate behind an env check",
                    confidence="high",
                    fix="app.run(debug=os.environ.get('FLASK_DEBUG') == '1')",
                )
            )
    return findings


def detect_flask_secret_key_literal(conn: sqlite3.Connection) -> list[dict]:
    """Find a literal Flask ``SECRET_KEY`` in source.

    A hard-coded SECRET_KEY in the repository compromises every signed
    cookie / session token the app has issued — anyone with read access
    to the source can forge sessions. Reads from environment variables
    or config files are skipped (the regex requires a string literal
    immediately after ``=``).
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if text:
            text = _strip_strings_and_comments(text)
        if not text:
            continue
        if "SECRET_KEY" not in text and "secret_key" not in text:
            continue
        sym_index = _FileSymbols(conn, file_id)
        for match in _FLASK_SECRET_KEY_LITERAL_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-flask-secret-key-literal",
                    detected_way="hardcoded-secret",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason="``SECRET_KEY`` is a string literal in source — read from env / secret manager instead",
                    confidence="high",
                    fix="app.config['SECRET_KEY'] = os.environ['SECRET_KEY']",
                )
            )
    return findings


def detect_sync_calls_async_via_graph(conn: sqlite3.Connection) -> list[dict]:
    """Use the call graph to find sync functions calling async ones.

    Complement to ``detect_async_not_awaited`` (regex-based on names).
    This walks ``edges.kind='call'`` and reports edges where source
    is sync and target is async. Strong-evidence finding because it's
    backed by the indexed graph not text matching.

    Skips when the source itself is a known wrapper (test runner,
    ``asyncio.run``-style entry point) by name.
    """
    findings: list[dict] = []
    # Names that are legitimate sync→async entry points and should be
    # excluded from the scan.
    skip_source_names = {"main", "cli", "run", "entrypoint", "_main", "__main__"}
    # W512: edge-kind vocabulary lives in roam.db.edge_kinds — pure
    # call edges only for sync→async detection (we want the call
    # graph, not reference reads).
    _idioms_call_kind_ph = ", ".join("?" for _ in CALL_EDGE_KINDS)
    try:
        rows = conn.execute(
            f"""
            SELECT e.source_id, src.name AS src_name, src.is_async AS src_async,
                   e.target_id, tgt.name AS tgt_name,
                   src_f.path AS src_file, src.line_start AS src_line
            FROM edges e
            JOIN symbols src ON src.id = e.source_id
            JOIN symbols tgt ON tgt.id = e.target_id
            JOIN files src_f ON src_f.id = src.file_id
            WHERE e.kind IN ({_idioms_call_kind_ph})
              AND src.kind IN ('function', 'method')
              AND tgt.kind IN ('function', 'method')
              AND tgt.is_async = 1
              AND src.is_async = 0
              AND COALESCE(src_f.file_role, '') != 'test'
            """,
            CALL_EDGE_KINDS,
        ).fetchall()
    except sqlite3.OperationalError:
        return findings
    seen: set[tuple[int, int]] = set()
    for r in rows:
        sid = int(r["source_id"])
        tid = int(r["target_id"])
        key = (sid, tid)
        if key in seen:
            continue
        seen.add(key)
        if r["src_name"] in skip_source_names:
            continue
        findings.append(
            _idiom_finding(
                task_id="py-sync-calls-async",
                detected_way="missing-await-graph",
                symbol_id=sid,
                symbol_name=r["src_name"],
                file_path=r["src_file"],
                line_no=int(r["src_line"] or 0),
                reason=(
                    f"sync ``{r['src_name']}`` calls async ``{r['tgt_name']}`` — "
                    f"either ``await`` it (mark caller async) or use ``asyncio.run``"
                ),
                confidence="medium",
                fix=f"async def {r['src_name']}(...): await {r['tgt_name']}(...)",
            )
        )
    return findings


def detect_lock_without_with(conn: sqlite3.Connection) -> list[dict]:
    """Find ``lock.acquire()`` without ``with``-block — lock leak.

    Threading.Lock and threading.RLock are context managers; using
    ``acquire()`` directly without try/finally is a deadlock waiting
    to happen on exception paths.
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if not text or ".acquire" not in text:
            continue
        text = _strip_strings_and_comments(text)
        sym_index = _FileSymbols(conn, file_id)
        for match in _LOCK_ACQUIRE_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            # Skip if this line is inside a try/with block — heuristic:
            # check the 200 chars before for ``with`` or ``try:``.
            preceding = text[max(0, match.start() - 200) : match.start()]
            if "with " in preceding[-80:] or "try:" in preceding[-200:]:
                continue
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            var = match.group(1)
            findings.append(
                _idiom_finding(
                    task_id="py-lock-without-with",
                    detected_way="lock-leak",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason=f"``{var}.acquire()`` outside try/with — lock may leak on exception",
                    confidence="medium",
                    fix=f"with {var}: ...",
                )
            )
    return findings


def detect_open_without_with(conn: sqlite3.Connection) -> list[dict]:
    """Find ``open(...)`` calls that aren't inside a ``with`` block —
    real file resource leak pattern.

    Approach: scan each line; if it contains ``open("..."`` but no
    ``with`` keyword, flag it. Conservative — skips ``os.open`` /
    ``codecs.open`` (they're often legitimately not in with). Won't
    catch ``f = open(...)`` on a multi-line statement; for that we'd
    need AST parsing. Good enough for the common case.
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if not text or "open(" not in text:
            continue
        text = _strip_strings_and_comments(text)
        sym_index = _FileSymbols(conn, file_id)
        for ln_no, line in enumerate(text.splitlines(), 1):
            if "open(" not in line:
                continue
            # Strip strings/comments roughly to avoid matching ``"open("`` text.
            # Heuristic: drop everything after a # not inside a string.
            stripped = line.split("#", 1)[0]
            if "open(" not in stripped:
                continue
            if "with " in stripped or "async with " in stripped:
                continue
            if not _OPEN_WITHOUT_WITH_RE.search(stripped):
                continue
            sym = sym_index.enclosing(ln_no)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-open-without-with",
                    detected_way="resource-leak",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=ln_no,
                    reason="``open(...)`` outside a ``with`` block — file may not be closed on exception",
                    confidence="medium",
                    fix="with open(...) as f:\n    ...",
                )
            )
    return findings


def has_decorator(decorators: str | None, name: str) -> bool:
    """Return True when ``decorators`` contains a top-level decorator
    matching ``name`` exactly (or ``@name(...)``).

    The substring naive check matches false positives — e.g.
    ``LIKE '%pytest.fixture%'`` matches a click.option help text
    that *mentions* pytest.fixture. This helper splits on the
    comma-joined decorator list and checks each part starts with
    ``@<name>`` followed by ``(``, space, or end of string.
    """
    if not decorators:
        return False
    needle = name.lstrip("@").lower()
    for part in decorators.split(","):
        part = part.strip()
        if not part.startswith("@"):
            continue
        body = part[1:].lower().strip()
        # Match exact, or ``name(`` prefix, or ``name `` prefix.
        if body == needle or body.startswith(needle + "(") or body.startswith(needle + " "):
            return True
    return False


def fixture_kind(decorators: str | None) -> str | None:
    """Return ``"pytest"`` / ``"asyncio"`` / ``"parametrize"`` / ``None``
    based on the test-suite decorators present.

    Used by ``roam context`` to surface ``[pytest fixture]`` etc. badges
    so agents reading test code immediately see fixture lifecycle.
    """
    if not decorators:
        return None
    if has_decorator(decorators, "pytest.fixture") or has_decorator(decorators, "fixture"):
        # @pytest.fixture or just @fixture (when imported)
        return "pytest fixture"
    if has_decorator(decorators, "pytest.mark.parametrize"):
        return "parametrize"
    if has_decorator(decorators, "pytest.mark.asyncio"):
        return "async test"
    if has_decorator(decorators, "pytest.mark.skip") or has_decorator(decorators, "pytest.mark.skipif"):
        return "skipped test"
    return None


def is_model_class(signature: str | None, decorators: str | None) -> tuple[bool, str | None]:
    """Heuristic: return ``(is_model, kind_label)`` for a class.

    Recognises:
    * ``BaseModel`` subclass → Pydantic model
    * ``@dataclass`` / ``@dataclasses.dataclass`` → stdlib dataclass
    * ``@pydantic.dataclasses.dataclass`` → pydantic dataclass
    * ``@attr.s`` / ``@attrs.define`` → attrs
    * ``msgspec.Struct`` subclass → msgspec
    * ``NamedTuple`` subclass / ``@typing.NamedTuple`` → typed tuple
    * ``TypedDict`` subclass → TypedDict
    * ``Enum`` / ``IntEnum`` / ``StrEnum`` → enum

    Returned label is one of: ``pydantic``, ``dataclass``, ``attrs``,
    ``msgspec``, ``namedtuple``, ``typeddict``, ``enum``, or ``None``.
    Useful for ``roam context`` to display a model badge.
    """
    sig = (signature or "").lower()
    dec = (decorators or "").lower()
    # Decorator-based first (cheaper, more deterministic)
    if "@dataclass" in dec or "@dataclasses.dataclass" in dec:
        return True, "dataclass"
    if "@pydantic.dataclasses" in dec:
        return True, "pydantic-dataclass"
    if "@attr.s" in dec or "@attrs.define" in dec or "@attr.define" in dec:
        return True, "attrs"
    # Inheritance-based
    if "basemodel" in sig and "pydantic" not in sig:
        # Common: ``class User(BaseModel):`` (BaseModel imported from pydantic)
        return True, "pydantic"
    if "pydantic.basemodel" in sig:
        return True, "pydantic"
    if "msgspec.struct" in sig or "(struct)" in sig:
        return True, "msgspec"
    if "namedtuple" in sig:
        return True, "namedtuple"
    if "typeddict" in sig:
        return True, "typeddict"
    if "(enum)" in sig or "(intenum)" in sig or "(strenum)" in sig or "(flag)" in sig:
        return True, "enum"
    return False, None


# A regex built from a ``"|".join(...)`` alternation. Matched on RAW source (the
# ``|`` inside the string literal IS the signal, so this one detector does NOT
# strip string contents). Captures both quote styles.
_PIPE_JOIN_RE = re.compile(r"""['"]\|['"]\s*\.\s*join\(""")


def detect_regex_alternation_join(conn: sqlite3.Connection) -> list[dict]:
    """Flag ``re.compile("|".join(<variable collection>))`` — the speed flaw.

    Python's ``re`` engine re-tries every alternative at each text position, so a
    regex whose body is an N-way alternation of literals is O(text × N) to match.
    Built from a RUNTIME collection (a variable or comprehension, not a small
    literal list) N can be large — measured 9.6s on roam's own dead-code test
    scan (641 names × ~20 MB), fixed by switching to O(text) word-set membership.

    Precision: requires (a) ``re.compile`` within ~220 chars before the join and
    (b) the join argument to be a NON-literal collection (first token after
    ``join(`` is not ``[ ( { ' "`` — i.e. a name/call/comprehension, not a small
    hand-written list). That admits the real flaw shapes (``join(names)``,
    ``join(re.escape(n) for n in seq)``, ``join(sorted(xs))``) while skipping
    ``join(["GET","POST"])``-style small constant alternations.
    """
    findings: list[dict] = []
    for file_id, path, text in _python_sources(conn):
        if not text or ('"|"' not in text and "'|'" not in text):
            continue
        sym_index = _FileSymbols(conn, file_id)
        for m in _PIPE_JOIN_RE.finditer(text):
            start = m.start()
            if "re.compile" not in text[max(0, start - 220) : start]:
                continue
            # A tool that documents this very pattern must not flag its own prose.
            if _match_in_doc_or_comment(text, start):
                continue
            # First non-space char of the join argument.
            j = m.end()
            while j < len(text) and text[j] in " \t\n":
                j += 1
            if j >= len(text) or text[j] in "[({\"'":
                continue  # literal collection / generator-in-parens → not the flaw
            line_no = text.count("\n", 0, start) + 1
            sym = sym_index.enclosing(line_no)
            if sym is None:
                continue
            findings.append(
                _idiom_finding(
                    task_id="py-regex-alt-join",
                    detected_way="alternation-regex",
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason=(
                        'regex compiled from a `"|".join(<collection>)` alternation; '
                        "`re` re-tries every alternative at each position, so matching is "
                        "O(text x N). On a large collection this dominates (9.6s in roam's "
                        "own dead-code scan before the fix)."
                    ),
                    confidence="medium",
                    fix=(
                        "For LITERAL alternations, tokenize once and test set membership: "
                        "`names = frozenset(parts); hits = names.intersection("
                        "re.findall(r'\\w+', text))` — O(text), independent of N. For "
                        "overlapping / non-word patterns use an Aho-Corasick automaton."
                    ),
                )
            )
    return findings


# ---- loop-body performance idioms (2026-06-11 wave) -----------------------
#
# Cheap lexical gates decide which files merit parsing. Only the AST establishes
# repeated work. No source window or indentation test can establish loop scope.
_POSSIBLE_INCREMENT = re.compile(r",\s*0\s*\)\s*\+\s*1\b")
_POSSIBLE_CONCAT = re.compile(r"(?m)^[ \t]*(\w+)\s*=\s*\1\s*\+\s*\[")
_POSSIBLE_APPEND = re.compile(r"\b(\w+)\s*\.\s*append\b")
_POSSIBLE_SORT = re.compile(r"\b(\w+)\s*\.\s*sort\b|(?:^|[=;])[\s(]*sorted\s*\(\s*(\w+)")
_POSSIBLE_COPY_IMPORT = re.compile(r"\b(?:from\s+copy\s+import|import\b[^\n]*\bcopy\b)")
_POSSIBLE_FRAME_IMPORT = re.compile(r"\b(?:from\s+(?:numpy|pandas)\s+import|import\b[^\n]*\b(?:numpy|pandas)\b)")


def _possible_repeated_work(text, task):
    """Return candidate lines in order. An import can affect any function, represented by line 0."""
    if "for" not in text and "while" not in text:
        return []
    if task == "py-sort-in-loop":
        if "append" not in text or "sort" not in text:
            return []
        numbers = []
        appended = defaultdict(set)
        lines = text.split("\n")
        for i, line in enumerate(lines, 1):
            stripped = line.lstrip(" \t")
            indent = len(line) - len(stripped)
            if appended and stripped.startswith(("for ", "if ", "def ", "class ", "try:", "with ", "else:", "while ")):
                # A shallower suite boundary separates any deeper direct statements.
                for depth in tuple(appended):
                    if depth > indent:
                        del appended[depth]
            if "append" not in line and "sort" not in line:
                continue
            if "append" in line:
                appended[indent].update(_POSSIBLE_APPEND.findall(line))
            if "sort" in line and appended.get(indent):
                if line.rstrip().endswith("sorted(") and i < len(lines):
                    line += lines[i]
                if any((name or arg) in appended[indent] for name, arg in _POSSIBLE_SORT.findall(line)):
                    numbers.append(i)
        return numbers
    if task == "py-deepcopy-in-loop":
        return [0] if "deepcopy" in text and _POSSIBLE_COPY_IMPORT.search(text) else []
    if task == "py-frame-concat-in-loop":
        if "numpy" not in text and "pandas" not in text:
            return []
        return [0] if ("concat" in text or "stack" in text) and _POSSIBLE_FRAME_IMPORT.search(text) else []
    if task == "py-window-count":
        if "sorted" not in text or "<" not in text:
            return []
        pattern = re.compile(r"\bsum\s*\(\s*1\s+for\b")
    elif task == "py-manual-counter":
        if "get" not in text:
            return []
        pattern = _POSSIBLE_INCREMENT
    else:
        if "+" not in text or not re.search(r"\+\s*\[", text):
            return []
        pattern = _POSSIBLE_CONCAT
    numbers = []
    line, previous = 1, 0
    for hit in pattern.finditer(text):
        line += text.count("\n", previous, hit.start())
        numbers.append(line)
        previous = hit.start()
    return numbers


def _candidate_functions(tree, lines):
    pending = [tree]
    while pending:
        node = pending.pop()
        if lines[0] and isinstance(node, ast.stmt):
            pos = bisect_left(lines, node.lineno)
            if pos == len(lines) or lines[pos] > node.end_lineno:
                continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node
        if not isinstance(node, ast.expr):
            pending.extend(ast.iter_child_nodes(node))


def _simple_assignment(node):
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        return node.targets[0], node.value
    if isinstance(node, ast.AnnAssign):
        return node.target, node.value
    return None, None


def _counter_receiver(target, value):
    """Match the same simple key and exact integer constants, including row['kind']."""
    if not (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)):
        return None
    key = target.slice
    if not (
        isinstance(key, ast.Name)
        or (isinstance(key, ast.Subscript) and isinstance(key.value, ast.Name) and isinstance(key.slice, ast.Constant))
    ):
        return None
    if not (isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add)):
        return None
    get, step = value.left, value.right
    if (
        isinstance(get, ast.Call)
        and not get.keywords
        and len(get.args) == 2
        and isinstance(get.func, ast.Attribute)
        and get.func.attr == "get"
        and isinstance(get.func.value, ast.Name)
        and get.func.value.id == target.value.id
        and ast.dump(get.args[0]) == ast.dump(key)
        and isinstance(get.args[1], ast.Constant)
        and type(get.args[1].value) is int
        and get.args[1].value == 0
        and isinstance(step, ast.Constant)
        and type(step.value) is int
        and step.value == 1
    ):
        return target.value.id
    return None


def _sort_pairs(nodes, shadowed):
    """Only direct statements in the same suite, in execution order."""
    for parent in nodes:
        for _, body in ast.iter_fields(parent):
            if not (isinstance(body, list) and body and isinstance(body[0], ast.stmt)):
                continue
            appended = {}
            for stmt in body:
                _, value = _simple_assignment(stmt)
                if isinstance(stmt, ast.Expr):
                    value = stmt.value
                if isinstance(value, ast.Subscript):
                    value = value.value  # sorted(items)[:k]
                if not isinstance(value, ast.Call):
                    continue
                op = value.func
                if isinstance(op, ast.Attribute) and isinstance(op.value, ast.Name):
                    name = op.value.id
                    if op.attr == "append":
                        appended[name] = op.lineno
                    elif op.attr == "sort" and name in appended:
                        yield stmt, value, name, appended.pop(name)
                elif (
                    isinstance(op, ast.Name)
                    and op.id == "sorted"
                    and "sorted" not in shadowed
                    and len(value.args) == 1
                    and isinstance(value.args[0], ast.Name)
                    and value.args[0].id in appended
                ):
                    name = value.args[0].id
                    yield stmt, value, name, appended.pop(name)


def _library_bindings(body):
    """Resolve unambiguous direct imports. Ignore third-party lookalikes."""
    bindings = {}
    for stmt in body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bindings[alias.asname or alias.name] = alias.name
        elif isinstance(stmt, ast.ImportFrom) and not stmt.level:
            for alias in stmt.names:
                bindings[alias.asname or alias.name] = f"{stmt.module}.{alias.name}"
    return bindings


def _library_call(call, imports):
    op = call.func
    if isinstance(op, ast.Name):
        return imports.get(op.id)
    if isinstance(op, ast.Attribute) and isinstance(op.value, ast.Name) and op.value.id in imports:
        return f"{imports[op.value.id]}.{op.attr}"
    return None


def _window_count(call, start, items):
    """Match one filtered generator, keeping the endpoints and both bindings explicit."""
    match call:
        case ast.Call(
            func=ast.Name(id="sum"),
            args=[
                ast.GeneratorExp(
                    elt=ast.Constant(value=unit),
                    generators=[
                        ast.comprehension(
                            target=ast.Name(id=event),
                            iter=ast.Name(id=source),
                            ifs=[
                                ast.Compare(
                                    left=ast.Name(id=lower),
                                    ops=[ast.LtE(), upper],
                                    comparators=[
                                        ast.Name(id=middle),
                                        ast.BinOp(left=ast.Name(id=anchor), op=ast.Add(), right=width),
                                    ],
                                )
                            ],
                            is_async=0,
                        )
                    ],
                )
            ],
            keywords=[],
        ):
            if (
                type(unit) is int
                and unit == 1
                and source == items
                and lower == anchor == start
                and middle == event
                and len({start, event, items}) == 3
                and isinstance(upper, (ast.Lt, ast.LtE))
            ):
                return width, isinstance(upper, ast.LtE)
    return None


def _window_count_sites(fn, shadowed, writes):
    """Require a local ascending collection used only for iteration, with stable bounds."""
    if {"sum", "sorted", "*", "enumerate"} & shadowed:
        return
    ordered = {}
    parameters = {arg.arg for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
    for loop in fn.body:
        dest, source = _simple_assignment(loop)
        if (
            isinstance(dest, ast.Name)
            and writes[dest.id] == 1
            and isinstance(source, ast.Call)
            and isinstance(source.func, ast.Name)
            and source.func.id == "sorted"
            and len(source.args) == 1
            and not source.keywords
        ):
            ordered[dest.id] = loop.lineno
        if not ordered or not isinstance(loop, ast.For):
            continue
        items, start = loop.iter, loop.target
        if (
            isinstance(items, ast.Call)
            and isinstance(items.func, ast.Name)
            and items.func.id == "enumerate"
            and len(items.args) == 1
            and not items.keywords
            and isinstance(start, (ast.List, ast.Tuple))
            and len(start.elts) == 2
        ):
            items, start = items.args[0], start.elts[1]
        if not (isinstance(items, ast.Name) and items.id in ordered and isinstance(start, ast.Name)):
            continue
        if any(isinstance(stmt, (ast.Break, ast.Return, ast.Raise)) for stmt in loop.body):
            continue
        for statement in loop.body:
            if isinstance(statement, ast.Continue):
                break
            _, call = _simple_assignment(statement)
            bounds = _window_count(call, start.id, items.id)
            if bounds is None:
                continue
            width, inclusive = bounds
            if isinstance(width, ast.Name):
                if width.id not in parameters or writes[width.id] != 1:
                    continue
            elif not isinstance(width, ast.Constant) or type(width.value) is not int:
                continue
            if any(_bound_name(n) == start.id for stmt in loop.body for n in ast.walk(stmt)):
                continue
            if not _iteration_only(fn, items.id):
                continue
            yield (
                call.lineno,
                dict(
                    line=loop.lineno,
                    receiver=items.id,
                    sorted_line=ordered[items.id],
                    column=call.col_offset + 1,
                    upper_inclusive=inclusive,
                    width=width.id if isinstance(width, ast.Name) else width.value,
                ),
            )


def _iteration_only(fn, name):
    """Decline on escapes, aliases and mutations of the local sorted list."""
    allowed = set()
    reads = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load):
            reads.add(node)
        if isinstance(node, (ast.For, ast.comprehension)):
            source = node.iter
            if (
                isinstance(source, ast.Call)
                and isinstance(source.func, ast.Name)
                and source.func.id == "enumerate"
                and len(source.args) == 1
            ):
                source = source.args[0]
            allowed.add(source)
    return reads <= allowed


def _repeated_sites(tree, task, lines):
    """Require a stable local collection and track the nearest repeating loop."""
    globals_ = _library_bindings(tree.body)
    global_writes = Counter(_bound_name(n) for n, _ in _loop_context(tree))
    global_writes.update(
        n.name for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    )
    frame_calls = {"pandas.concat", "numpy.concatenate", "numpy.vstack", "numpy.hstack"}
    direct = None
    if task == "py-window-count":
        # Nested functions can capture an enclosing override of sum or sorted.
        # Inspect only module functions and methods on module-level classes.
        direct = set(tree.body)
        for obj in tree.body:
            if isinstance(obj, ast.ClassDef):
                direct.update(obj.body)
    for fn in _candidate_functions(tree, lines):
        if direct is not None and fn not in direct:
            continue
        nodes = dict(_loop_context(fn))
        if not any(nodes.values()):
            continue
        writes = Counter(_bound_name(n) for n in nodes)
        args = (*fn.args.args, *fn.args.posonlyargs, *fn.args.kwonlyargs)
        writes.update(a.arg for a in (*args, fn.args.vararg, fn.args.kwarg) if a)
        # _loop_context skips nested scopes. Their definitions still bind a name.
        for parent in (fn, *nodes):
            writes.update(
                n.name
                for n in ast.iter_child_nodes(parent)
                if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            )
        shadowed = writes.keys() | global_writes.keys()
        if task == "py-window-count":
            yield from _window_count_sites(fn, shadowed, writes)
            continue
        imports = {k: v for k, v in globals_.items() if k not in writes and global_writes[k] == 1}
        imports.update({k: v for k, v in _library_bindings(fn.body).items() if writes[k] == 1})
        origins = {}
        for arg in args:
            ann = arg.annotation
            if isinstance(ann, ast.Subscript):
                ann = ann.value
            origins[arg.arg] = (ann.id if isinstance(ann, ast.Name) else "", arg.lineno)
        cleared = set()
        for node, loop in nodes.items():
            target, value = _simple_assignment(node)
            if isinstance(target, ast.Name) and value is not None:
                if isinstance(value, (ast.List, ast.ListComp)):
                    kind = "list"
                elif isinstance(value, (ast.Dict, ast.DictComp)):
                    kind = "dict"
                elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id not in shadowed:
                    kind = value.func.id
                else:
                    kind = ""
                if target.id not in origins or node.lineno < origins[target.id][1]:
                    origins[target.id] = (kind, node.lineno)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.attr == "clear":
                cleared.add((loop, node.value.id))
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.ctx, (ast.Store, ast.Del))
                and isinstance(node.value, ast.Name)
                and isinstance(node.slice, ast.Slice)
            ):
                cleared.add((loop, node.value.id))

        def persistent(name, loop, kind, expected):
            # One binding for in-place operations. Rebuilding an accumulator
            # has one additional write, the statement under review.
            origin, line = origins.get(name, ("", 0))
            return (
                loop is not None
                and 0 < line < loop.lineno
                and writes[name] == expected
                and (not kind or origin == kind)
                and (loop, name) not in cleared
            )

        if task == "py-sort-in-loop":
            for stmt, call, name, append_line in _sort_pairs(nodes, shadowed):
                loop = nodes[stmt]
                if persistent(name, loop, "list", 1):
                    yield call.lineno, dict(line=loop.lineno, receiver=name, append_line=append_line)
            continue

        for node, loop in nodes.items():
            if loop is None:
                continue
            if task == "py-deepcopy-in-loop":
                if isinstance(node, ast.Call) and node.args and _library_call(node, imports) == "copy.deepcopy":
                    yield node.lineno, dict(line=loop.lineno, receiver="copy.deepcopy")
                continue
            target, value = _simple_assignment(node)
            if task == "py-manual-counter":
                name = _counter_receiver(target, value)
                if name and persistent(name, loop, "dict", 1):
                    yield node.lineno, dict(line=loop.lineno, receiver=name)
            elif isinstance(target, ast.Name):
                name = target.id
                if task == "py-quadratic-list-concat":
                    if (
                        isinstance(value, ast.BinOp)
                        and isinstance(value.op, ast.Add)
                        and isinstance(value.left, ast.Name)
                        and value.left.id == name
                        and isinstance(value.right, ast.List)
                        and value.right.elts
                        and persistent(name, loop, "list", 2)
                    ):
                        yield node.lineno, dict(line=loop.lineno, receiver=name)
                elif (
                    isinstance(value, ast.Call)
                    and value.args
                    and isinstance(value.args[0], (ast.List, ast.Tuple))
                    and (operation := _library_call(value, imports)) in frame_calls
                    and persistent(name, loop, "", 2)
                    and len(value.args[0].elts) > 1
                    and any(isinstance(v, ast.Name) and v.id == name for v in value.args[0].elts)
                ):
                    yield value.lineno, dict(line=loop.lineno, receiver=name, operation=operation)


def _loop_sources(conn, report):
    """Verify bytes before the lexical gate. A changed file can also remove a trigger."""
    rows = _idiom_file_rows(conn, ("python",), _SCOPE_FILE_IDS, with_hash=True)
    if not rows:
        return
    root = _project_root_for_conn(conn)
    for file_id, path, digest in rows:
        report["files_selected"] += 1
        if not digest:
            report["missing_hashes"] += 1
            continue
        try:
            text = _read_source_text(os.path.join(root, path), expected_hash=digest) if path else None
        except SourceMismatch:
            report["stale_files"] += 1
            continue
        yield int(file_id), path, text


def _detect_loop_idiom(conn, *, task_id, detected_way, reason, fix):
    from roam.catalog.versions import detector_version

    report = dict(
        files_selected=0,
        candidates=0,
        files_checked=0,
        unreadable=0,
        unparsed=0,
        unbound_sites=0,
        missing_hashes=0,
        stale_files=0,
    )
    reports = _SCAN_REPORTS.get()
    if reports is not None:
        reports.setdefault("python_loop_scans", {})[task_id] = report
    findings = []
    version = detector_version(task_id)
    for file_id, path, text in _loop_sources(conn, report):
        if text is None:
            report["unreadable"] += 1
            continue
        lines = _possible_repeated_work(text, task_id)
        if not lines:
            report["files_checked"] += 1  # readable lexical negative
            continue
        report["candidates"] += 1
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            report["unparsed"] += 1
            continue
        report["files_checked"] += 1
        symbols = _FileSymbols(conn, file_id)
        for line, evidence in sorted(_repeated_sites(tree, task_id, lines), key=lambda hit: hit[0]):
            sym = symbols.enclosing(line)
            if sym is None:
                report["unbound_sites"] += 1
                continue
            finding = _idiom_finding(
                task_id=task_id,
                detected_way=detected_way,
                symbol_id=sym[0],
                symbol_name=sym[1],
                file_path=path,
                line_no=line,
                reason=reason.format(name=evidence["receiver"]),
                fix=fix,
                confidence="medium",
            )
            finding.update(review_only=True, evidence={"loop": evidence}, detector_version=version)
            findings.append(finding)
    return findings


def _prefix_count_form(call: ast.Call, subject: str, match: str) -> tuple[str, str] | None:
    """Match only the same input up to the start or end of the active match."""
    if not isinstance(call.func, ast.Attribute) or call.func.attr != "count" or call.keywords or not call.args:
        return None
    sep = call.args[0]
    if not isinstance(sep, ast.Constant) or sep.value not in ("\n", b"\n"):
        return None
    receiver = call.func.value
    if len(call.args) == 1 and isinstance(receiver, ast.Subscript) and isinstance(receiver.slice, ast.Slice):
        bounds = receiver.slice
        if bounds.step is not None or bounds.lower is not None:
            return None
        source, offset, form = receiver.value, bounds.upper, "slice"
    elif len(call.args) == 3 and isinstance(call.args[1], ast.Constant) and call.args[1].value == 0:
        source, offset, form = receiver, call.args[2], "range"
    else:
        return None
    if (
        isinstance(source, ast.Name)
        and source.id == subject
        and isinstance(offset, ast.Call)
        and not offset.args
        and not offset.keywords
        and isinstance(offset.func, ast.Attribute)
        and offset.func.attr in {"start", "end"}
        and isinstance(offset.func.value, ast.Name)
        and offset.func.value.id == match
    ):
        return form, offset.func.attr
    return None


def _prefix_sites(tree: ast.Module):
    """Find monotone regex passes, including a generator inside extend()."""
    comprehensions = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
    scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, *comprehensions)
    for node in ast.walk(tree):
        if isinstance(node, ast.For):
            loop = node
            pending = list(node.body)
        elif isinstance(node, comprehensions) and len(node.generators) == 1:
            loop = node.generators[0]
            pending = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
            pending.extend(loop.ifs)
        else:
            continue
        it = loop.iter
        if not (
            isinstance(loop.target, ast.Name)
            and isinstance(it, ast.Call)
            and isinstance(it.func, ast.Attribute)
            and it.func.attr == "finditer"
            and isinstance(it.func.value, ast.Name)
        ):
            continue
        # re.finditer(pattern, text) vs compiled_pattern.finditer(text).
        arg = 1 if it.func.value.id == "re" else 0
        if len(it.args) <= arg or not isinstance(it.args[arg], ast.Name):
            continue
        subject, match = it.args[arg].id, loop.target.id
        if subject == match:
            continue
        candidates = []
        while pending:
            part = pending.pop()
            if isinstance(part, scopes):
                continue
            if isinstance(part, ast.Name) and part.id in (subject, match) and not isinstance(part.ctx, ast.Load):
                break
            if isinstance(part, ast.Call) and (details := _prefix_count_form(part, subject, match)):
                candidates.append((part.lineno, subject, match, *details))
            pending.extend(ast.iter_child_nodes(part))
        else:
            yield from candidates


def detect_window_count(conn: sqlite3.Connection) -> list[dict]:
    """Review repeated full scans of an ordered event series for each window start."""
    return _detect_loop_idiom(
        conn,
        task_id="py-window-count",
        detected_way="window-rescan",
        reason="A full count of {name} for every start can require quadratic work after sorting.",
        fix="Compare moving boundaries on stable numeric values. Preserve duplicate starts and the upper endpoint.",
    )


def detect_prefix_recount(conn: sqlite3.Connection) -> list[dict]:
    """Review line lookups that rescan a growing prefix for every regex match."""
    from roam.catalog.versions import detector_version

    findings = []
    for file_id, path, text in _python_sources(conn):
        if not text or "finditer" not in text or "count" not in text:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            continue
        symbols = _FileSymbols(conn, file_id)
        for line, subject, match, form, offset in _prefix_sites(tree):
            sym = symbols.enclosing(line)
            if sym is None:
                continue
            finding = _idiom_finding(
                task_id="py-prefix-recount",
                detected_way="count-from-zero",
                symbol_id=sym[0],
                symbol_name=sym[1],
                file_path=path,
                line_no=line,
                reason=f"Recounts newlines from the start of {subject} to {match}.{offset}() in a finditer pass.",
                confidence="medium",
                fix=f"Count from the previous {offset} to this {offset}. Check multiline matches, CRLF and a second pass.",
            )
            finding.update(
                review_only=True,
                detector_version=detector_version(finding["task_id"]),
                tip=(
                    f"For ordered matches in unchanged {subject}, reset a running line count and cursor per pass. "
                    "Compare sparse and dense inputs before changing the implementation."
                ),
                evidence={
                    "prefix_scan": {"subject": subject, "match": match, "form": form, "offset": offset},
                    "matched_patterns": [f"{subject}.count from zero to {match}.{offset}()"],
                },
            )
            findings.append(finding)
    return findings


def detect_manual_counter_in_loop(conn: sqlite3.Connection) -> list[dict]:
    """Review unit increments on one dictionary and key."""
    return _detect_loop_idiom(
        conn,
        task_id="py-manual-counter",
        detected_way="dict-get-increment",
        reason="{name} counts keys one at a time with get(key, 0) + 1 in a loop.",
        fix="Compare Counter.update for the same keys. Check seed counts, missing keys and the required return type.",
    )


def detect_list_reassign_concat_in_loop(conn: sqlite3.Connection) -> list[dict]:
    """Review local lists copied by self-concatenation."""
    return _detect_loop_idiom(
        conn,
        task_id="py-quadratic-list-concat",
        detected_way="list-reassign-concat",
        reason="Rebuilding {name} with + copies the list on each update. Growing lists can cost quadratic time.",
        fix="Compare append or extend for private lists. Check aliases and retained snapshots before mutating in place.",
    )


def detect_append_then_sort_in_loop(conn: sqlite3.Connection) -> list[dict]:
    """Review an append and sort of the same persistent list in one loop suite."""
    return _detect_loop_idiom(
        conn,
        task_id="py-sort-in-loop",
        detected_way="append-then-sort",
        reason="{name} is appended to and sorted in the same loop. Check whether each step needs the ordered list.",
        fix="Compare a single final sort if intermediate order is unused. Preserve tie order, key calls and mutation.",
    )


def _suite_children(node: ast.AST):
    """Only suites can contain another try or loop statement. Follow AST field order."""
    for field in ("body", "handlers", "orelse", "finalbody", "cases"):
        children = getattr(node, field, None)
        if isinstance(children, list):
            yield from children


def _loop_context(fn, *, statements_only=False):
    """Pair each node with its nearest repeating loop. Iterables and else use the outer scope."""
    pending = [(node, None) for node in fn.body]
    while pending:
        node, repeated = pending.pop()
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        yield node, repeated
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            once = [node.target, node.iter] if not statements_only and isinstance(node, (ast.For, ast.AsyncFor)) else []
            pending.extend((child, repeated) for child in [*once, *node.orelse])
            pending.extend((child, node) for child in node.body)
            if not statements_only and isinstance(node, ast.While):
                pending.append((node.test, node))
        else:
            children = _suite_children(node) if statements_only else ast.iter_child_nodes(node)
            pending.extend((child, repeated) for child in children)


def _queue_sites(tree):
    """Recognize local lists and one hop to a same-module or same-class list factory."""

    def literal(expr):
        if isinstance(expr, (ast.List, ast.ListComp)):
            return "local_list"
        if isinstance(expr, ast.Dict) and expr.values and all(isinstance(v, ast.List) for v in expr.values):
            return "list_bucket"
        return None

    def functions():
        for owner in [tree, *(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef))]:
            for fn in owner.body:
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield owner, fn

    factories = {}
    shadowed = {
        stmt.name for stmt in tree.body if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    }
    scopes = []
    for owner, fn in functions():
        nodes = [node for node, _ in _loop_context(fn)]
        writes = {}
        changed_buckets = set()
        for node in nodes:
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                writes[node.id] = writes.get(node.id, 0) + 1
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and isinstance(node.value, ast.Name):
                changed_buckets.add(node.value.id)
        values = {}
        for node in nodes:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                if isinstance(target, ast.Name) and writes[target.id] == 1 and node.value is not None:
                    if target.id not in changed_buckets or literal(node.value) != "list_bucket":
                        values[target.id] = node.value
        returns = [n.value for n in nodes if isinstance(n, ast.Return)]
        kinds = {literal(values.get(v.id)) if isinstance(v, ast.Name) else literal(v) for v in returns}
        if isinstance(fn, ast.FunctionDef) and len(kinds) == 1:
            factories[owner, fn.name] = kinds.pop()
        if any(isinstance(n, ast.Attribute) and n.attr == "pop" for n in nodes):
            scopes.append((owner, fn, values, writes, changed_buckets))

    for owner, fn, values, writes, changed_buckets in scopes:
        origins = {}
        args = {a.arg: a.annotation for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
        for name, ann in args.items():
            base = ann.value if isinstance(ann, ast.Subscript) else ann
            if isinstance(base, ast.Name) and base.id in {"list", "List"} and name not in writes:
                origins[name] = "list_parameter"
        for name, expr in values.items():
            kind = literal(expr)
            if isinstance(expr, ast.Call):
                f = expr.func
                if isinstance(f, ast.Name) and f.id not in writes and f.id not in args:
                    if f.id in {"list", "sorted"} and f.id not in shadowed:
                        kind = "local_list"
                    elif factories.get((tree, f.id)):
                        kind = factories[tree, f.id]
                elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "self":
                    kind = factories.get((owner, f.attr))
                if kind == "local_list" and not (isinstance(f, ast.Name) and f.id in {"list", "sorted"}):
                    kind = "returned_list"
            if kind and not (kind == "list_bucket" and name in changed_buckets):
                origins[name] = kind
        calls = [
            (n, loop)
            for n, loop in _loop_context(fn)
            if loop is not None and isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        ]
        growing = {(loop, ast.dump(n.func.value)) for n, loop in calls if n.func.attr in {"append", "extend", "insert"}}
        for call, loop in calls:
            if call.func.attr != "pop" or len(call.args) != 1 or call.keywords:
                continue
            arg = call.args[0]
            if not isinstance(arg, ast.Constant) or type(arg.value) is not int or arg.value != 0:
                continue
            receiver = call.func.value
            base = receiver.value if isinstance(receiver, ast.Subscript) else receiver
            if not isinstance(base, ast.Name) or base.id not in origins:
                continue
            kind = origins[base.id]
            if (kind == "list_bucket") != isinstance(receiver, ast.Subscript):
                continue
            if base.id in values and values[base.id].lineno > call.lineno:
                continue
            target = ast.dump(receiver)
            evidence = {
                "receiver": ast.unparse(receiver),
                "origin": kind,
                "growth_observed": (loop, target) in growing,
            }
            if isinstance(loop, ast.While) and any(
                isinstance(n, ast.Subscript)
                and isinstance(n.slice, ast.Constant)
                and n.slice.value == 0
                and ast.dump(n.value) == target
                for n in ast.walk(loop.test)
            ):
                evidence["inspects_front"] = True
            yield call.lineno, evidence


def _bound_name(node):
    if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
        return node.id
    if isinstance(node, ast.arg):
        return node.arg
    if isinstance(node, ast.alias):
        return node.asname or node.name.split(".")[0]
    if isinstance(
        node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)
    ):
        return node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest
    return None


def _operation_origins(fn, nodes, shadowed, factories):
    """Single bindings only. An annotation is review evidence, never runtime proof."""
    writes = Counter(_bound_name(n) for n in ast.walk(fn))
    origins = {}
    for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
        ann = arg.annotation
        if isinstance(ann, ast.Subscript):
            ann = ann.value
        if isinstance(ann, ast.Name) and ann.id in {"str", "set"} and ann.id not in shadowed:
            origins[arg.arg] = (ann.id, "parameter", 0)
    for stmt in nodes:
        if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
            continue
        name, value = stmt.targets[0].id, stmt.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            origins[name] = ("str", "literal", stmt.lineno)
        elif isinstance(value, (ast.Set, ast.SetComp)):
            origins[name] = ("set", "display", stmt.lineno)
        elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in factories:
            origins[name] = ("set", "set_factory", stmt.lineno)
        elif (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "set"
            and "set" not in shadowed
            and len(value.args) <= 1
            and not value.keywords
        ):
            origins[name] = ("set", "constructor", stmt.lineno)
    return {name: origin for name, origin in origins.items() if writes[name] == 1}


def _set_size_operands(expr, operator):
    if not (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "len"
        and len(expr.args) == 1
        and not expr.keywords
    ):
        return None
    pair = expr.args[0]
    if (
        isinstance(pair, ast.BinOp)
        and isinstance(pair.op, operator)
        and isinstance(pair.left, ast.Name)
        and isinstance(pair.right, ast.Name)
        and pair.left.id != pair.right.id
    ):
        return pair.left.id, pair.right.id
    return None


def _set_size_pairs(fn, nodes, shadowed):
    """Only adjacent assignments in one block or the two sides of one ratio."""
    for node in [fn, *nodes]:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            denom = node.right
            if (
                isinstance(denom, ast.Call)
                and isinstance(denom.func, ast.Name)
                and denom.func.id == "max"
                and "max" not in shadowed
                and len(denom.args) == 2
                and not denom.keywords
                and isinstance(denom.args[1], ast.Constant)
                and denom.args[1].value == 1
            ):
                denom = denom.args[0]
            yield node.left, denom, None
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            for first, second in zip(block, block[1:]):
                if (
                    isinstance(first, ast.Assign)
                    and isinstance(second, ast.Assign)
                    and len(first.targets) == 1
                    and isinstance(first.targets[0], ast.Name)
                ):
                    yield first.value, second.value, first.targets[0].id


def _first_field_name(expr):
    if not (
        isinstance(expr, ast.Subscript)
        and isinstance(expr.ctx, ast.Load)
        and isinstance(expr.slice, ast.Constant)
        and type(expr.slice.value) is int
        and expr.slice.value == 0
    ):
        return None
    call = expr.value
    if (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "split"
        and isinstance(call.func.value, ast.Name)
        and len(call.args) == 1
        and not call.keywords
        and isinstance(call.args[0], ast.Constant)
        and isinstance(call.args[0].value, str)
        and call.args[0].value
    ):
        return call.func.value.id
    return None


def _separator_digest(literal: bytes) -> str:
    """Track separator changes without retaining literal text. This is not a privacy boundary."""
    return hashlib.sha256(literal).hexdigest()


def _collection_input(value):
    """Recognize the direct collection that bounds the outer traversal."""
    if isinstance(value, ast.Call) and value.args:
        value = value.args[0]
    if isinstance(value, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        value = value.generators[0].iter
    if (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr in {"keys", "items", "values"}
    ):
        value = value.func.value
    return value.id if isinstance(value, ast.Name) else None


def _work_gate(suite, assignment, first, last):
    """Find a simple decision that dominates every observed read in this suite."""
    for gate in suite:
        if (gate.lineno, gate.col_offset) > first:
            break
        if gate.lineno <= assignment.end_lineno:
            continue
        if isinstance(gate, ast.If):
            condition = gate.test
            if (condition.end_lineno, condition.end_col_offset) <= first and last < (
                gate.body[-1].end_lineno,
                gate.body[-1].end_col_offset,
            ):
                kind = "branch_only"
            elif (
                (gate.end_lineno, gate.end_col_offset) <= first
                and not gate.orelse
                and len(gate.body) == 1
                and isinstance(gate.body[0], ast.Return)
            ):
                kind = "early_exit"
            else:
                continue
            needs_true = kind == "branch_only"
        elif isinstance(gate, (ast.Assign, ast.Return)) and isinstance(gate.value, ast.BoolOp):
            rhs = gate.value.values[1]
            if last >= (gate.value.end_lineno, gate.value.end_col_offset) or first < (rhs.lineno, rhs.col_offset):
                continue
            condition = gate.value.values[0]
            needs_true = isinstance(gate.value.op, ast.And)
            kind = "short_circuit"
        else:
            continue
        if isinstance(condition, ast.UnaryOp) and isinstance(condition.op, ast.Not):
            condition = condition.operand
            needs_true = not needs_true
        if isinstance(condition, ast.Name) and condition.id != assignment.targets[0].id:
            return gate, condition, kind, needs_true
    return None


def branch_only_work(tree: ast.Module, callee: str | None = None):
    """Eager local assignments with visible reads gated by a branch or early return.

    Account for the whole function, including references in closures and
    rebinding. A candidate is a reason to compare both outcomes, never a
    license to reorder a call. A requested spelling adds no purity evidence.
    """
    eager = {"sorted", "list", "tuple", "dict", "set", "frozenset", "sum", "min", "max"}
    eager.difference_update(_bound_name(n) for n in tree.body)
    eager.difference_update(
        _bound_name(x) for n in tree.body for x in ast.iter_child_nodes(n) if isinstance(x, (ast.Name, ast.alias))
    )
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        reads = defaultdict(list)
        writes = defaultdict(list)
        blocked = set()
        parents = {}
        assignments = []
        todo = [fn]
        while todo:
            node = todo.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)) and node is not fn:
                # A deferred read could run after the apparent last use.
                blocked.update(n.id for n in ast.walk(node) if isinstance(n, ast.Name))
                blocked.add(getattr(node, "name", None))
                continue
            if isinstance(node, ast.Name):
                (reads if isinstance(node.ctx, ast.Load) else writes)[node.id].append(node)
            elif (binding := _bound_name(node)) is not None:
                blocked.add(binding)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                blocked.update(node.names)
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                assignments.append(node)
            for child in ast.iter_child_nodes(node):
                parents[child] = node
                todo.append(child)

        for assignment in assignments:
            value = assignment.value
            name = assignment.targets[0].id
            uses = reads[name]
            if name in blocked or len(writes[name]) != 1 or not uses:
                continue
            if not callee and isinstance(value, (ast.ListComp, ast.SetComp, ast.DictComp)):
                basis = "eager_comprehension"
            elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
                op = value.func.id
                if callee:
                    if op != callee:
                        continue
                    basis = "requested_call"
                elif op in eager and op not in blocked and op not in writes and value.args:
                    # Multi-argument min/max and fixed literal containers give
                    # little evidence of a data-dependent traversal.
                    if op in {"min", "max"} and len(value.args) != 1:
                        continue
                    if isinstance(value.args[0], (ast.List, ast.Dict, ast.Tuple, ast.Set, ast.Constant)):
                        continue
                    basis = op
                else:
                    continue
            else:
                continue
            # Keep reads inside the same suite. In particular a read in
            # finally or after a loop can defeat an apparent branch guard.
            owner = parents[assignment]
            suite = next((b for _, b in ast.iter_fields(owner) if isinstance(b, list) and assignment in b), ())
            if not suite or any(n.lineno <= assignment.end_lineno or n.lineno > suite[-1].end_lineno for n in uses):
                continue
            positions = [(n.lineno, n.col_offset) for n in uses]
            first = min(positions)
            decision = _work_gate(suite, assignment, first, max(positions))
            if not decision:
                continue
            gate, test, kind, rejects_empty = decision
            # A rejected empty collection has no items to traverse.
            if not callee and rejects_empty and test.id == _collection_input(value):
                continue
            inputs = {n.id for n in ast.walk(value) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
            # A comprehension target belongs to its own scope. The outer
            # iterable can still use the same spelling, as in [x for x in x].
            for clause in ast.walk(value):
                if isinstance(clause, ast.comprehension):
                    outer = {n.id for n in ast.walk(clause.iter) if isinstance(n, ast.Name)}
                    inputs.difference_update(
                        n.id for n in ast.walk(clause.target) if isinstance(n, ast.Name) and n.id not in outer
                    )
            rebound = {
                n.lineno
                for key in inputs
                for n in writes.get(key, ())
                if assignment.end_lineno < n.lineno and (n.lineno, n.col_offset) < first
            }
            yield {
                "kind": kind,
                "input_rebound_lines": sorted(rebound),
                "value": name,
                "basis": basis,
                "work_lines": [value.lineno],
                "assignment_line": assignment.lineno,
                "gate_line": gate.lineno,
                "gate_defined_later": any(
                    assignment.end_lineno < n.lineno and (n.lineno, n.col_offset) < (gate.lineno, gate.col_offset)
                    for n in writes.get(test.id, ())
                ),
                "consumer_lines": sorted({n.lineno for n in uses}),
                "check": "Compare both paths, including exceptions, mutations and iterator consumption before moving work.",
            }


def partial_result_sites(tree: ast.Module):
    """Return exact count/first-field consumers, leaving ambiguous bindings alone."""
    shadowed = Counter(_bound_name(n) for n in ast.walk(tree))
    # A single direct return, no decorators, other definitions, imports or rebindings.
    factories = set()
    for func in tree.body:
        if isinstance(func, ast.FunctionDef) and not func.decorator_list and shadowed[func.name] == 1:
            body = func.body[1:] if ast.get_docstring(func) is not None else func.body
            if len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, (ast.Set, ast.SetComp)):
                factories.add(func.name)
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        nodes = [node for node, _ in _loop_context(fn)]
        if not any(isinstance(n, ast.BitOr) or (isinstance(n, ast.Attribute) and n.attr == "split") for n in nodes):
            continue
        origins = _operation_origins(fn, nodes, shadowed, factories)
        for node in nodes:
            name = _first_field_name(node)
            if name in origins and origins[name][0] == "str" and origins[name][2] < node.lineno:
                yield (
                    node.lineno,
                    node.col_offset + 1,
                    {
                        "kind": "first_field",
                        "receiver": name,
                        "basis": origins[name][1],
                        "separator_digest": _separator_digest(
                            node.value.args[0].value.encode("utf-8", "surrogatepass")
                        ),
                    },
                )
        if "len" in shadowed:
            continue
        for left, right, count in _set_size_pairs(fn, nodes, shadowed):
            names = _set_size_operands(left, ast.BitAnd)
            if not names or count in names or names != _set_size_operands(right, ast.BitOr):
                continue
            if all(n in origins and origins[n][0] == "set" and origins[n][2] < left.lineno for n in names):
                yield (
                    right.lineno,
                    right.col_offset + 1,
                    {
                        "kind": "union_size",
                        "operands": list(names),
                        "intersection": count,
                        "basis": [origins[n][1] for n in names],
                    },
                )


def _lookup_reference(expr):
    """Return a simple name and optional single field. Avoid guessing computed keys."""
    if isinstance(expr, ast.Name):
        return expr.id, None
    if isinstance(expr, (ast.Attribute, ast.Subscript)) and isinstance(expr.value, ast.Name):
        if isinstance(expr, ast.Attribute):
            return expr.value.id, expr.attr
        if isinstance(expr.slice, ast.Constant) and isinstance(expr.slice.value, str):
            return expr.value.id, expr.slice.value
    return None, None


def _first_match_key(gen, outer):
    if len(gen.generators) != 1:
        return None
    inner = gen.generators[0]
    if inner.is_async or not isinstance(inner.iter, ast.Name) or not isinstance(inner.target, ast.Name):
        return None
    item = inner.target.id
    if item in outer or _lookup_reference(gen.elt)[0] != item or len(inner.ifs) != 1:
        return None
    test = inner.ifs[0]
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq):
        return None
    left, right = _lookup_reference(test.left), _lookup_reference(test.comparators[0])
    if right[0] == item:
        left, right = right, left
    if left[0] == item and left[1] and right[0] in outer:
        return inner.iter.id, left[1]
    return None


def first_match_lookups(tree: ast.Module) -> Iterator[tuple[int, int, str, str, str]]:
    """Locate repeated next(row for row in rows if row.key == outer_key) scans.

    Require a simple named collection used only as a scan input in the repeated
    region. This is a local syntax check, not an alias or iterator purity proof.
    """
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "next"
        and len(n.args) in (1, 2)
        and isinstance(n.args[0], ast.GeneratorExp)
        and not n.keywords
    ]
    if not calls:
        return
    scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
    comprehensions = (ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp)
    boundaries = (*scopes, *comprehensions, ast.For, ast.While, ast.AsyncFor)
    scan_inputs = {call.args[0].generators[0].iter for call in calls}
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    shadowed = set()
    for node in parents:
        if _bound_name(node) in ("next", "*"):
            owner = parents[node]
            while owner is not tree and not isinstance(owner, scopes):
                owner = parents[owner]
            shadowed.add(owner)

    for call in sorted(calls, key=lambda n: (n.lineno, n.col_offset)):
        child, region = call, parents[call]
        while region is not tree and not isinstance(region, boundaries):
            child, region = region, parents[region]
        if isinstance(region, ast.For) and child in region.body:
            target = region.target
        elif isinstance(region, comprehensions) and len(region.generators) == 1 and child is not region.generators[0]:
            target = region.generators[0].target
        else:
            continue
        scope = region
        while scope is not tree and scope not in shadowed:
            scope = parents[scope]
        if scope in shadowed:
            continue
        bindings = {n for n in ast.walk(target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        outer = {n.id for n in bindings}
        key = _first_match_key(call.args[0], outer)
        if not key:
            continue
        receiver, field = key
        protected = outer | {receiver}
        for node in ast.walk(region):
            if isinstance(node, (ast.Return, ast.Break, ast.Raise)):
                break
            if node not in bindings and _bound_name(node) in protected:
                break
            if isinstance(node, ast.Name) and node.id == receiver and node not in scan_inputs:
                break
        else:
            missing = "default" if len(call.args) == 2 else "raises"
            yield call.lineno, call.col_offset + 1, receiver, field, missing


def _ranked_return(fn: ast.FunctionDef) -> bool:
    """Evidence of a sorted return on at least one path, not a cost model."""
    if any(_bound_name(n) == "sorted" for n in ast.walk(fn)):
        return False
    result = False
    for node, _ in _loop_context(fn):
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            return False
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Call):
            callee = node.value.func
            if isinstance(callee, ast.Name) and callee.id == "sorted" and node.value.args:
                result = True
    return result


def _result_read(call, parents, names):
    """Classify a direct subscript or one local binding with no other data users."""
    parent = parents.get(call)
    read = call
    guard = None
    if isinstance(parent, ast.Assign) and len(parent.targets) == 1 and isinstance(parent.targets[0], ast.Name):
        name = parent.targets[0].id
        uses = [n for n in names[name] if n is not parent.targets[0]]
        if not 1 <= len(uses) <= 2 or any(not isinstance(n.ctx, ast.Load) for n in uses):
            return "other", None
        subs = [n for n in uses if isinstance(parents.get(n), ast.Subscript) and parents[n].value is n]
        if len(subs) != 1 or subs[0].lineno <= call.lineno:
            return "other", None
        read = subs[0]
        # A matching name inside a nested scope may belong to a different variable.
        # Accept only a following read in the very same list of statements.
        block = parents[parent]
        stmt = read
        while not isinstance(stmt, ast.stmt):
            stmt = parents[stmt]
            if isinstance(stmt, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                return "other", None
        if not isinstance(stmt, (ast.Return, ast.Assign, ast.AnnAssign)):
            return "other", None
        body = next((v for _, v in ast.iter_fields(block) if isinstance(v, list) and parent in v), [])
        if not body:
            return "other", None
        after = body.index(parent) + 1
        if stmt not in body[after : after + 2]:
            return "other", None
        if len(uses) == 2:
            guard = next(n for n in uses if n is not read)
        if stmt is not body[after] and (guard is None or parents.get(parents[guard]) is not body[after]):
            return "other", None
    sub = parents.get(read)
    if not isinstance(sub, ast.Subscript) or sub.value is not read or not isinstance(sub.ctx, ast.Load):
        return "other", None
    arg = sub.slice
    if isinstance(arg, ast.Slice) and arg.lower is None and arg.step is None and arg.upper is not None:
        return "prefix", None
    if not isinstance(arg, ast.Constant) or type(arg.value) is not int or arg.value != 0:
        return "other", None
    if guard is None:
        return "first", "unguarded"
    test = parents.get(guard)
    if isinstance(test, ast.IfExp) and test.test is guard and test.body is sub:
        return "first", "guarded"
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        branch = parents.get(test)
        if (
            isinstance(branch, ast.If)
            and branch.test is test
            and len(branch.body) == 1
            and isinstance(branch.body[0], (ast.Return, ast.Continue, ast.Raise))
            and branch.end_lineno < sub.lineno
            and branch.lineno > call.lineno
            and parents.get(branch) is parents.get(parent)
        ):
            return "first", "guarded"
    return "other", None


def _module_bindings(tree, path, by_module):
    """Resolve simple imports within the selected files. Discard ambiguous or rebound names."""
    bindings = defaultdict(set)
    blocked = set()
    pending = list(tree.body)
    while pending:
        stmt = pending.pop()
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings[stmt.name].add(stmt)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                name = _bound_name(alias)
                target = None
                if isinstance(stmt, ast.Import) or (stmt.level == 1 and stmt.module is None):
                    if "." not in alias.name:
                        target = (str(PurePosixPath(path).with_name(alias.name + ".py")), None)
                elif stmt.module and stmt.level == 0:
                    paths = by_module.get(stmt.module, ())
                    if len(paths) == 1:
                        target = (next(iter(paths)), alias.name)
                elif stmt.level == 1 and stmt.module and "." not in stmt.module:
                    target = (str(PurePosixPath(path).with_name(stmt.module + ".py")), alias.name)
                if target is None:
                    blocked.add(name)
                else:
                    bindings[name].add(target)
        else:
            name = _bound_name(stmt)
            if name:
                blocked.add(name)
            pending.extend(ast.iter_child_nodes(stmt))
    shadowed = blocked | bindings.keys()
    local = set()
    imports = {}
    if "*" not in shadowed:
        for name, choices in bindings.items():
            if name in blocked or len(choices) != 1:
                continue
            (target,) = choices
            if isinstance(target, tuple):
                imports[name] = target
            elif isinstance(target, ast.FunctionDef) and not target.decorator_list and "sorted" not in shadowed:
                if _ranked_return(target):
                    local.add(name)
    return local, imports


def _result_calls(fn, path, imports, local):
    # Include nested reads when checking a value cannot escape through a closure.
    parents = {child: node for node in ast.walk(fn) for child in ast.iter_child_nodes(node)}
    names = defaultdict(list)
    bound = {_bound_name(n) for n in parents}
    for node in parents:
        if isinstance(node, ast.Name):
            names[node.id].append(node)
    for call, _ in _loop_context(fn):
        if not isinstance(call, ast.Call):
            continue
        target = call.func
        if isinstance(target, ast.Name) and target.id not in bound:
            if target.id in local:
                key, link = (path, target.id), "local_name"
            elif target.id in imports and imports[target.id][1]:
                key, link = imports[target.id], "direct_import"
            else:
                continue
        elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
            base = target.value.id
            if base not in imports or base in bound or imports[base][1] is not None:
                continue
            key, link = (imports[base][0], target.attr), "sibling_import"
        else:
            continue
        usage, empty = _result_read(call, parents, names)
        yield key, call.lineno, usage, empty, call.col_offset + 1, link


def detect_first_result(conn: sqlite3.Connection) -> list[dict]:
    """Compare callers of Python helpers with a sorted return. Explicit scans only."""
    from roam.catalog.detectors import _is_test_path
    from roam.catalog.versions import detector_version

    files = [(fid, path) for fid, path in _python_files(conn) if not _is_test_path(path)]
    report = {"files_selected": len(files), "files_checked": 0, "unreadable": 0, "unparsed": 0}
    reports = _SCAN_REPORTS.get()
    if reports is not None:
        reports["result_use_scan"] = report
    producers = {}
    calls = defaultdict(list)
    paths = {path for _, path in files}
    by_module = defaultdict(set)
    for path in paths:
        parts = PurePosixPath(path).with_suffix("").parts
        for i in range(len(parts)):
            by_module[".".join(parts[i:])].add(path)
    for fid, path in files:
        text = _file_text(conn, fid)
        if text is None:
            report["unreadable"] += 1
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            report["unparsed"] += 1
            continue
        report["files_checked"] += 1
        local, imports = _module_bindings(tree, path, by_module)
        imports = {alias: key for alias, key in imports.items() if key[0] in paths}
        if not local and not imports:
            continue
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
        symbols = {(name, start): sid for sid, start, _, name in _line_to_symbol(conn, fid)}
        for fn in functions:
            sid = symbols.get((fn.name, fn.lineno))
            if sid is None and fn.decorator_list:
                # The indexed range can begin at the first decorator, before the def.
                sid = symbols.get((fn.name, fn.decorator_list[0].lineno))
            if sid is None:
                continue
            if fn.name in local:
                producers[path, fn.name] = (sid, fn.lineno)
            for key, line, usage, empty, column, link in _result_calls(fn, path, imports, local):
                calls[key].append((sid, path, fn.name, line, usage, empty, column, link))

    findings = []
    for key, (producer_id, start) in producers.items():
        sites = calls.get(key, [])
        uses = Counter(site[4] for site in sites)
        if not uses["first"]:
            continue
        placeholders = ",".join("?" for _ in CALL_EDGE_KINDS)
        edges = set(
            (src, line)
            for src, line in conn.execute(
                f"SELECT source_id, line FROM edges WHERE target_id=? AND kind IN ({placeholders})",
                (producer_id, *CALL_EDGE_KINDS),
            )
        )
        producer = f"{key[0]}:{start}"
        alternatives = [(use != "prefix", p, ln) for _, p, _, ln, use, *_ in sites if use != "first"]
        other = None
        if alternatives:
            _, p, ln = min(alternatives)
            other = f"{p}:{ln}"
        for sid, path, name, line, use, empty, column, source_link in sites:
            if use != "first":
                continue
            indexed = (sid, line) in edges
            detail = {
                "producer": producer,
                "name": key[1],
                "link": "indexed_call" if indexed else source_link,
                "column": column,
                "empty": empty,
                "observed_uses": dict(uses),
                "other_example": other,
            }
            tip = f"Inspect {key[1]} at {producer}. Compare a first-only path for this caller."
            tip += " Check the empty branch." if empty == "guarded" else " Check IndexError on an empty list."
            if not indexed:
                tip += " Confirm the source-only binding."
            if other:
                tip += f" Check the separate use at {other} before changing the helper."
            finding = _idiom_finding(
                task_id="py-first-result",
                detected_way="ranked-sequence",
                symbol_id=sid,
                symbol_name=name,
                file_path=path,
                line_no=line,
                reason=f"{name} reads item zero from {key[1]}, which returns sorted data on at least one path.",
                confidence="medium" if indexed else "low",
                fix="Check empty input, equal keys and a later failing key. Compare item identity, effects and work.",
            )
            finding.update(
                review_only=True,
                suggested_way="",
                detector_version=detector_version(finding["task_id"]),
                tip=tip,
                evidence={"result_use": detail, "matched_patterns": ["sorted return", "first item read"]},
            )
            findings.append(finding)
    return findings


# Avoid parsing every file containing a word like "populate" or a dict.pop(key).
# Retain spaced, parenthesized, line-continued and commented spellings. Only
# the AST establishes the receiver, argument and loop context.
_POSSIBLE_POP_ZERO = re.compile(r"\bpop(?:[\s()\\]|#[^\n]*)+0")


def detect_pop0_in_loop(conn: sqlite3.Connection) -> list[dict]:
    """Review list front removals using receiver and loop evidence rather than the spelling of pop alone."""
    from roam.catalog.versions import detector_version

    findings = []
    for file_id, path, text in _python_sources(conn):
        if not text or "pop" not in text or not _POSSIBLE_POP_ZERO.search(text):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            continue
        symbols = _FileSymbols(conn, file_id)
        for line, queue in sorted(_queue_sites(tree), key=lambda hit: hit[0]):
            sym = symbols.enclosing(line)
            if sym is None:
                continue
            tip = "For a growing FIFO, compare deque.popleft(). Check aliases, indexing and the required result type."
            if queue.get("inspects_front"):
                tip = "The loop tests the first item. Preserve that boundary. For trimming, compare a start index and a slice."
            elif not queue["growth_observed"]:
                tip = "Only for a private batch drained in full, compare reversing once then pop(). Preserve tie order."
            finding = _idiom_finding(
                task_id="py-pop0-queue",
                detected_way="list-as-queue",
                symbol_id=sym[0],
                symbol_name=sym[1],
                file_path=path,
                line_no=line,
                reason=f"{queue['receiver']}.pop(0) in a loop can shift every remaining list element.",
                confidence="medium",
                fix="Compare output order, equal-priority items and caller-visible mutation. Measure queue lengths.",
            )
            finding.update(
                review_only=True, evidence={"queue": queue}, tip=tip, detector_version=detector_version("py-pop0-queue")
            )
            findings.append(finding)
    return findings


def detect_deepcopy_in_loop(conn: sqlite3.Connection) -> list[dict]:
    """Review repeated calls to the standard library copier."""
    return _detect_loop_idiom(
        conn,
        task_id="py-deepcopy-in-loop",
        detected_way="deepcopy-per-iteration",
        reason="The loop calls copy.deepcopy on each visit to this site.",
        fix="Measure copy cost. Test independent mutations of nested values before sharing a copy or copying less.",
    )


def detect_frame_concat_in_loop(conn: sqlite3.Connection) -> list[dict]:
    """Review an accumulated frame or array passed back to a concatenation."""
    return _detect_loop_idiom(
        conn,
        task_id="py-frame-concat-in-loop",
        detected_way="concat-per-iteration",
        reason="Concatenating back into {name} can repeatedly copy earlier rows or array elements.",
        fix="Compare one concatenation of the seed and parts. Check order, axis, dtype, indexes and intermediate reads.",
    )


# Detector registry — same shape ``cmd_math`` expects from ``_MATH_DETECTORS``
# (task_id, pattern_id, detect_fn). Re-exported so registration is one
# import line elsewhere.
PYTHON_IDIOM_DETECTORS = [
    ("py-regex-alt-join", "alternation-regex", detect_regex_alternation_join),
    ("py-mutable-default-arg", "default-mutable", detect_mutable_default_arg),
    ("py-bare-except", "catch-all", detect_bare_except),
    ("py-none-eq", "eq-not-is", detect_none_eq),
    ("py-logger-fstring", "eager-format", detect_logger_fstring),
    ("py-sync-in-async", "blocking-call", detect_sync_in_async),
    ("py-open-without-with", "resource-leak", detect_open_without_with),
    ("py-star-import", "namespace-pollution", detect_star_import),
    ("py-dict-keys-iter", "redundant-keys", detect_dict_keys_iter),
    ("py-async-not-awaited", "missing-await", detect_async_not_awaited),
    ("py-async-with-missing", "async-resource-leak", detect_async_with_missing),
    ("py-type-eq", "type-not-isinstance", detect_type_eq),
    ("py-pandas-iterrows", "series-row-loop", detect_pandas_iterrows),
    ("py-lock-without-with", "lock-leak", detect_lock_without_with),
    ("py-sync-calls-async", "missing-await-graph", detect_sync_calls_async_via_graph),
    ("py-django-n1", "django-orm", detect_django_n1),
    ("py-sqlalchemy-lazy", "sqla-lazy", detect_sqlalchemy_lazy),
    ("py-fastapi-depends", "fastapi-di", detect_fastapi_depends),
    ("py-flask-debug-true", "flask-debug-leak", detect_flask_debug_true),
    ("py-flask-secret-key-literal", "flask-hardcoded-secret", detect_flask_secret_key_literal),
    ("py-lambda-in-loop", "late-binding-closure", detect_lambda_in_loop),
    # loop-body performance idioms (2026-06-11 wave)
    ("py-manual-counter", "dict-get-increment", detect_manual_counter_in_loop),
    ("py-prefix-recount", "count-from-zero", detect_prefix_recount),
    ("py-window-count", "window-rescan", detect_window_count),
    ("py-quadratic-list-concat", "list-reassign-concat", detect_list_reassign_concat_in_loop),
    ("py-sort-in-loop", "append-then-sort", detect_append_then_sort_in_loop),
    ("py-pop0-queue", "list-as-queue", detect_pop0_in_loop),
    ("py-first-result", "ranked-sequence", detect_first_result),
    ("py-deepcopy-in-loop", "deepcopy-per-iteration", detect_deepcopy_in_loop),
    ("py-frame-concat-in-loop", "concat-per-iteration", detect_frame_concat_in_loop),
]

# Thesis-Zero own-corpus trap (measured 2026-07-13): both detectors score
# 1.0/1.0 on their author-written labelled fixtures but only 0% / 17% blind
# precision on stranger repositories. Keep them discoverable and runnable via
# ``roam math --only <detector-function-name>`` while withholding them from
# every unqualified/default detector pack until context-aware rework measures
# at least 70% blind precision.
EXPERIMENTAL_PYTHON_IDIOM_DETECTOR_NAMES = frozenset(
    {
        "detect_django_n1",
        "detect_fastapi_depends",
    }
)

# Cross-file reviews parse multiple modules. Select them with --task or --only.
EXPLICIT_PYTHON_TASKS = frozenset({"py-first-result"})

DEFAULT_PYTHON_IDIOM_DETECTORS = [
    detector
    for detector in PYTHON_IDIOM_DETECTORS
    if getattr(detector[2], "__name__", "") not in EXPERIMENTAL_PYTHON_IDIOM_DETECTOR_NAMES
    and detector[0] not in EXPLICIT_PYTHON_TASKS
]


# Cheap applicability gate (2026-06-05): a detector whose trigger token can't
# appear in the changed text CANNOT produce a finding, so don't even run it.
# Library/framework detectors are the big win — irrelevant to most edits. A
# detector with NO entry here is always-applicable (its pattern is generic).
# This makes the post-edit `--deep` sweep CONTENT-DRIVEN: it fires only the
# checks the change could actually trip.
_IDIOM_TRIGGERS: dict[str, tuple[str, ...]] = {
    "py-regex-alt-join": ("re.compile", "_re.compile"),
    "py-logger-fstring": ("log",),  # logger. / logging. / log.<level>(
    "py-lambda-in-loop": ("lambda",),
    "py-open-without-with": ("open(",),
    "py-star-import": ("import *",),
    "py-dict-keys-iter": (".keys(",),
    "py-type-eq": ("type(",),
    "py-lock-without-with": (".acquire(",),
    "py-pandas-iterrows": ("iterrows",),
    "py-async-not-awaited": ("async", "await"),
    "py-async-with-missing": ("aiofiles", "httpx", "async with"),
    "py-sync-in-async": ("async def",),
    "py-sync-calls-async": ("async def", "await"),
    "py-django-n1": (".objects", "django"),
    "py-sqlalchemy-lazy": ("relationship", "sqlalchemy"),
    "py-fastapi-depends": ("Depends", "fastapi", "APIRouter"),
    "py-flask-debug-true": ("debug=True", "flask", "Flask"),
    "py-flask-secret-key-literal": ("SECRET_KEY", "secret_key"),
    "py-manual-counter": ("get",),
    "py-prefix-recount": ("finditer",),
    "py-window-count": ("sum",),
    "py-quadratic-list-concat": ("+",),
    "py-sort-in-loop": ("sort",),
    "py-pop0-queue": ("pop",),
    "py-deepcopy-in-loop": ("deepcopy",),
    "py-frame-concat-in-loop": ("numpy", "pandas"),
}


def applicable_idiom_detectors(scanned_text: str):
    """Yield ``(task_id, way, fn)`` for the detectors that COULD fire on
    ``scanned_text`` — i.e. those whose trigger token is present, plus every
    detector that declares no trigger (generic patterns). Lets a caller skip the
    framework/library detectors that can't possibly apply to the change."""
    for task_id, way, fn in DEFAULT_PYTHON_IDIOM_DETECTORS:
        trig = _IDIOM_TRIGGERS.get(task_id)
        if trig is None or any(t in scanned_text for t in trig):
            yield task_id, way, fn
