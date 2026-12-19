"""Trace from a changed symbol or file to test files that exercise it.

A test is left out only when the analysis proves it cannot reach the
change.  Besides the test module, it reads the conftests that apply, the
modules named in ``pytest_plugins`` and the project modules these import,
up to 3 imports deep (``_LOADED_DEPTH``): an environment write or process
start there keeps the test as possible reach, never as proven coverage.  A
conftest fixture a test requests by name, or one marked ``autouse``, is
read as part of the test. Direct imports in a plain conftest fixture
are scoped to its requests. Dynamic requests, plugins, indirect helper
dependencies and custom activation settings keep the broader import set.
An import under ``if TYPE_CHECKING:`` never runs
and proves nothing.

Blind spots, named rather than chased: computed module names and
``__import__``; environment setters and process
launchers fetched through ``getattr`` (``getattr(subprocess, 'run')``);
argv changed at run time before the launch, by ``setup_module`` or other
module-level mutation; fixtures requested dynamically through
``request.getfixturevalue``; plugins registered by entry points or the -p
flag; launches and environment writes in production code the test calls
(the package that owns the command registry); and anything more than 3
imports away from the test module.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import time
import unicodedata
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from fnmatch import fnmatch
from functools import cache
from itertools import chain, islice
from pathlib import Path, PurePosixPath

import click

from roam.capability import roam_capability
from roam.commands import changed_files
from roam.commands.changed_files import (
    GIT_ERROR,
    get_changed_files_status,
    is_test_file,
    resolve_exact_changed_files,
)
from roam.commands.resolve import _parse_file_hint, ensure_index, find_symbol_with_alternatives, resolve_file_symbols
from roam.db.connection import batched_in, find_project_root, open_db
from roam.db.edge_kinds import CALL_EDGE_KINDS
from roam.index import file_roles, test_conventions
from roam.index.test_conventions import find_test_candidates
from roam.observability import log_swallowed
from roam.output.formatter import (
    abbrev_kind,
    json_envelope,
    loc,
    resolution_disclosure,
    to_json,
)
from roam.output.test_commands import (
    affected_test_commands,
    node_file_inputs,
    node_runner_review,
    test_run_lines,
    unknown_runner_message,
)

_MAX_HOPS = 10


def _load_frontier_callers_without_node_queries(conn, frontier_ids):
    """Return reverse callers grouped by target for one BFS frontier."""
    rows = batched_in(
        conn,
        "SELECT e.target_id, e.source_id, s.name "
        "FROM edges e "
        "JOIN symbols s ON e.source_id = s.id "
        "WHERE e.target_id IN ({ph})",
        frontier_ids,
    )
    callers_by_target = {}
    for row in rows:
        callers_by_target.setdefault(row["target_id"], []).append(row)
    return callers_by_target


# ---------------------------------------------------------------------------
# BFS reverse-edge walker
# ---------------------------------------------------------------------------


def _bfs_reverse_callers(conn, start_ids, stop_ids=frozenset()):
    """Walk reverse edges (callers) via BFS up to _MAX_HOPS.

    *start_ids* is a set of symbol IDs to begin from.  Symbols in
    *stop_ids* are recorded when reached but never expanded: a keyed
    command registry reaches the dispatcher, and the dispatcher reaches
    every test of every command, so walking through it selects the whole
    CLI suite for any one handler.

    Returns a dict ``{symbol_id: (hop_count, via_name)}`` for every
    reachable caller.  *via_name* is the name of the first symbol on
    the path from the start set that led us here (useful for the
    "via" label in transitive results).
    """
    visited = {}  # symbol_id -> (hops, via_name)
    frontier = []  # (symbol_id, hops, via_name)

    for sid in start_ids:
        visited[sid] = (0, None)
        frontier.append((sid, 0, None))

    while frontier:
        expandable = [(sid, hops, via) for sid, hops, via in frontier if hops < _MAX_HOPS]
        if not expandable:
            break

        callers_by_target = _load_frontier_callers_without_node_queries(
            conn,
            [sid for sid, _hops, _via in expandable],
        )
        next_frontier = []

        for current_id, hops, via in expandable:
            for row in callers_by_target.get(current_id, []):
                caller_id = row["source_id"]
                caller_name = row["name"]
                new_hops = hops + 1
                # The "via" label is the name of the node at hop 1 that started
                # this path (i.e. the direct caller of the target).
                new_via = via if via else caller_name

                if caller_id not in visited or visited[caller_id][0] > new_hops:
                    visited[caller_id] = (new_hops, new_via)
                    if caller_id not in stop_ids:
                        next_frontier.append((caller_id, new_hops, new_via))

        frontier = next_frontier

    return visited


# ---------------------------------------------------------------------------
# Colocated test detection
# ---------------------------------------------------------------------------


def _find_colocated_tests(conn, file_paths):
    """Find test files colocated with the given source files.

    Uses two mechanisms:
    1. Colocated tests in the same directory (e.g., test_*.py / *_test.py)
    2. Convention-based test discovery (e.g., separate test projects for C#)
    """
    # Pre-fetch the entire (path, language) map once. Replaces three
    # nested N+1 queries (per-dir LIKE, per-file language lookup,
    # per-candidate existence check) with a single SELECT and
    # in-memory dict / set lookups.
    path_to_language: dict[str, str | None] = {}
    for r in conn.execute("SELECT path, language FROM files").fetchall():
        path_to_language[r["path"]] = r["language"]
    all_paths = set(path_to_language)
    file_paths_set = set(file_paths)

    # mechanism 1: colocated tests within the same directory subtree.
    # Original code issued one ``WHERE path LIKE 'dir/%'`` per unique
    # input directory — recursive prefix match. Replaced with a single
    # in-memory scan over the pre-fetched all_paths set.
    dirs = set()
    for fp in file_paths:
        d = os.path.dirname(fp.replace("\\", "/"))
        if d:
            dirs.add(d)

    # Pre-classify each path once: which input dirs contain it as a
    # subtree descendant? For each path p, find the dirs in ``dirs``
    # that p starts with (followed by ``/``). Total work is
    # O(len(all_paths) * len(dirs)) but with zero DB round-trips.
    colocated = []
    for p in all_paths:
        if not is_test_file(p) or p in file_paths_set:
            continue
        p_norm = p.replace("\\", "/")
        for d in dirs:
            if p_norm.startswith(d + "/"):
                colocated.append(p)
                break

    # mechanism 2: convention-based test discovery.
    # Use the pre-fetched dict for both the per-file language lookup
    # and the per-candidate existence check — both were N+1 before.
    convention_tests = []
    for fp in file_paths:
        language = path_to_language.get(fp)
        if not language:
            continue
        candidates = find_test_candidates(fp, language=language)
        for candidate in candidates:
            if candidate in all_paths and is_test_file(candidate) and candidate not in file_paths_set:
                convention_tests.append(candidate)

    return sorted(set(colocated + convention_tests))


# ---------------------------------------------------------------------------
# Keyed dispatch registries and test-source relations
# ---------------------------------------------------------------------------


def _python_module_name(path):
    """Dotted module name for a ``.py`` path (``src/`` layout stripped)."""
    p = path.replace("\\", "/")
    if not p.endswith(".py"):
        return None
    mod = p[:-3].replace("/", ".")
    if mod.endswith(".__init__"):
        mod = mod[: -len(".__init__")]
    if mod.startswith("src."):
        mod = mod[len("src.") :]
    return mod or None


def _parse_python(root, path):
    try:
        source = (root / path).read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source)
        # Match Python's identifier normalization for the cheap prefilter.
        # Extract fixture names from the original AST, preserving string literals.
        source = unicodedata.normalize("NFKC", source)
        tree.roam_may_mark_fixtures = "usefixtures" in source
        tree.roam_dynamic_fixtures = any(
            marker in source
            for marker in (
                "getfixturevalue",
                "getfuncargvalue",
                "pytest_generate_tests",
                "pytest_plugins",
                "__wrapped__",
                "__pytest_wrapped__",
                "pytest_fixture_setup",
            )
        )
        return tree
    except (OSError, SyntaxError, ValueError):
        return None


def _registry_dict(tree, line):
    """The string-keyed dict literal assigned on *line*, else None."""
    if tree is None:
        return None
    # A module-level assignment on this line precedes every nested
    # assignment in ast.walk order. Avoid traversing an entire large
    # detector module just to reject its top-level list registry.
    assignments = [n for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.lineno == line]
    for node in assignments or ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.lineno == line:
            value = node.value
            if (
                isinstance(value, ast.Dict)
                and value.keys
                and all(isinstance(k, ast.Constant) and isinstance(k.value, str) for k in value.keys)
            ):
                return value
    return None


def _index_handler_keys(registry):
    """Index each literal once, preserving aliases and the name-only fallback."""
    exact, by_name = {}, {}
    for key, value in zip(registry.keys, registry.values):
        if not (isinstance(value, ast.Tuple) and len(value.elts) == 2):
            continue
        mod_node, fn_node = value.elts
        if not all(isinstance(n, ast.Constant) and isinstance(n.value, str) for n in (mod_node, fn_node)):
            continue
        exact.setdefault((mod_node.value, fn_node.value), set()).add(key.value)
        by_name.setdefault(fn_node.value, set()).add(key.value)
    return exact, by_name


def _keyed_registries(conn, root):
    """Classify ``dispatch`` edge sources that are string-keyed registries.

    Returns ``(registries, handler_keys)``.  ``registries`` maps each
    registry shaped ``{"name": ("pkg.mod", "fn")}`` to ``(path, name,
    keys)``: its dispatcher selects handlers by key, so reaching the
    registry does not by itself mean a test runs this handler.
    ``handler_keys`` maps ``handler_id -> {key}``.  List-shaped
    registries are iterated whole by their runners and stay on the
    ordinary call-graph walk.
    """
    rows = conn.execute(
        "SELECT e.source_id, e.target_id, s.name AS source_name, s.line_start, f.path, "
        "t.name AS target_name, tf.path AS target_path "
        "FROM edges e "
        "JOIN symbols s ON e.source_id = s.id JOIN files f ON s.file_id = f.id "
        "JOIN symbols t ON e.target_id = t.id JOIN files tf ON t.file_id = tf.id "
        "WHERE e.kind = 'dispatch'"
    ).fetchall()
    trees = {}
    bindings = {}  # registry_id -> (exact, by_name) or None
    registries = {}
    handler_keys = {}
    for r in rows:
        rid = r["source_id"]
        if rid not in bindings:
            if r["path"] not in trees:
                trees[r["path"]] = _parse_python(root, r["path"])
            registry = _registry_dict(trees[r["path"]], r["line_start"])
            bindings[rid] = _index_handler_keys(registry) if registry is not None else None
            if registry is not None:
                keys = frozenset(k.value for k in registry.keys)
                registries[rid] = (r["path"], r["source_name"], keys)
        if bindings[rid] is None:
            continue
        exact, by_name = bindings[rid]
        name = r["target_name"]
        matches = exact.get((_python_module_name(r["target_path"]), name)) or by_name.get(name)
        if matches:
            handler_keys.setdefault(r["target_id"], set()).update(matches)
    return registries, handler_keys


_FROM_IMPORT_RE = re.compile(r"^[ \t]*from[ \t]+(\w[\w.]*)[ \t]+import[ \t]+(\([^)]*\)|[^\n#;]*)", re.M)
_IMPORT_RE = re.compile(r"^[ \t]*import[ \t]+([^\n#;]+)", re.M)


def _imported_modules(source):
    """Dotted names a Python source imports, including ``from pkg import mod``.

    A line scan rather than ``ast.parse``: it pre-filters the whole test
    tree before any file is parsed.
    """
    modules = set()
    for m in _IMPORT_RE.finditer(source):
        modules.update(part.split()[0] for part in m.group(1).split(",") if part.strip())
    for m in _FROM_IMPORT_RE.finditer(source):
        module = m.group(1)
        modules.add(module)
        for part in m.group(2).strip("()").split(","):
            if part.split():
                modules.add(f"{module}.{part.split()[0]}")
    return modules


def _type_checking(node):
    """``if TYPE_CHECKING:`` / ``if typing.TYPE_CHECKING:``: a branch only a type checker takes."""
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _runtime_imports(tree):
    """Dotted names *tree* imports outside ``if TYPE_CHECKING:`` bodies, named as ``_imported_modules`` does."""
    modules, stack = set(), [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.If) and _type_checking(node):
            stack.extend(node.orelse)
            continue
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            modules.add(node.module)
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
        stack.extend(ast.iter_child_nodes(node))
    return modules


def _test_js_module_imports(conn, root, targets, exclude, uninspected):
    """Check indexed JS/TS module dependencies that have no matching symbol edge."""
    paths = sorted(
        p
        for p in targets
        if p.lower().endswith((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte"))
    )
    if not paths:
        return {}

    from roam.languages.js_imports import JsImportSyntaxUnavailable, js_module_specifiers
    from roam.languages.js_resolution import ModuleExports

    rows = batched_in(
        conn,
        "SELECT src.path, src.language, dst.path AS target FROM file_edges fe "
        "JOIN files src ON src.id = fe.source_file_id "
        "JOIN files dst ON dst.id = fe.target_file_id "
        "WHERE fe.kind='imports' AND fe.symbol_count=0 AND dst.path IN ({ph}) "
        "AND src.language IN ('javascript', 'typescript', 'tsx')",
        paths,
    )
    candidates = {}
    for row in rows:
        path = row["path"]
        if path not in exclude and is_test_file(path):
            candidates.setdefault((path, row["language"]), set()).add(row["target"])

    # A module edge alone also admits type queries and stale imports.
    # Recheck the current syntax and the exact local target for each candidate.
    root = root.resolve()
    resolver = ModuleExports(root, {})
    hits = {}
    for (path, lang), expected in sorted(candidates.items()):
        try:
            file = root / path
            if not file.resolve().is_relative_to(root):
                raise ValueError("Test path outside project")
            uses = {}
            js_module_specifiers(file.read_text(encoding="utf-8-sig"), lang, module_uses=uses)
            for (_, spec, _), use in uses.items():
                if use not in {"value_import", "side_effect_import", "commonjs_require", "dynamic_import"}:
                    continue
                target = resolver.module_path(path, spec)
                if target in expected:
                    hits[path] = target
                    break
        except (OSError, ValueError, RecursionError, JsImportSyntaxUnavailable):
            if uninspected is None:
                raise
            uninspected.append(path)
    return hits


class _TestSources:
    """One bounded snapshot for dispatch fingerprinting, import and input checks.

    Cache only successful byte reads. A later request always reads the files
    again. Publication checks deliberately bypass this snapshot.
    """

    def __init__(self):
        self.data = {}
        self.remaining = 32 * 1024 * 1024

    def read(self, root, path):
        if path in self.data:
            return self.data[path]
        raw = (root / path).read_bytes()
        if len(raw) <= self.remaining:
            self.data[path] = raw
            self.remaining -= len(raw)
        return raw

    def text(self, root, path, *, strict):
        raw = self.read(root, path)
        # Match Path.read_text's universal newlines. Input evidence requires
        # strict decoding even if import discovery tolerated invalid bytes.
        value = raw.decode("utf-8-sig") if strict else raw.decode("utf-8", errors="replace")
        return value.replace("\r\n", "\n").replace("\r", "\n")


def _literal_module_loads(tree):
    """Recognize literal absolute imports through unambiguous module-scope importlib bindings."""
    loaders = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == "importlib":
                    loaders[alias.asname or alias.name] = alias
        elif isinstance(stmt, ast.ImportFrom) and not stmt.level and stmt.module == "importlib":
            for alias in stmt.names:
                if alias.name == "import_module":
                    loaders[alias.asname or alias.name] = alias
    if not loaders:
        return set()
    # Ambiguity anywhere in this test file withholds the dynamic-import hint.
    # Leave ordinary static imports and dispatch reachability independent.
    for node in ast.walk(tree):
        if isinstance(node, ast.alias):
            name = node.asname or node.name.split(".")[0]
            if loaders.get(name) is not node:
                loaders.pop(name, None)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            loaders.pop(node.id, None)
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "import_module"
            and not isinstance(node.ctx, ast.Load)
            and isinstance(node.value, ast.Name)
        ):
            loaders.pop(node.value.id, None)
        elif isinstance(node, ast.arg):
            loaders.pop(node.arg, None)
        elif isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)
        ):
            loaders.pop(node.name, None)
        elif isinstance(node, ast.MatchMapping):
            loaders.pop(node.rest, None)
        if not loaders:
            return set()

    modules, stack = set(), [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.If) and _type_checking(node):
            stack.extend(node.orelse)
            continue
        stack.extend(ast.iter_child_nodes(node))
        if not isinstance(node, ast.Call):
            continue
        if len(node.args) == 1 and not node.keywords:
            arg = node.args[0]
        elif not node.args and len(node.keywords) == 1 and node.keywords[0].arg == "name":
            arg = node.keywords[0].value
        else:
            continue
        fn = node.func
        if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str) or arg.value.startswith("."):
            continue
        method = isinstance(fn, ast.Attribute) and fn.attr == "import_module"
        receiver = fn.value if method else fn
        alias = loaders.get(receiver.id) if isinstance(receiver, ast.Name) else None
        if alias and alias.name == ("importlib" if method else "import_module") and node.lineno >= alias.lineno:
            modules.add(arg.value)
    return modules


def _test_module_imports(conn, root, target_modules, exclude, sources):
    """``{test_file: module}`` for Python tests importing a target module."""
    hits = {}
    if not target_modules:
        return hits
    leaves = {m.rsplit(".", 1)[-1] for m in target_modules}
    for row in conn.execute("SELECT path FROM files WHERE language = 'python'").fetchall():
        path = row["path"]
        if path in exclude or not is_test_file(path):
            continue
        try:
            source = sources.text(root, path, strict=False)
        except OSError:
            continue
        if not any(leaf in source for leaf in leaves):
            continue
        check_loaders = "importlib" in source and "import_module" in source
        if not check_loaders and not target_modules & _imported_modules(source):
            continue
        try:  # an import only a type checker reads never runs: no proof
            tree = ast.parse(source)
            imported = _runtime_imports(tree)
            if check_loaders:
                imported.update(_literal_module_loads(tree))
        except (SyntaxError, ValueError):
            continue
        for module in sorted(target_modules):
            if module in imported:
                hits[path] = module
                break
    return hits


# ---------------------------------------------------------------------------
# Dispatch reach: which registry keys a test runs, may run, or cannot run
# ---------------------------------------------------------------------------
#
# A test is excluded only when the analysis proves it cannot run the
# handler.  A word is a set of values: literal strings plus the markers
# below.  An argv is a tuple of slots ``(values, optional, splice)``; a
# splice stands for any number of words.  A helper's parameters stay
# symbolic (``_Ref``) until a caller binds them, so argv order survives
# the call.


class _Marker:
    __slots__ = ("name",)

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f"<{self.name}>"


_UNKNOWN = _Marker("unknown")  # a value the analysis cannot resolve
_EVERY = _Marker("every-key")  # each registry key in turn: a loop over the registry
_PATH = _Marker("path")  # a filesystem path: a word that is never a key
_PYTHON = _Marker("python")  # the running interpreter, ``sys.executable``
_CONDITIONAL = _Marker("conditional")  # a known value whose invocation may be skipped
_EACH = _Marker("each")  # every string value is taken in turn: a loop over literals, parametrize cases


@dataclass(frozen=True)
class _Certain:
    """A value reached in the guaranteed first iteration before an early exit."""

    value: str


@dataclass(frozen=True)
class _Ref:
    """A helper parameter: one word, or (``seq``) a run of argv words."""

    name: str
    seq: bool


_SKIP_PARAMS = frozenset({"self", "cls"})
_MAX_ALTERNATIVES = 32
_MAX_PENDING = 256
# Import hops followed from a test module, its conftests and plugins into the project's own helpers.
_LOADED_DEPTH = 3

_PROCESS_ARGV = frozenset(
    {"subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output", "subprocess.Popen"}
)
_PROCESS_SHELL = frozenset(
    {"os.system", "os.popen", "subprocess.getoutput", "subprocess.getstatusoutput", "asyncio.create_subprocess_shell"}
)
_PROCESS_VARARGS = frozenset({"asyncio.create_subprocess_exec"})
# Process starts whose argv is not read: each keeps possible reach.
_PROCESS_OPAQUE = frozenset(
    {f"os.exec{s}" for s in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe")}
    | {f"os.spawn{s}" for s in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe")}
    | {"os.posix_spawn", "os.posix_spawnp", "os.startfile", "pty.spawn"}
)
_PROCESS_CALLS = _PROCESS_ARGV | _PROCESS_SHELL | _PROCESS_VARARGS | _PROCESS_OPAQUE
_PROCESS_MODULES = {name.rpartition(".")[0] for name in _PROCESS_CALLS}
_PROCESS_PREFIXES = {
    ".".join(parts[:i]) for name in _PROCESS_CALLS for parts in (name.split("."),) for i in range(1, len(parts) + 1)
}
# Calls that end a test without failing it or running what follows.
_TERMINATORS = frozenset(
    {"pytest.skip", "pytest.fail", "pytest.xfail", "pytest.exit", "pytest.importorskip"}
    | {"sys.exit", "os._exit", "os.abort", "exit", "quit"}
)
_SELF_TERMINATORS = frozenset({"skipTest", "fail"})  # unittest's ``self.skipTest()`` / ``self.fail()``
_SWALLOWERS = ("raises", "suppress", "assertRaises", "assertRaisesRegex")  # context managers that catch
_PATH_CALLS = frozenset({"str", "os.fspath", "os.path.join", "os.path.abspath", "os.path.realpath"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "cmd", "powershell", "pwsh"})
_PH_OPEN, _PH_CLOSE = "\ue000", "\ue001"  # an interpolation inside a command string


def _slot(values, optional=False, splice=False):
    return (frozenset(values), optional, splice)


def _concat(prefixes, suffixes):
    """Every prefix followed by every suffix; past the cap, one splice of every word."""
    out = [a + b for a in prefixes for b in suffixes]
    if len(out) > _MAX_ALTERNATIVES:
        return [(_slot({v for seq in out for values, _o, _s in seq for v in values}, splice=True),)]
    return out


def _one_of(values):
    """*values* of which one, unknown which, is taken."""
    return {v for v in values if v is not _EACH and not isinstance(v, _Certain)}


def _unresolved(values):
    return any(v is _UNKNOWN or isinstance(v, _Ref) for v in values)


def _has_refs(seq):
    return any(isinstance(v, _Ref) for values, _o, _s in seq for v in values)


class _Reach:
    """What a test's dispatch sites do with registry keys.

    run    keys proven to run: the one word in command position
    may    keys that might run: a read-only lookup, a word after the
           command, one of several alternatives
    every  every registry entry runs in turn
    any    an unresolved key or program: any handler might run
    unrelated  an allowlisted program started: unrelated only where the
           test leaves the environment unwritten
    """

    def __init__(self):
        self.run, self.may = set(), set()
        self.every = self.any = self.unrelated = False

    def update(self, other):
        self.run |= other.run
        self.may |= other.may
        self.every |= other.every
        self.any |= other.any
        self.unrelated |= other.unrelated

    def key(self, values, proven):
        if proven:
            self.run.update(v.value for v in values if isinstance(v, _Certain))
        each = _EACH in values
        values = _one_of(values)
        strings = {v for v in values if isinstance(v, str)}
        exact = proven and (each or len(values) == 1)
        (self.run if exact else self.may).update(strings)
        if _EVERY in values:
            if exact:
                self.every = True
            else:
                self.any = True
        if _unresolved(values):
            self.any = True

    def argument(self, values):
        """A word after the command: a key there may still be run (``help alpha``)."""
        self.may.update(v for v in values if isinstance(v, str))
        if _EVERY in values:
            self.any = True


def _option_arity(token, arity):
    """Words an option consumes after itself, or None when unknown."""
    if token == "--" or (token.startswith("--") and "=" in token):
        return 0
    return arity.get(token)


def _reach_argv(seq, arity, proven, reach):
    """Read *seq* as a group's argv: global options with their values, then the command.

    *arity* maps the group's options to the words they consume.  Every
    reading of the argv is followed (an option of unknown arity, an
    optional or unresolved word, a splice); a command is proven only when
    every reading puts the same literal in command position.
    """
    positions, tails, todo, done = set(), set(), [0], set()
    while todo:
        i = todo.pop()
        if i in done or i >= len(seq):
            continue
        done.add(i)
        values, optional, splice = seq[i]
        if splice:
            tails.add(i)
            continue
        if optional:
            todo.append(i + 1)
        values = _one_of(values)
        options = {v for v in values if isinstance(v, str) and v.startswith("-")}
        if values - options:
            positions.add(i)
        if _unresolved(values):
            todo.extend((i + 1, i + 2))  # an unresolved word may be an option and its value
        for option in options:
            a = _option_arity(option, arity)
            todo.extend(i + 1 + step for step in ((0, 1) if a is None else (a,)))
    exact = proven and len(positions) == 1 and not tails
    for pos in positions:
        values, optional, _splice = seq[pos]
        plain = _one_of(values)
        command = {v for v in plain if not (isinstance(v, str) and v.startswith("-"))}
        reach.key(command | (values - plain), exact and not optional and command == plain)
        for later, _o, _s in seq[pos + 1 :]:
            reach.argument(later)
    for i in tails:
        for later, _o, _s in seq[i:]:
            reach.key(later, False)


# Programs that provably never start the package: each runs only its own
# code and executes no program or code its arguments name.  Every other
# program (git, python, an unknown executable, a script, a wrapper such as
# env, timeout, nohup, uv, uvx, pdm) may start it, so it keeps possible reach.
# A name is trusted only bare or under /bin or /usr/bin, and only where the
# test writes no environment variable (PATH finds it, LD_PRELOAD loads code
# into it).
_UNRELATED_PROGRAMS = frozenset(
    {
        "echo",  # prints its arguments
        "true",  # exits 0
        "false",  # exits 1
        "ls",  # lists directories
        "cat",  # copies files to stdout
        "sleep",  # waits
        "pwd",  # prints the working directory
        "mkdir",  # creates directories
        "touch",  # updates timestamps
    }
)
_ENVIRON_NAMES = frozenset({"environ", "environb", "os.environ", "os.environb"})
_ENVIRON_READS = frozenset({"get", "copy", "keys", "values", "items"})
_ENV_SETTERS = frozenset({"setenv", "delenv", "putenv", "unsetenv"})
_ENV_KEY_READS = frozenset({"get", "getenv", "getenvb", "__getitem__", "__contains__"})
# Values that are a new mapping, never the environment itself.
_FRESH_MAPPINGS = frozenset({"dict", "copy.copy", "copy.deepcopy"})


def _program_name(value):
    base = re.split(r"[\\/]", value.strip())[-1].lower()
    return base[: -len(".exe")] if base.endswith(".exe") else base


def _program(value, programs):
    """Classify a package entry point, interpreter, shell, allowlisted or unknown program."""
    if value is _PYTHON:
        return "python"
    if not isinstance(value, str):
        return None
    base = _program_name(value)
    if re.fullmatch(r"python[\d.]*w?|py", base):
        return "python"
    if base in _SHELLS:
        return "shell"
    if base in programs:
        return "package"
    m = re.fullmatch(r"(?:/(?:usr/)?bin/)?([a-z]+)", value)
    return "unrelated" if m and m.group(1) in _UNRELATED_PROGRAMS else "unknown"


def _env_key(node):
    """Whether *node* is a literal shaped like an environment variable name (``PATH``, ``LD_PRELOAD``)."""
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and (node.value.upper() == "PATH" or re.fullmatch(r"[A-Z_][A-Z0-9_]*", node.value) is not None)
    )


def _fresh_names(nodes, parents):
    """Names every binding of which is a new mapping (a dict display or copy), never the environment."""
    fresh, other = set(), set()

    def is_fresh(value):
        if isinstance(value, (ast.Dict, ast.DictComp)):
            return True
        if isinstance(value, ast.Call):
            func = ast.unparse(value.func)
            return func in _FRESH_MAPPINGS or (isinstance(value.func, ast.Attribute) and value.func.attr == "copy")
        return False

    for node in nodes:
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            use = parents.get(node)
            ok = isinstance(use, (ast.Assign, ast.AnnAssign)) and node is not use.value and is_fresh(use.value)
            (fresh if ok and not (isinstance(use, ast.Assign) and node not in use.targets) else other).add(node.id)
        elif isinstance(node, ast.arg):
            other.add(node.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            other |= {(a.asname or a.name).split(".")[0] for a in node.names}
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            other.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            other |= set(node.names)
    return fresh - other


def _environ_aliases(nodes):
    """Names that may be the environment or one of its setters, resolved through imports.

    ``import os as X`` needs no entry: any ``.environ`` attribute counts.
    """
    environ, setters = {"environ", "environb"}, set(_ENV_SETTERS)
    for node in nodes:
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in ("environ", "environb", "*"):
                    environ.add(alias.asname or alias.name)
                elif alias.name in _ENV_SETTERS:
                    setters.add(alias.asname or alias.name)
        elif isinstance(node, ast.Assign):
            value = node.value
            name = value.attr if isinstance(value, ast.Attribute) else value.id if isinstance(value, ast.Name) else None
            if name in _ENV_SETTERS:  # ``setenv = monkeypatch.setenv``
                setters |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    return environ, setters


def _writes_environment(nodes):
    """Whether code may write the process environment, to any key: an unresolved write counts, a read does not.

    Any variable changes what a launched program runs (``PATH``,
    ``LD_PRELOAD``, ``GIT_*``, ...), so no key is exempt.  The
    environment is any ``.environ`` attribute, any name an import from
    ``os`` binds it to, and any string naming it (``mock.patch.dict("os.environ")``,
    ``getattr(os, "environ")``).  A write with a literal key shaped like a
    variable name counts on any receiver not resolved as a new mapping.
    """
    environ, setters = _environ_aliases(nodes)
    parents = fresh = None

    def parent_map():
        nonlocal parents
        if parents is None:
            parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
        return parents

    def unresolved(receiver):
        if not isinstance(receiver, ast.Name):
            return True
        nonlocal fresh
        if fresh is None:
            fresh = _fresh_names(nodes, parent_map())
        return receiver.id not in fresh

    for node in nodes:
        if isinstance(node, ast.Constant) and node.value in _ENVIRON_NAMES:
            return True  # the environment named by a string: ``patch.dict("os.environ", ...)``
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
            if name in _ENV_SETTERS or (isinstance(func, ast.Name) and func.id in setters):
                return True  # ``monkeypatch.setenv(...)``, ``put(key, ...)``, ``os.unsetenv(...)``
            if name not in _ENV_KEY_READS and any(_env_key(a) for a in node.args):
                if not (isinstance(func, ast.Attribute) and not unresolved(func.value)):
                    return True  # ``setter("LD_PRELOAD", ...)``, ``target.setdefault("PATH")``
            if name == "update" and isinstance(func, ast.Attribute) and unresolved(func.value):
                keys = [None if k.arg is None else ast.Constant(k.arg) for k in node.keywords]
                keys += [
                    k if isinstance(k, ast.Constant) else None
                    for a in node.args
                    if isinstance(a, ast.Dict)
                    for k in a.keys
                ]
                if any(k is None or _env_key(k) for k in keys):
                    return True  # ``target.update(PATH=...)``, ``target.update({"LD_PRELOAD": ...})``
        if isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load) and _env_key(node.slice):
            if unresolved(node.value):
                return True  # ``target["LD_PRELOAD"] = ...`` on a receiver that may be the environment
        if isinstance(node, ast.Attribute):
            if node.attr not in ("environ", "environb"):
                continue
        elif not (isinstance(node, ast.Name) and node.id in environ):
            continue
        if not isinstance(node.ctx, ast.Load):
            return True  # ``os.environ = ...``
        use = parent_map().get(node)
        if isinstance(use, ast.Subscript) and use.value is node:
            if not isinstance(use.ctx, ast.Load):
                return True  # ``os.environ[key] = ...``, ``del os.environ[key]``
        elif isinstance(use, ast.Attribute) and use.value is node:
            if use.attr not in _ENVIRON_READS:
                return True  # ``setdefault``, ``pop``, ``update``, ``clear``, ...
        elif (
            isinstance(use, ast.Compare)
            or (isinstance(use, ast.Call) and node in use.args and ast.unparse(use.func) == "dict")
            or (isinstance(use, ast.Dict) and any(k is None and v is node for k, v in zip(use.keys, use.values)))
        ):
            continue  # ``"X" in os.environ``; ``dict(os.environ, ...)``, ``{**os.environ}`` copy it
        else:
            return True  # passed on (``mock.patch.dict(os.environ, ...)``) or aliased
    return False


def _launches(tree, imports, qualnames):
    """Whether code names a process launcher (``subprocess.run``, ``os.system``, ...), called or not."""

    def dotted(e):
        if isinstance(e, ast.Name):
            return qualnames.get(e.id)
        if isinstance(e, ast.Attribute):
            base = dotted(e.value)
            return f"{base}.{e.attr}" if base else None
        return None

    if any(
        isinstance(node, ast.ImportFrom)
        and node.module in _PROCESS_MODULES
        and any(alias.name == "*" for alias in node.names)
        for node in imports
    ):
        return True
    if _PROCESS_PREFIXES.isdisjoint(qualnames.values()):
        return False
    return any(
        isinstance(node, (ast.Name, ast.Attribute)) and dotted(node) in _PROCESS_CALLS for node in ast.walk(tree)
    )


def _shell_launch(call, qualname):
    """Whether a launch runs its command through a shell (``os.system``, ``shell=`` not literally false)."""
    if qualname in _PROCESS_SHELL:
        return True
    return any(
        k.arg == "shell" and not (isinstance(k.value, ast.Constant) and not k.value.value) for k in call.keywords
    )


def _names_environment(call, qualname):
    """Whether a launch passes its environment or executable, or arguments that may hold them."""
    if any(k.arg in (None, "env", "executable") for k in call.keywords):
        return True
    varargs = qualname in _PROCESS_VARARGS
    return any(isinstance(a, ast.Starred) for a in call.args) if varargs else len(call.args) > 1


def _reach_exec(seq, reach, programs, modules, arity, depth=0, dispatch_modules=frozenset(), trusted=True):
    """Reach of a process argv: ``roam ...``, ``python -m roam ...`` or any other program.

    *programs* are the package's executable names, *modules* what
    ``python -m`` runs as the package, *dispatch_modules* the modules
    whose import in ``python -c`` code may start its command line.  An
    unresolved program may be any of those, so its argv is read as each.
    Only the package is read as a command line; an allowlisted program is
    excluded when *trusted* (the launch names no environment or executable
    and the test writes no environment variable); every other program keeps
    possible reach.
    """
    if not seq:
        return
    values, _optional, splice = seq[0]
    if splice:
        for later, _o, _s in seq:
            reach.key(later, False)
        reach.any = True  # any word of the splice may be the program
        return
    values = _one_of(values)
    proven = len(values) == 1
    for v in values:
        if v is _UNKNOWN or v is _PATH or isinstance(v, _Ref):
            _reach_argv(seq[1:], arity, False, reach)
            reach.any = True
            continue
        kind = _program(v, programs)
        if kind == "package":
            _reach_argv(seq[1:], arity, proven, reach)
        elif kind == "python":
            _reach_python(seq[1:], reach, programs, modules, arity, proven, dispatch_modules)
        elif kind == "unrelated" and trusted:
            reach.unrelated = True  # unrelated unless the test writes the environment it runs in
        else:
            reach.any = True  # a shell, script, wrapper, interpreter or unknown program may start the package


def _reach_python(seq, reach, programs, modules, arity, proven, dispatch_modules=frozenset()):
    """Interpreter options, then ``-m <module>`` naming the package.

    Scripts, stdin, code and arbitrary modules retain possible reach to
    every command.
    """
    i = 0
    while i < len(seq):
        values, optional, splice = seq[i]
        values = _one_of(values)
        strings = {v for v in values if isinstance(v, str)}
        if splice or len(strings) != len(values):
            # The unresolved word may itself be a script path or code option.
            reach.any = True
            return
        if strings == {"-m"}:
            if i + 1 < len(seq):
                m_values, m_optional, m_splice = seq[i + 1]
                m_strings = {v for v in m_values if isinstance(v, str)}
                if m_splice or len(m_strings) != len(m_values):
                    reach.any = True
                elif m_strings - modules:
                    reach.any = True
                elif m_strings & modules:
                    exact = proven and not (optional or m_optional) and len(m_strings) == 1
                    _reach_argv(seq[i + 2 :], arity, exact, reach)
            return
        if "-c" in strings or "-m" in strings:
            reach.any = True  # code or a module that may import or launch a dispatcher
            return
        if strings & {"-X", "-W"}:
            i += 2
        elif all(s.startswith("-") and s != "-" for s in strings):
            i += 1
        else:
            reach.any = True  # a script (or ``-``, stdin) can launch any command
            return
    reach.any = True  # no script: the interpreter runs its stdin


def _split_word(token, fills):
    m = re.fullmatch(f"{_PH_OPEN}(\\d+){_PH_CLOSE}", token)
    if m:
        values = fills[int(m.group(1))]
        return _slot(values, splice=_UNKNOWN in values)
    if _PH_OPEN in token:
        head = token.split(_PH_OPEN, 1)[0]
        return _slot({head} if head.startswith("-") and "=" in head else {_UNKNOWN})
    return _slot({token})


def _split_sequences(parts):
    """The argv of a command string split as ``shlex.split`` does (``CliRunner.invoke``, ``shlex.split``).

    *parts* are literal text and the value sets of interpolated
    expressions: a word that is one interpolation takes its values, a
    word mixing text and an unresolved interpolation is unresolved.  No
    shell reads the string, so ``;``, ``&&``, ``|`` and ``>`` are words.
    """
    text, fills = "", []
    for part in parts:
        if isinstance(part, str):
            text += part.replace(_PH_OPEN, "").replace(_PH_CLOSE, "")
        elif len(part) == 1 and isinstance(next(iter(part)), str):
            text += next(iter(part))
        else:
            text += f"{_PH_OPEN}{len(fills)}{_PH_CLOSE}"
            fills.append(frozenset(part))
    try:
        words = shlex.split(text)
    except ValueError:
        return [(_slot({_UNKNOWN}, splice=True),)]
    return [tuple(_split_word(w, fills) for w in words)]


def _declared_options(decorators):
    """``{option: words consumed}`` from click ``option`` / ``version_option`` decorators."""
    arity = {"--help": 0, "-h": 0}
    for dec in decorators:
        if not isinstance(dec, ast.Call):
            continue
        name = ast.unparse(dec.func)
        if name.endswith("version_option"):
            arity["--version"] = 0
            continue
        if not name.endswith("option"):
            continue
        keywords = {k.arg: k.value for k in dec.keywords if k.arg}
        flag = any(
            k in keywords and not (isinstance(keywords[k], ast.Constant) and not keywords[k].value)
            for k in ("is_flag", "count", "flag_value")
        )
        nargs = keywords.get("nargs")
        consumed = nargs.value if isinstance(nargs, ast.Constant) and isinstance(nargs.value, int) else 1
        for a in dec.args:
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                for token in a.value.split("/"):
                    token = token.strip()
                    if token.startswith("-"):
                        arity[token] = 0 if flag or "/" in a.value else consumed
    return arity


def _is_root(fn):
    """Tests, fixtures and setup hooks run on their own; helpers run when called."""
    if fn.name.startswith(("test", "setup", "setUp", "teardown", "tearDown")):
        return True
    return any("fixture" in ast.unparse(d) for d in fn.decorator_list)


def _fixture_name(fn):
    """The name pytest requests *fn* by when it is a fixture (``name=`` or its own), else None."""
    for d in fn.decorator_list:
        if "fixture" not in ast.unparse(d):
            continue
        for k in d.keywords if isinstance(d, ast.Call) else ():
            if k.arg == "name" and isinstance(k.value, ast.Constant) and isinstance(k.value.value, str):
                return k.value.value
        return fn.name
    return None


def _autouse(fn):
    return any(
        isinstance(d, ast.Call)
        and "fixture" in ast.unparse(d.func)
        and any(
            k.arg == "autouse" and not (isinstance(k.value, ast.Constant) and not k.value.value) for k in d.keywords
        )
        for d in fn.decorator_list
    )


def _fixture_marks(tree):
    """Reuse the same fixture requests for local resolution and imported effects."""
    if not hasattr(tree, "roam_fixture_marks"):
        names = set()
        dynamic = False
        if tree.roam_may_mark_fixtures:
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not _function_name(node.func).endswith("usefixtures"):
                    continue
                names.update(a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str))
                dynamic |= any(not isinstance(a, ast.Constant) for a in node.args)
        tree.roam_fixture_marks = frozenset(names), dynamic
    return tree.roam_fixture_marks


def _requested(fn):
    """Fixture names *fn* requests through its parameters."""
    args = fn.args
    return {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)} - _SKIP_PARAMS


def _scope_fixtures(body):
    """``{name: [fn]}`` of the fixtures defined directly in *body* (a module or class body)."""
    found = {}
    for fn in body:
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = _fixture_name(fn)
            if name is not None:
                found.setdefault(name, []).append(fn)
    return found


def _direct_parameters(decorators):
    """Names ``parametrize`` binds directly; these replace a fixture of that name, ``indirect`` ones do not."""
    names = set()
    for dec in decorators:
        if not (isinstance(dec, ast.Call) and ast.unparse(dec.func).endswith("parametrize") and dec.args):
            continue
        node = dec.args[0]
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            bound = {n.strip() for n in node.value.split(",") if n.strip()}
        elif isinstance(node, (ast.List, ast.Tuple)):
            bound = {e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
        else:
            continue
        for k in dec.keywords:
            if k.arg != "indirect":
                continue
            if isinstance(k.value, ast.Constant) and not k.value.value:
                continue
            if isinstance(k.value, (ast.List, ast.Tuple)) and all(isinstance(e, ast.Constant) for e in k.value.elts):
                bound -= {e.value for e in k.value.elts}
            else:
                bound = set()  # indirect for all, or for names not read here: the fixtures still run
        names |= bound
    return names


def _parametrize_bindings(decorators):
    """``{argname: [value_expr | ("iter", expr)]}`` from ``pytest.mark.parametrize`` decorators."""
    bound = {}
    for dec in decorators:
        if not (isinstance(dec, ast.Call) and ast.unparse(dec.func).endswith("parametrize") and len(dec.args) >= 2):
            continue
        names_node, values = dec.args[0], dec.args[1]
        if isinstance(names_node, ast.Constant) and isinstance(names_node.value, str):
            names = [n.strip() for n in names_node.value.split(",") if n.strip()]
        elif isinstance(names_node, (ast.List, ast.Tuple)):
            names = [e.value for e in names_node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        else:
            continue
        if not isinstance(values, (ast.List, ast.Tuple)):
            for name in names:
                bound.setdefault(name, []).append(("iter", values))  # every item is a case
            continue
        for value in values.elts:
            if isinstance(value, ast.Call) and ast.unparse(value.func).endswith("param"):
                items = value.args
            elif len(names) > 1 and isinstance(value, (ast.List, ast.Tuple)):
                items = value.elts
            else:
                items = [value]
            for name, item in zip(names, items):
                bound.setdefault(name, []).append(item)
    return bound


def _walk_own_body(node, lambdas=None, parents=None):
    """``ast.walk`` that does not enter nested functions, lambdas or classes."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        for child in ast.iter_child_nodes(current):
            if parents is not None:
                parents[child] = current
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                stack.append(child)
            elif lambdas is not None and isinstance(child, ast.Lambda):
                lambdas.setdefault(current, []).append(child)


def _own_body(fn, parents=None):
    """Reuse the same body order when extracting a function's different facts."""
    if not hasattr(fn, "roam_body"):
        fn.roam_lambdas = {}
        walk = _walk_own_body(fn, fn.roam_lambdas, parents)
        next(walk)  # keep the function itself out of the cache it owns
        fn.roam_body = tuple(walk)
    elif parents is not None:
        for node in chain((fn,), fn.roam_body):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
    return fn.roam_body


_LOOPS = (ast.For, ast.AsyncFor, ast.While, ast.comprehension)
_BRANCHES = (ast.If, ast.IfExp, ast.BoolOp, ast.ExceptHandler, getattr(ast, "match_case", ast.If))


def _unconditional_site(node, site):
    """Whether the site is outside conditional expressions and nested loops."""
    if node is site:
        return True
    if isinstance(node, _BRANCHES + _LOOPS + (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
        return False
    return any(_unconditional_site(child, site) for child in ast.iter_child_nodes(node))


def _loop_exit_state(iterable, site, may_stop=lambda call: False):
    """Return early exits and whether the use precedes all of them unconditionally.

    An exit is ``break``, ``continue``, ``return``, ``raise`` or a call
    *may_stop* cannot prove returns.  Inside ``try`` / ``pytest.raises``
    any call may leave the loop while the test passes, so no value is
    certain.
    """
    loop = getattr(iterable, "roam_loop", None)
    if loop is None:
        return [], False
    if getattr(iterable, "roam_guarded", False):
        return [loop], False
    exits = [
        n
        for n in _walk_own_body(loop)
        if isinstance(n, (ast.Break, ast.Continue, ast.Return, ast.Raise)) or (isinstance(n, ast.Call) and may_stop(n))
    ]
    if not exits:
        return exits, False
    exit_nodes = set(exits)
    first_exit = next(
        (i for i, stmt in enumerate(loop.body) if not exit_nodes.isdisjoint(ast.walk(stmt))),
        len(loop.body),
    )
    prefix = loop.body[:first_exit]
    return exits, any(_unconditional_site(stmt, site) for stmt in prefix)


def _ancestors(node, parents):
    parent = parents.get(node)
    while parent is not None:
        yield parent
        parent = parents.get(parent)


def _swallows(node):
    """A ``try`` with handlers or a ``with`` that catches: a call inside may raise and the test still pass."""
    if isinstance(node, ast.Try) or type(node).__name__ == "TryStar":
        return bool(node.handlers)
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return any(
            ast.unparse(item.context_expr.func if isinstance(item.context_expr, ast.Call) else item.context_expr)
            .rsplit(".", 1)[-1]
            .startswith(_SWALLOWERS)
            for item in node.items
        )
    return False


def _function_facts(fn, parents=None):
    """``{name: [(kind, value, flag)]}``: the names *fn* binds, in source order.

    kind is ``assign``, ``unpack`` (one of several targets), ``iter`` (a
    loop target), ``opaque``, or a list mutation ``append`` / ``extend``
    / ``insert`` (at the front) / ``insert_any``.  flag is ``"loop"``
    under a loop, ``"cond"`` under a branch, else None.
    """
    if parents is None:
        parents = {}
        body = _own_body(fn, parents)
    else:
        body = _own_body(fn)

    def flag(node):
        found = None
        parent = parents.get(node)
        while parent is not None:
            if isinstance(parent, _LOOPS):
                return "loop"
            if isinstance(parent, _BRANCHES):
                found = "cond"
            parent = parents.get(parent)
        return found

    events = []

    def add(target, kind, value, node):
        if isinstance(target, ast.Name):
            events.append((node.lineno, node.col_offset, target.id, kind, value, flag(node)))
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                add(elt, "unpack" if kind == "assign" else kind, value, node)
        elif isinstance(target, ast.Starred):
            add(target.value, kind, value, node)

    for node in body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                add(target, "assign", node.value, node)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            add(node.target, "assign", node.value, node)
        elif isinstance(node, ast.AugAssign):
            add(node.target, "extend", node.value, node)
        elif isinstance(node, ast.NamedExpr):
            add(node.target, "assign", node.value, node)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            node.iter.roam_loop = node
            node.iter.roam_guarded = any(_swallows(n) for n in (*_ancestors(node, parents), *_walk_own_body(node)))
            add(node.target, "iter", node.iter, node)
        elif isinstance(node, ast.comprehension):
            add(node.target, "iter", node.iter, node.iter)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            add(node.optional_vars, "opaque", None, node.context_expr)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("append", "extend", "insert")
            and isinstance(node.func.value, ast.Name)
            and node.args
        ):
            kind = node.func.attr
            if kind == "insert":
                front = len(node.args) == 2 and isinstance(node.args[0], ast.Constant) and node.args[0].value == 0
                kind = "insert" if front else "insert_any"
            events.append((node.lineno, node.col_offset, node.func.value.id, kind, node.args[-1], flag(node)))
    by_name = {}
    for _line, _col, name, kind, value, fl in sorted(events, key=lambda e: (e[0], e[1])):
        by_name.setdefault(name, []).append((kind, value, fl))
    return by_name


def _invocation_args(call, start=0):
    """Arguments of a click-style invocation: positionals from *start*, plus ``args=``."""
    return [*call.args[start:], *(k.value for k in call.keywords if k.arg == "args")]


def _function_name(expr):
    """The suffix of a callable expression for matching decorator and mark names."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return ast.unparse(expr)


class _Summary:
    """A function's dispatch: its settled reach and the templates its callers complete.

    ``pending`` holds ``(mode, argv, arity)`` templates that still name a
    parameter, and every registry read (a caller that runs the returned
    entry turns the read into a run).
    """

    __slots__ = ("reach", "pending")

    def __init__(self):
        self.reach = _Reach()
        self.pending = {}


class _DispatchScope:
    """Follow test code to the dispatch sites of keyed registries.

    *flood* holds ``(path, name)`` of every symbol that reaches a keyed
    registry through reverse edges; *registries* holds the registry
    bindings.  Names bind through each file's own
    imports, so ``from roam import cli`` and ``from roam.cli import cli``
    resolve alike, with or without an edge from the test.  Helpers are
    summarised once, their parameters bound per call.
    """

    def __init__(self, root, module_paths, flood, registries):
        self.root = root
        self.module_paths = module_paths
        self.flood = flood
        self.registries = registries
        self._files = {}
        self._effects = {}
        self._environment_writes = {}
        self._summaries = {}
        self._facts = {}
        self._arity = {}
        self._group_arity = None
        self._returning = set()
        self._registry_readers = {}
        self._stops = {}
        self._conftest_fixtures = {}
        self._fixture_imports = {}
        self.implicit_fixtures = True
        self.command_parents = None
        self.test_sources = None
        self._conftest_paths = tuple(p for p in module_paths.values() if PurePosixPath(p).name == "conftest.py")
        self._is_test = cache(is_test_file)
        self._module_sources = cache(self._module_sources)
        self._has_process_bindings = cache(self._has_process_bindings)
        self.definition = cache(self._definition)
        self.readable = cache(self._readable)
        self.click_kind = cache(self._click_kind)
        packages = {_python_module_name(p).split(".")[0] for p, _n in registries}
        self.programs = packages
        self.modules = {*packages, *(f"{p}.__main__" for p in packages)}
        self.dispatch_modules = {_python_module_name(p) for p, _n in [*flood, *registries]}

    # -- names ------------------------------------------------------------

    def file(self, path):
        if path in self._files:
            return self._files[path]
        tree = _parse_python(self.root, path)
        info = None
        if tree is not None:
            info = {"tree": tree, "imports": {}, "qualnames": {}, "globals": {}, "functions": {}, "import_nodes": []}
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            info["globals"].setdefault(t.id, []).append(node.value)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
                    info["globals"].setdefault(node.target.id, []).append(node.value)
                elif isinstance(node, ast.ClassDef):
                    for item in node.body:
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            item.roam_class_decorators = node.decorator_list

            info["rebound_globals"] = set()
            declarations = {}
            # Keep the breadth-first binding order of ast.walk. Only statements
            # and their containers can hold imports, definitions or declarations.
            pending = deque([(tree, None, None)])
            while pending:
                node, outer, owner = pending.popleft()
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    info["functions"].setdefault(node.name, []).append(node)
                    node.roam_enclosing = outer
                    outer = owner = node
                elif isinstance(node, ast.ClassDef):
                    owner = None
                elif isinstance(node, (ast.Global, ast.Nonlocal)) and owner is not None:
                    declarations.setdefault(owner, []).append(node)
                elif isinstance(node, ast.Import):
                    info["import_nodes"].append(node)
                    for alias in node.names:
                        bound = alias.asname or alias.name.split(".")[0]
                        info["imports"][bound] = ("module", alias.name if alias.asname else bound)
                        info["qualnames"][bound] = alias.name if alias.asname else bound
                elif isinstance(node, ast.ImportFrom):
                    info["import_nodes"].append(node)
                    if node.module and not node.level:
                        for alias in node.names:
                            info["imports"][alias.asname or alias.name] = self._member(node.module, alias.name)
                            info["qualnames"][alias.asname or alias.name] = f"{node.module}.{alias.name}"
                pending.extend(
                    (child, outer, owner)
                    for child in ast.iter_child_nodes(node)
                    if isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case))
                )
            info["bare_conftest"] = any(
                name == "conftest" or name.startswith("conftest.") for name in info["qualnames"].values()
            )
            for fn, names in declarations.items():
                written = {n.id for n in _own_body(fn) if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)}
                for decl in names:
                    rebound = written.intersection(decl.names)
                    if isinstance(decl, ast.Global):
                        info["rebound_globals"].update(rebound)
                    else:
                        outer = fn.roam_enclosing
                        while outer is not None and rebound:
                            outer.roam_rebound = getattr(outer, "roam_rebound", set()) | rebound
                            outer = outer.roam_enclosing
            info["module"] = self._pseudo_function("<module>", tree.body, tree)
        self._files[path] = info
        return info

    @staticmethod
    def _pseudo_function(name, body, node, args=None):
        """A ``def`` standing for module-level code or a lambda body, analysed like a function."""
        empty = ast.arguments(posonlyargs=[], args=[], vararg=None, kwonlyargs=[], kw_defaults=[], kwarg=None)
        fn = ast.FunctionDef(name=name, args=args or empty, body=body, decorator_list=[], returns=None)
        fn.lineno, fn.col_offset = getattr(node, "lineno", 0), getattr(node, "col_offset", -1)
        fn.type_params = []
        return fn

    def writes_environment(self, path):
        """Whether the module at *path* may write the environment; an unreadable one may."""
        if path not in self._environment_writes:
            info = self.file(path)
            self._environment_writes[path] = info is None or _writes_environment(tuple(ast.walk(info["tree"])))
        return self._environment_writes[path]

    def _module_effects(self, path):
        """Cache import and process facts even after the test's tree is released."""
        if path not in self._effects:
            info = self.file(path)
            effects = None
            if info is not None:
                tree, imports = info["tree"], info["import_nodes"]
                loads, plugins = self._loads(tree, imports, path)
                effects = {
                    "loads": loads,
                    "dynamic": tree.roam_dynamic_fixtures,
                    # An imported fixture or base class may request a fixture
                    # the local class/fixture walk could not see.
                    "requested": frozenset(
                        param.arg
                        for defs in info["functions"].values()
                        for fn in defs
                        for param in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)
                    ),
                    "marks": _fixture_marks(tree),
                    "plugins": plugins,
                    "launches": _launches(tree, imports, info["qualnames"]),
                }
            self._effects[path] = effects
        return self._effects[path]

    def _loads(self, tree, imports, path):
        """Project modules *tree* imports (with their packages) and names in ``pytest_plugins``.

        A ``pytest_plugins`` value that is not a literal loads an unknown module: ``None``.
        """
        module = _python_module_name(path) or ""
        package = module if path.replace("\\", "/").endswith("/__init__.py") else module.rpartition(".")[0]
        names, plugins = set(), set()
        for node in imports:
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parts = package.split(".") if package else []
                    parts = parts[: len(parts) - (node.level - 1)] if node.level - 1 <= len(parts) else []
                    base = ".".join([*parts, *([base] if base else [])])
                names.add(base)
                names.update(f"{base}.{alias.name}" if base else alias.name for alias in node.names)
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else []
            if not any(isinstance(t, ast.Name) and t.id == "pytest_plugins" for t in targets):
                continue
            value = node.value
            items = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
            for item in items:
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    plugins.add(item.value)
                else:
                    plugins = None
                    break
            if plugins is None:
                break

        def local(modules):  # importing ``a.b`` runs ``a`` first
            parts = [m.split(".") for m in modules]
            dotted = {".".join(p[:i]) for p in parts for i in range(1, len(p) + 1)}
            return {self.module_paths[m] for m in dotted if m in self.module_paths}

        return local(names), None if plugins is None else local(plugins)

    def _conftest_imports(self, path):
        """Split eager imports from imports inside ordinary module-level fixtures.

        Keep import *sites* separate. The same package can also be loaded
        eagerly or by another fixture. Decorator aliases, stacked decorators,
        hooks and unknown options retain the original conservative behavior.
        """
        if path in self._fixture_imports:
            return self._fixture_imports[path]
        info = self.file(path)
        tree = info["tree"]
        imports = info["import_nodes"]
        deferred = {}
        sites = set()
        for fn in tree.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or len(fn.decorator_list) != 1:
                continue
            decorator = fn.decorator_list[0]
            if isinstance(decorator, ast.Call) and not decorator.args and not decorator.keywords:
                decorator = decorator.func
            if self.qualname(decorator, path) != "pytest.fixture":
                continue
            local = [node for node in fn.body if isinstance(node, (ast.Import, ast.ImportFrom))]
            if local:
                deferred[(path, fn.lineno, fn.col_offset)] = fn.name, self._loads(tree, local, path)[0]
                sites.update(local)
        eager = self._loads(tree, [n for n in imports if n not in sites], path)[0]
        self._fixture_imports[path] = eager, deferred
        return eager, deferred

    def loaded_effects(self, path, conftests, active=None):
        """Return whether loaded code launches, and the paths to check for environment writes.

        The code is the conftests that apply, the modules named in their or
        the test's ``pytest_plugins`` (read like conftests), and the project
        modules any of these import, followed up to ``_LOADED_DEPTH`` import
        hops.  The package that owns the registry is production code and is
        not followed.  An environment write anywhere there counts like one in
        the test; a process start in any loaded module, test-side helpers
        included, keeps possible reach, as its argv is not read there (code
        run on import, a method of a class defined there).  An unreadable module or plugin list may do
        either.  Neither ever proves coverage.
        """
        launches = False
        seen = {path}
        frontier = []
        dormant = set()
        for start in (path, *conftests):
            info = self._module_effects(start)
            if info is None or info["plugins"] is None:
                return True, ()
            seen.add(start)
            loads = info["loads"]
            if active is not None:
                if info["dynamic"]:
                    return self.loaded_effects(path, conftests)
                if start != path:
                    eager, deferred = self._conftest_imports(start)
                    loads = set(eager)
                    for key, (name, paths) in deferred.items():
                        if key in active:
                            loads.update(paths)
                        elif paths:
                            dormant.add(name)
            frontier += [*loads, *info["plugins"]]
        for _depth in range(_LOADED_DEPTH):
            following = []
            for module in frontier:
                if module in seen or (_python_module_name(module) or "").split(".")[0] in self.programs:
                    continue
                seen.add(module)
                info = self._module_effects(module)
                if info is None or info["plugins"] is None:
                    return True, ()
                marks, computed = info["marks"]
                if dormant and (
                    info["dynamic"]
                    or computed
                    or not dormant.isdisjoint(marks)
                    or not dormant.isdisjoint(info["requested"])
                ):
                    return self.loaded_effects(path, conftests)
                launches |= info["launches"]
                following += [*info["loads"], *info["plugins"]]
            frontier = following
        return launches, seen

    def release(self, path):
        """Drop a processed test module's trees; a later reference parses it again.

        Shared helpers (``conftest.py``, ``helpers.py``) stay cached.
        """
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        if not (name.startswith("test_") or name.endswith("_test.py")):
            return
        self._files.pop(path, None)
        self._summaries.pop(path, None)
        self._facts.pop(path, None)

    def _member(self, module, name):
        if f"{module}.{name}" in self.module_paths:
            return ("module", f"{module}.{name}")
        path = self.module_paths.get(module)
        if path is None:
            return None
        if (path, name) in self.registries:
            return ("registry", (path, name))
        return ("function", (path, name))

    def target(self, expr, path):
        """Binding of a Name / Attribute chain in *path*, else None."""
        if not isinstance(expr, (ast.Name, ast.Attribute)):
            return None
        info = self.file(path)
        if info is None:
            return None
        if isinstance(expr, ast.Name):
            if (path, expr.id) in self.registries:
                return ("registry", (path, expr.id))
            if expr.id in info["functions"]:
                return ("function", (path, expr.id))
            return info["imports"].get(expr.id)
        if isinstance(expr, ast.Attribute):
            if isinstance(expr.value, ast.Name) and expr.value.id in _SKIP_PARAMS:
                return ("function", (path, expr.attr)) if expr.attr in info["functions"] else None
            base = self.target(expr.value, path)
            if base and base[0] == "module":
                return self._member(base[1], expr.attr)
        return None

    def qualname(self, expr, path):
        """Dotted name of an imported object (``subprocess.run``), else None."""
        if isinstance(expr, ast.Name):
            info = self.file(path)
            return info["qualnames"].get(expr.id) if info else None
        if isinstance(expr, ast.Attribute):
            base = self.qualname(expr.value, path)
            return f"{base}.{expr.attr}" if base else None
        return None

    def _has_process_bindings(self, path):
        info = self.file(path)
        return info is not None and not _PROCESS_PREFIXES.isdisjoint(info["qualnames"].values())

    def is_registry(self, expr, path):
        """The registry itself or a view of it (``sorted(R)``, ``R.items()``)."""
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Attribute) and expr.func.attr in ("items", "keys", "values"):
                return self.is_registry(expr.func.value, path)
            return any(self.is_registry(a, path) for a in expr.args)
        t = self.target(expr, path)
        return bool(t and t[0] == "registry")

    def is_lookup(self, expr, path):
        """``R[k]`` / ``dict(R)[k]`` / ``R.get(k)``: a key lookup, not iteration."""
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "dict":
            return any(self.is_lookup(a, path) for a in expr.args)
        t = self.target(expr, path)
        return bool(t and t[0] == "registry")

    def _definition(self, t):
        """Follow a ``function`` binding through re-exports to its ``def``, else None."""
        for _ in range(5):
            if not (t and t[0] == "function"):
                return None
            info = self.file(t[1][0])
            if info is None:
                return None
            if t[1][1] in info["functions"]:
                return t
            t = info["imports"].get(t[1][1])
        return None

    def dispatcher(self, t):
        if not (t and t[0] == "function"):
            return False
        d = self.definition(t)
        return t[1] in self.flood or bool(d and d[1] in self.flood)

    def _readable(self, t):
        """The ``def`` behind *t* when its body may decide keys (reaches a registry or is test-side)."""
        d = self.definition(t)
        if d and (self.dispatcher(t) or self._is_test(d[1][0])):
            return d
        if d:
            if d not in self._registry_readers:
                self._registry_readers[d] = any(
                    (isinstance(node, ast.Subscript) and self.is_lookup(node.value, d[1][0]))
                    or (
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "get"
                        and self.is_lookup(node.func.value, d[1][0])
                    )
                    for fn in self._defs(d)
                    for node in _own_body(fn)
                )
            if self._registry_readers[d]:
                return d
        return None

    def _defs(self, d):
        info = self.file(d[1][0])
        return info["functions"].get(d[1][1], []) if info else []

    def _click_kind(self, t):
        """``"group"`` / ``"command"`` for a click object that reaches a registry, else None."""
        if not self.dispatcher(t):
            return None
        d = self.definition(t)
        if d is None:
            return "group"
        text = " ".join(ast.unparse(dec) for fn in self._defs(d) for dec in fn.decorator_list)
        if "group" in text:
            return "group"
        return "command" if "command" in text else None

    def arity(self, t):
        """``{option: words consumed}`` declared on the click group behind *t*."""
        d = self.definition(t)
        if d is None:
            return self.group_arity()
        if d[1] not in self._arity:
            arity = {}
            for fn in self._defs(d):
                arity.update(_declared_options(fn.decorator_list))
            self._arity[d[1]] = arity
        return self._arity[d[1]]

    def group_arity(self):
        """Options of the package's command-line group: what ``python -m <package>`` runs.

        Without a ``__main__`` module, every click group in the flood.
        """
        if self._group_arity is None:
            self._group_arity = {}
            groups = []
            for package in sorted(self.programs):
                main = self.module_paths.get(f"{package}.__main__")
                info = self.file(main) if main else None
                groups += [t for t in (info["imports"].values() if info else ()) if self.click_kind(t) == "group"]
            if not groups:
                # Many symbols can map to the same module. Read it once
                # on success. A failed read is retryable at the next symbol.
                probes = {}
                for key in sorted(self.flood):
                    path = key[0]
                    if path not in probes:
                        try:
                            probes[path] = "group(" in (self.root / path).read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            continue
                    target = ("function", key)
                    if probes[path] and self.click_kind(target) == "group":
                        groups.append(target)
            for t in groups:
                self._group_arity.update(self.arity(t))
        return self._group_arity

    # -- reach --------------------------------------------------------------

    def reach_root(self, path, name):
        """Reach of every test, fixture or setup hook named *name* in *path*; None: module-level code."""
        reach = _Reach()
        info = self.file(path)
        if info is None:
            return reach
        roots = [info["module"]] if name is None else [fn for fn in info["functions"].get(name, ()) if _is_root(fn)]
        for fn in roots:
            reach.update(self._root_reach(fn, path))
        return reach

    def fixture_reach(self, path, conftests, active=None):
        """Reach of the conftest fixtures that run with *path*'s tests: requested by name or ``usefixtures``, or autouse.

        Each test resolves a name as pytest resolves it: its class bodies
        (and their same-module bases) first, then the test module, then the
        conftests from the nearest folder out; a fixture that requests its
        own name also runs the one it overrides.  Only fixtures a test reaches
        add their requests, and a name ``parametrize`` binds directly (not
        ``indirect``) replaces the fixture.  Fixtures in the test module are
        read as its own roots already.
        """
        reach = _Reach()
        info = self.file(path)
        if info is None:
            reach.any = True
            return reach

        def fixture_scope(node):
            found = _scope_fixtures(node.body)
            autouse = tuple(name for name, fns in found.items() if any(map(_autouse, fns)))
            return found, autouse

        conftest_scopes = []  # (path, (fixtures, autouse names)), nearest first
        for p in sorted(conftests, key=lambda c: -c.replace("\\", "/").count("/")):
            if p not in self._conftest_fixtures:
                conftest_info = self.file(p)
                self._conftest_fixtures[p] = fixture_scope(conftest_info["module"]) if conftest_info else None
            scope = self._conftest_fixtures[p]
            if scope is None:
                reach.any = True
                continue
            conftest_scopes.append((p, scope))
        marked, computed = _fixture_marks(info["tree"])
        if computed:
            reach.any = True  # a fixture named by a computed value may be any of them
        classes = {n.name: n for n in info["module"].body if isinstance(n, ast.ClassDef)}
        local_scopes = {}

        def class_scopes(cls, seen=()):
            if cls not in local_scopes:
                local_scopes[cls] = fixture_scope(cls)
            yield (None, local_scopes[cls])
            for base in cls.bases:
                if isinstance(base, ast.Name) and base.id in classes and base.id not in seen:
                    yield from class_scopes(classes[base.id], (*seen, cls.name))

        def tests(body, outer):
            for node in body:
                if isinstance(node, ast.ClassDef):
                    yield from tests(node.body, [*class_scopes(node), *outer])
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                    yield node, outer

        module_scope = [(None, fixture_scope(info["module"]))]
        run = {}  # (path, lineno, col) -> (fn, path): conftest fixtures some test runs
        for test, outer in tests(info["module"].body, module_scope):
            scopes = [*outer, *conftest_scopes]
            decorators = [*test.decorator_list, *getattr(test, "roam_class_decorators", [])]
            blocked = _direct_parameters(decorators)
            todo = (_requested(test) | marked) - blocked
            todo |= {name for _p, (_found, autouse) in scopes for name in autouse}
            done = set(blocked)
            while todo:
                name = todo.pop()
                done.add(name)
                for p, (found, _autouse_names) in scopes:
                    fns = found.get(name, ())
                    if not fns:
                        continue
                    if p is not None:
                        for fn in fns:
                            run[(p, fn.lineno, fn.col_offset)] = (fn, p)
                    requested = set().union(*map(_requested, fns))
                    todo |= requested - done - {name}
                    if name not in requested:
                        break
        if active is not None:
            active.update(run)
        for fn, p in run.values():
            reach.update(self._root_reach(fn, p))
        return reach

    def _root_reach(self, fn, path):
        reach = _Reach()
        summary = self._summary(fn, path, root=True)
        reach.update(summary.reach)
        for mode, seq, arity in summary.pending:
            for bound in self._substitute(seq, {}):  # an unbound parameter is unresolved
                self._evaluate(mode, bound, arity, reach)
        return reach

    def _summary(self, fn, path, root=False):
        summaries = self._summaries.setdefault(path, {})
        key = (fn.lineno, fn.col_offset, root)
        if key not in summaries:
            summaries[key] = _Summary()  # recursion: the outer frame covers it
            summaries[key] = self._summarize(fn, path, root)
        return summaries[key]

    def _events(self, ctx):
        fn = ctx.get("fn")
        if fn is None:
            return {}
        path = ctx["path"]
        by_location = self._facts.setdefault(path, {})
        key = (fn.lineno, fn.col_offset)
        if key not in by_location:
            facts = _function_facts(fn, ctx.pop("body_parents", None))
            for name in getattr(fn, "roam_rebound", ()):  # a nested scope may rebind it at any call
                facts.setdefault(name, []).append(("opaque", None, None))
            by_location[key] = facts
            fn.roam_global_names = {
                name for node in _own_body(fn) if isinstance(node, ast.Global) for name in node.names
            }
        return by_location[key]

    def _enclosing(self, name, ctx):
        outer = ctx.get("enclosing")
        if outer is not None:
            self._events(ctx)
            if name in getattr(ctx["fn"], "roam_global_names", ()):
                return None
        return outer

    def _context(self, fn, path, root):
        decorators = [*fn.decorator_list, *getattr(fn, "roam_class_decorators", [])]
        args = fn.args
        params = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
        params |= {a.arg for a in (args.vararg, args.kwarg) if a}
        return {
            "path": path,
            "fn": fn,
            "enclosing": getattr(fn, "roam_enclosing", None),
            "params": params,
            "parametrized": _parametrize_bindings(decorators) if root else {},
            "root": root,
        }

    @staticmethod
    def _module_context(path):
        return {"path": path, "params": set(), "parametrized": {}, "root": False}

    def _summarize(self, fn, path, root):
        ctx = self._context(fn, path, root)
        test_side = self._is_test(path)
        process_bindings = test_side and self._has_process_bindings(path)
        bare_conftest = test_side and self.file(path)["bare_conftest"]
        summary = _Summary()
        invoked, called = self._invoked_calls(fn, ctx)
        registry_loops = []

        def add(mode, seqs, arity=None):
            for seq in seqs:
                self._settle(mode, seq, arity, summary, test_side)

        for node in _own_body(fn):
            ctx["site"] = node
            if isinstance(node, (ast.For, ast.AsyncFor)) and self.is_registry(node.iter, path):
                registry_loops.append(node)
            elif (
                isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and self.is_lookup(node.value, path)
            ):
                add("read", [(_slot(self.words(node.slice, ctx)),)])
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "get" and self.is_lookup(func.value, path):
                if node.args:
                    add("read", [(_slot(self.words(node.args[0], ctx)),)])
                continue
            qualname = self.qualname(func, path) if process_bindings else None
            if test_side and qualname in _PROCESS_OPAQUE:
                summary.reach.any = True
                continue
            if test_side and qualname in _PROCESS_CALLS:
                command = [*node.args[:1], *(k.value for k in node.keywords if k.arg in ("args", "cmd"))][:1]
                text = qualname not in _PROCESS_VARARGS and command and self._is_text(command[0], ctx)
                if _shell_launch(node, qualname) or text:
                    # A shell may run any program or skip the one it names (``false &&``, functions,
                    # quoting, PATH=, $(...)): its string is never read, neither to prove nor exclude.
                    summary.reach.any = True
                    continue
                trusted = not (self.writes_environment(path) or _names_environment(node, qualname))
                add("exec" if trusted else "exec_env", self._process_seqs(node, qualname, ctx))
                continue
            if test_side and isinstance(func, ast.Name) and self._launcher_alias(func.id, ctx):
                summary.reach.any = True  # ``run = subprocess.run``: the launch is not read
                continue
            t = self.target(func, path)
            if self.click_kind(t) == "group":  # cli([...])
                add("argv", self._argv_seqs(_invocation_args(node)[:1], ctx), self.arity(t))
                continue
            if isinstance(func, ast.Attribute) and func.attr == "main":
                group = self.target(func.value, path)
                if self.click_kind(group):  # cli.main([...])
                    add("argv", self._argv_seqs(_invocation_args(node)[:1], ctx), self.arity(group))
                    continue
            d = self.readable(t)
            if d:
                promoted = id(node) in invoked
                self._call(node, d, isinstance(func, ast.Attribute), ctx, summary, promoted, test_side)
                continue
            if bare_conftest and self._possible_conftest_call(node, ctx, summary, id(node) in invoked):
                continue
            if "invoke" not in (func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")):
                continue
            for i, arg in enumerate(node.args):
                group = self.target(arg, path)
                kind = self.click_kind(group)
                if kind:  # runner.invoke(cli, [...])
                    argv = self._argv_seqs(_invocation_args(node, i + 1)[:1], ctx)
                    if kind == "group":
                        add("argv", argv, self.arity(group))
                    else:
                        add("args", argv)
                    break

        if test_side:
            self._escapes(fn, path, called, summary.reach, process_bindings)

        # ``for name, (mod, fn) in R.items(): getattr(import_module(mod), fn)()``
        # calls the entry itself; ``mod.replace(".", "/")`` only reads it.
        for loop in registry_loops if test_side else ():
            loop_names = {n.id for n in ast.walk(loop.target) if isinstance(n, ast.Name)}
            for node in _walk_own_body(loop):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if (isinstance(func, ast.Name) and func.id in loop_names) or (
                    isinstance(func, (ast.Call, ast.Subscript))
                    and any(isinstance(n, ast.Name) and n.id in loop_names for n in ast.walk(func))
                ):
                    summary.reach.every = True
        return summary

    def _escapes(self, fn, path, called, reach, process_bindings):
        """Launchers and test code that run later, or elsewhere, than where they are named.

        A launcher passed on or aliased (``run = subprocess.run``,
        ``partial(subprocess.run, ...)``), a test-side function passed as a
        value (a callback) and a lambda body may each run: their reach is
        possible, never proven.
        """
        for node in chain((fn,), _own_body(fn)):
            for child in fn.roam_lambdas.get(node, ()):
                if not hasattr(child, "roam_def"):
                    child.roam_def = self._pseudo_function("<lambda>", [ast.Return(child.body)], child, child.args)
                    child.roam_def.roam_enclosing = fn
                self._fold_possible(self._summary(child.roam_def, path), reach)
            if id(node) in called or not isinstance(node, (ast.Name, ast.Attribute)):
                continue
            if not isinstance(node.ctx, ast.Load):
                continue
            if process_bindings and self.qualname(node, path) in _PROCESS_CALLS:
                reach.any = True
                continue
            d = self.definition(self.target(node, path))
            if d and self._is_test(d[1][0]):
                for callee in self._defs(d):
                    if callee is not fn:
                        self._fold_possible(self._summary(callee, d[1][0]), reach)

    def _possible_conftest_call(self, call, ctx, summary, promoted):
        """A bare import can bind to tests/conftest.py under pytest's import path.

        Preserve the actual arguments, including aliases. Python's import
        path is runtime state, so even a literal command is only possible.
        """
        path = ctx["path"]
        name = self.qualname(call.func, path)
        if not name or not name.startswith("conftest."):
            return False
        found = False
        for source in _applying_conftests(path, self._conftest_paths):
            d = self.readable(("function", (source, name.removeprefix("conftest."))))
            if d:
                sub = _Summary()
                self._call(call, d, False, ctx, sub, promoted, True)
                self._fold_possible(sub, summary.reach)
                found = True
        return found

    def _fold_possible(self, sub, reach):
        """Add what *sub* reaches as possible reach: it may run, with unknown arguments."""
        possible = _Reach()
        possible.update(sub.reach)
        for mode, seq, arity in sub.pending:
            for bound in self._substitute(seq, {}):
                self._evaluate(mode, bound, arity, possible)
        reach.may |= possible.run | possible.may
        reach.any |= possible.any or possible.every
        reach.unrelated |= possible.unrelated

    def _launcher_alias(self, name, ctx):
        """Whether *name* is bound to an expression naming a process launcher."""
        sources = list(self._global_sources(name, ctx) or ())
        if self._has_process_bindings(ctx["path"]):
            sources.extend((v, ctx) for k, v, _f in self._events(ctx).get(name, ()) if k == "assign")
        return any(
            isinstance(n, (ast.Name, ast.Attribute)) and self.qualname(n, c["path"]) in _PROCESS_CALLS
            for v, c in sources
            if self._has_process_bindings(c["path"])
            for n in ast.walk(v)
        )

    def _loop_exit_state(self, iterable, ctx):
        return _loop_exit_state(iterable, ctx.get("site"), lambda call: self._may_stop(call, ctx["path"]))

    def _may_stop(self, call, path, depth=0):
        """Whether *call* may end the test without failing it: a skip, an exit, or a helper that does."""
        func = call.func
        if (self.qualname(func, path) or ast.unparse(func)) in _TERMINATORS:
            return True
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            if func.value.id in _SKIP_PARAMS and func.attr in _SELF_TERMINATORS:
                return True
        d = self.definition(self.target(func, path))
        if depth >= 3 or d is None or not self._is_test(d[1][0]):
            return False
        if d not in self._stops:
            self._stops[d] = False  # recursion: the outer frame decides
            self._stops[d] = any(
                isinstance(n, ast.Call) and self._may_stop(n, d[1][0], depth + 1)
                for callee in self._defs(d)
                for n in _own_body(callee)
            )
        return self._stops[d]

    def _invoked_calls(self, fn, ctx):
        """Calls whose result is itself run: ``f(...)()``, ``f(...).main()``, ``invoke(f(...))``."""
        out = set()
        called = set()
        # The binding analysis may request parents while inspecting these
        # calls. Collect them on the first walk and keep them only in this
        # summary context. Never attach a parent map to its owning AST.
        parents = None
        if not hasattr(fn, "roam_body"):
            parents = ctx["body_parents"] = {}
        for node in _own_body(fn, parents):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            called.add(id(func))
            if isinstance(func, ast.Call):
                out.add(id(func))
            if isinstance(func, ast.Attribute) and func.attr in ("main", "invoke", "__call__"):
                if isinstance(func.value, ast.Call):
                    out.add(id(func.value))
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if "invoke" in name and node.args:
                first = node.args[0]
                if isinstance(first, ast.Call):
                    out.add(id(first))
                elif isinstance(first, ast.Name):
                    for kind, value, _flag in self._events(ctx).get(first.id, ()):
                        if kind == "assign" and isinstance(value, ast.Call):
                            out.add(id(value))
        return out, called

    def _call(self, call, d, via_attribute, ctx, summary, promoted, test_side):
        """Follow a call into a helper or dispatcher with its parameters bound."""
        for fn in self._defs(d):
            sub = self._summary(fn, d[1][0])
            summary.reach.update(sub.reach)
            if not sub.pending:
                continue
            binding = self._bind(call, fn, via_attribute, ctx, d[1][0])
            for mode, seq, arity in sub.pending:
                if promoted and mode == "read":
                    mode = "run"
                for bound in self._substitute(seq, binding):
                    self._settle(mode, bound, arity, summary, test_side)

    def _settle(self, mode, seq, arity, summary, test_side):
        """Evaluate a template once no parameter is left; keep reads for a caller that may run them.

        Unknown production keys survive to the caller as possible reach.
        """
        if isinstance(arity, dict):
            arity = tuple(sorted(arity.items()))
        if mode == "read" or _has_refs(seq):
            key = (mode, seq, arity)
            if len(summary.pending) < _MAX_PENDING:
                summary.pending[key] = None
                return
            seq = self._substitute(seq, {})[0]
        self._evaluate(mode, seq, arity, summary.reach)

    def _evaluate(self, mode, seq, arity, reach):
        arity = dict(arity) if arity is not None else None
        if mode == "argv":
            _reach_argv(seq, arity, True, reach)
        elif mode == "args":
            for values, _o, _s in seq:
                reach.argument(values)
        elif mode in ("exec", "exec_env"):
            trusted = mode == "exec"
            _reach_exec(seq, reach, self.programs, self.modules, self.group_arity(), 0, self.dispatch_modules, trusted)
        else:  # "read" only inspects the entry; "run" runs it
            values = frozenset().union(*(v for v, _o, _s in seq))
            single = len(seq) == 1 and not seq[0][1] and not seq[0][2]
            reach.key(values, mode == "run" and single)

    # -- binding ------------------------------------------------------------

    def _bind(self, call, fn, via_attribute, ctx, callee_path):
        """``{param: binding}`` for *call* into *fn*; defaults bind in the callee's module."""
        args = fn.args
        positional = [a.arg for a in (*args.posonlyargs, *args.args)]
        if via_attribute and positional and positional[0] in _SKIP_PARAMS:
            positional = positional[1:]
        binding, extra = {}, []
        for i, arg in enumerate(call.args):
            if isinstance(arg, ast.Starred):
                for name in positional[i:]:
                    binding[name] = None
                extra.append(arg)
                break
            if i < len(positional):
                binding[positional[i]] = ("expr", arg, ctx)
            else:
                extra.append(arg)
        if args.vararg:
            binding[args.vararg.arg] = ("var", extra, ctx)
        for kw in call.keywords:
            if kw.arg is not None:
                binding[kw.arg] = ("expr", kw.value, ctx)
        module_ctx = self._module_context(callee_path)
        for arg, default in zip(reversed([*args.posonlyargs, *args.args]), reversed(args.defaults)):
            binding.setdefault(arg.arg, ("expr", default, module_ctx))
        for arg, default in zip(args.kwonlyargs, args.kw_defaults):
            if default is not None:
                binding.setdefault(arg.arg, ("expr", default, module_ctx))
        return binding

    def _bound_words(self, name, binding):
        b = binding.get(name)
        if b is None:
            return {_UNKNOWN}
        kind, value, ctx = b
        if kind == "expr":
            return self.words(value, ctx)
        words = set().union(set(), *(self.words(x, ctx) for x in value))
        return words if len(value) == 1 else _one_of(words)

    def _bound_seqs(self, name, binding):
        b = binding.get(name)
        if b is None:
            return [(_slot({_UNKNOWN}, splice=True),)]
        kind, value, ctx = b
        return self.seqs(value, ctx) if kind == "expr" else self._seq_of(value, ctx)

    def _substitute(self, seq, binding):
        """Alternatives of *seq* with its parameters replaced by what *binding* passes."""
        out = [()]
        for values, optional, splice in seq:
            refs = [v for v in values if isinstance(v, _Ref)]
            if not refs:
                out = _concat(out, [((values, optional, splice),)])
                continue
            plain = values - set(refs)
            if splice and len(refs) == 1 and refs[0].seq and not plain:
                alternatives = self._bound_seqs(refs[0].name, binding)
                if optional:
                    alternatives = [tuple((v, True, s) for v, _o, s in alt) for alt in alternatives]
                out = _concat(out, alternatives)
                continue
            words = set(plain)
            for ref in refs:
                words |= self._bound_words(ref.name, binding)
            if _one_of(plain) and _EACH not in plain:
                words = _one_of(words)  # a caller's loop does not make this slot's other values each run
            out = _concat(out, [(_slot(words, optional, splice),)])
        return out

    def _substitute_words(self, values, binding):
        out = {v for v in values if not isinstance(v, _Ref)}
        for ref in values - out:
            out |= self._bound_words(ref.name, binding)
        return out

    def _returns(self, call, ctx):
        """``[(return_exprs, callee_ctx, binding)]`` of a test-side helper call, else None."""
        d = self.definition(self.target(call.func, ctx["path"]))
        if d is None or not self._is_test(d[1][0]):
            return None
        out = []
        for fn in self._defs(d):
            key = (d[1][0], fn.lineno, fn.col_offset)
            returns = [n.value for n in _own_body(fn) if isinstance(n, ast.Return) and n.value is not None]
            if key in self._returning or not returns:
                continue
            binding = self._bind(call, fn, isinstance(call.func, ast.Attribute), ctx, d[1][0])
            out.append((key, returns, self._context(fn, d[1][0], False), binding))
        return out or None

    # -- values -------------------------------------------------------------

    def _param(self, name, ctx, seq):
        return {_UNKNOWN} if ctx["root"] else {_Ref(name, seq)}

    def words(self, e, ctx, seen=frozenset()):
        """Values one argv word may take."""
        if isinstance(e, ast.Constant):
            if isinstance(e.value, str):
                return {e.value}
            return set() if e.value is None else {str(e.value)}
        if isinstance(e, (ast.List, ast.Tuple, ast.Set)):
            return _one_of(set().union(set(), *(self.words(x, ctx, seen) for x in e.elts)))
        if isinstance(e, ast.Starred):
            return self.elements(e.value, ctx, seen)
        if isinstance(e, ast.Dict):
            return _one_of(set().union(set(), *(self.words(k, ctx, seen) for k in e.keys if k is not None)))
        if isinstance(e, ast.Name):
            return self._name_words(e.id, ctx, seen)
        if isinstance(e, ast.Subscript):  # one item of a container
            return {_UNKNOWN if v is _EVERY else v for v in self.elements(e.value, ctx, seen)}
        if isinstance(e, ast.Attribute):
            return {_PYTHON} if self.qualname(e, ctx["path"]) == "sys.executable" else {_UNKNOWN}
        if isinstance(e, ast.IfExp):
            return _one_of(self.words(e.body, ctx, seen) | self.words(e.orelse, ctx, seen))
        if isinstance(e, ast.BoolOp):
            return _one_of(set().union(*(self.words(v, ctx, seen) for v in e.values)))
        if isinstance(e, ast.BinOp):
            if isinstance(e.op, ast.Div):
                return {_PATH}
            if isinstance(e.op, ast.Add):
                left = _one_of(self.words(e.left, ctx, seen))
                right = _one_of(self.words(e.right, ctx, seen))
                if isinstance(e.left, (ast.List, ast.Tuple)) or isinstance(e.right, (ast.List, ast.Tuple)):
                    return left | right
                if all(isinstance(v, str) for v in left | right) and len(left) * len(right) <= _MAX_ALTERNATIVES:
                    return {a + b for a in left for b in right}
            return {_UNKNOWN}
        if isinstance(e, ast.JoinedStr):
            return self._fstring_words(e, ctx, seen)
        if isinstance(e, ast.Call):
            name = ast.unparse(e.func)
            qualname = self.qualname(e.func, ctx["path"]) or name
            if name in ("list", "tuple", "sorted", "set", "frozenset", "reversed"):
                return set().union(set(), *(self.elements(a, ctx, seen) for a in e.args))
            if qualname == "shutil.which" and e.args:
                return self.words(e.args[0], ctx, seen)
            if qualname in _PATH_CALLS or name.endswith("Path") or qualname.startswith("os.path."):
                values = _one_of(set().union(set(), *(self.words(a, ctx, seen) for a in e.args[:1])))
                return values if values and all(isinstance(v, str) for v in values) else {_PATH}
            returns = self._returns(e, ctx)
            if returns is not None:
                return self._returned(returns, lambda r, c: self.words(r, c), self._substitute_words, set.union)
        return {_UNKNOWN}

    def _fstring_words(self, e, ctx, seen):
        texts = [""]
        for v in e.values:
            values = {str(v.value)} if isinstance(v, ast.Constant) else _one_of(self.words(v.value, ctx, seen))
            if not all(isinstance(x, str) for x in values) or len(texts) * len(values) > _MAX_ALTERNATIVES:
                head = str(e.values[0].value) if isinstance(e.values[0], ast.Constant) else ""
                # f"--root={path}" is an option with its value
                return {head} if head.startswith("--") and head.endswith("=") else {_UNKNOWN}
            texts = [a + b for a in texts for b in values]
        return set(texts)

    def _returned(self, returns, value_of, substitute, merge):
        out = None
        for key, exprs, callee_ctx, binding in returns:
            self._returning.add(key)
            try:
                for r in exprs:
                    part = substitute(value_of(r, callee_ctx), binding)
                    out = part if out is None else merge(out, part)
            finally:
                self._returning.discard(key)
        return out

    def elements(self, e, ctx, seen=frozenset()):
        """Values one item of the iterable *e* may take."""
        if self.is_registry(e, ctx["path"]):
            return {_EVERY}
        if isinstance(e, (ast.List, ast.Tuple, ast.Set)):
            return self.words(e, ctx, seen)
        if isinstance(e, ast.Dict):
            return self.words(e, ctx, seen)
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add):
            return self.elements(e.left, ctx, seen) | self.elements(e.right, ctx, seen)
        if isinstance(e, ast.Call):
            name = ast.unparse(e.func)
            if name in ("list", "tuple", "sorted", "set", "frozenset", "reversed") and e.args:
                return self.elements(e.args[0], ctx, seen)
            if isinstance(e.func, ast.Attribute) and e.func.attr in ("items", "keys", "values") and not e.args:
                return self.elements(e.func.value, ctx, seen)
            returns = self._returns(e, ctx)
            if returns is not None:
                return self._returned(returns, lambda r, c: self.elements(r, c), self._substitute_words, set.union)
            return {_UNKNOWN}
        if isinstance(e, ast.Name):
            return self._name_values(e.id, ctx, seen, self.elements, seq=True)
        return {_UNKNOWN}

    def _name_words(self, name, ctx, seen):
        return self._name_values(name, ctx, seen, self.words, seq=False)

    def _name_values(self, name, ctx, seen, value_of, seq):
        """Values of *name* as a word (``value_of=words``) or as an iterable's item (``elements``)."""
        if name in seen:
            return {_UNKNOWN}
        seen = seen | {name}
        if name in ctx["parametrized"]:
            out = set()
            cases = ctx["parametrized"][name]
            for case in cases:
                if isinstance(case, tuple):  # ("iter", expr): each item is a case
                    out |= self.elements(case[1], ctx, seen) if not seq else {_UNKNOWN}
                else:
                    out |= _one_of(value_of(case, ctx, seen))
            items = [c for c in cases if not isinstance(c, tuple)]
            if len(cases) == 1 and isinstance(cases[0], tuple):
                container = self._literal_container(cases[0][1], ctx)
                items = list(container.elts) if container is not None else None
            if not seq and items is not None and self._distinct_items(items, ctx, seen):
                out.add(_EACH)  # every case runs
            return out
        events = self._events(ctx).get(name)
        if events:
            if not seq and len(events) == 1 and events[0][0] == "iter":
                container = self._literal_container(events[0][1], ctx)
                if container is not None and self._distinct_items(container.elts, ctx, seen):
                    values = _one_of(self.elements(container, ctx, seen))
                    exits, direct = self._loop_exit_state(events[0][1], ctx)
                    if exits:
                        values.add(_CONDITIONAL)
                        # Only a direct body statement before every possible exit
                        # establishes the first value; conditional sites may not run.
                        if direct and isinstance(container, (ast.List, ast.Tuple)) and container.elts:
                            first = self.words(container.elts[0], ctx, seen)
                            if len(first) == 1:
                                values |= {_Certain(v) for v in first if isinstance(v, str)}
                        return values
                    return values | {_EACH}  # every item runs
            out = set()
            for kind, value, _flag in events:
                if kind == "assign":
                    out |= value_of(value, ctx, seen)
                elif kind in ("iter", "unpack") and value_of == self.words:
                    out |= self.elements(value, ctx, seen)
                elif kind in ("append", "insert", "insert_any"):
                    out |= self.words(value, ctx, seen)
                elif kind == "extend":
                    out |= self.elements(value, ctx, seen)
                else:
                    out.add(_UNKNOWN)
            if name in ctx["params"]:
                out |= self._param(name, ctx, seq)
            return out if len(events) == 1 and name not in ctx["params"] else _one_of(out)
        if name in ctx["params"]:
            return self._param(name, ctx, seq)
        if self.is_registry(ast.Name(id=name), ctx["path"]):
            return {_EVERY} if seq else {_UNKNOWN}
        outer = self._enclosing(name, ctx)
        while outer is not None:
            enclosing = self._context(outer, ctx["path"], _is_root(outer))
            if name in self._events(enclosing) or name in enclosing["params"]:
                # A captured parameter is not the inner function's parameter.
                values = self._name_values(name, enclosing, seen - {name}, value_of, seq)
                return {_UNKNOWN if isinstance(v, _Ref) else v for v in values}
            outer = enclosing.get("enclosing")
        sources = self._global_sources(name, ctx)
        if sources is None:
            return {_UNKNOWN}
        return set().union(set(), *(value_of(v, c, seen) for v, c in sources))

    def _literal_container(self, e, ctx):
        """The list / tuple / set literal *e* is, or a name bound once to one, else None."""
        if isinstance(e, (ast.List, ast.Tuple, ast.Set)):
            return e
        if not isinstance(e, ast.Name) or e.id in ctx["params"]:
            return None
        events = self._events(ctx).get(e.id)
        if events is not None:
            sources = [value for kind, value, _flag in events if kind == "assign"] if len(events) == 1 else []
        else:
            sources = [v for v, _c in self._global_sources(e.id, ctx) or ()]
        if len(sources) == 1 and isinstance(sources[0], (ast.List, ast.Tuple, ast.Set)):
            return sources[0]
        return None

    def _distinct_items(self, items, ctx, seen):
        """Every item names at most one literal: iterating them runs each, not one of them."""
        for item in items:
            if isinstance(item, ast.Starred):
                return False
            strings = {v for v in self.words(item, ctx, seen) if isinstance(v, str)}
            if len(strings) > 1:
                return False
        return True

    def _global_sources(self, name, ctx):
        """Resolve enclosing assignments before module globals and imported names."""
        outer = self._enclosing(name, ctx)
        while outer is not None:
            enclosing = self._context(outer, ctx["path"], _is_root(outer))
            events = self._events(enclosing).get(name)
            if events or name in enclosing["params"]:
                if name not in enclosing["params"] and all(k == "assign" for k, _v, _f in events):
                    return [(v, enclosing) for _k, v, _f in events]
                return None  # a binding with unresolved contents shadows the global
            outer = enclosing.get("enclosing")
        return self._module_sources(ctx["path"], name)

    def _module_sources(self, path, name):
        info = self.file(path)
        if info and name in info["rebound_globals"]:
            return None  # a function rebinds it through ``global``
        if info and name in info["globals"]:
            ctx = self._module_context(path)
            return [(v, ctx) for v in info["globals"][name]]
        t = info["imports"].get(name) if info else None
        other = self.file(t[1][0]) if t and t[0] == "function" else None
        if other and t[1][1] in other["rebound_globals"]:
            return None
        if other and t[1][1] in other["globals"]:
            ctx = self._module_context(t[1][0])
            return [(v, ctx) for v in other["globals"][t[1][1]]]
        return None

    # -- argv sequences -------------------------------------------------------

    def _is_text(self, e, ctx, depth=0):
        if isinstance(e, ast.Constant):
            return isinstance(e.value, str)
        if isinstance(e, ast.JoinedStr):
            return True
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add):
            return self._is_text(e.left, ctx, depth) or self._is_text(e.right, ctx, depth)
        if isinstance(e, ast.Name) and depth < 4:
            events = self._events(ctx).get(e.id)
            if events:
                return all(k == "assign" and self._is_text(v, ctx, depth + 1) for k, v, _f in events)
            sources = None if e.id in ctx["params"] else self._global_sources(e.id, ctx)
            return bool(sources) and all(self._is_text(v, c, depth + 1) for v, c in sources)
        return False

    def _string_parts(self, e, ctx, depth=0):
        """Alternatives of a string expression as literal text and interpolated value sets."""
        if isinstance(e, ast.Constant) and isinstance(e.value, str):
            return [[e.value]]
        if isinstance(e, ast.JoinedStr):
            return [
                [str(v.value) if isinstance(v, ast.Constant) else frozenset(self.words(v.value, ctx)) for v in e.values]
            ]
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add):
            left, right = self._string_parts(e.left, ctx, depth), self._string_parts(e.right, ctx, depth)
            return [a + b for a in left for b in right][:_MAX_ALTERNATIVES]
        if isinstance(e, ast.Name) and depth < 4:
            events = self._events(ctx).get(e.id)
            if events and all(k == "assign" for k, _v, _f in events):
                return [p for _k, v, _f in events for p in self._string_parts(v, ctx, depth + 1)]
            sources = None if events or e.id in ctx["params"] else self._global_sources(e.id, ctx)
            if sources:
                return [p for v, c in sources for p in self._string_parts(v, c, depth + 1)]
        return [[frozenset(self.words(e, ctx))]]

    def _text_seqs(self, e, ctx):
        return [seq for parts in self._string_parts(e, ctx) for seq in _split_sequences(parts)]

    def _argv_seqs(self, exprs, ctx):
        """Argv alternatives of an in-process invocation (``CliRunner.invoke`` splits a string)."""
        if not exprs:
            return [()]
        if self._is_text(exprs[0], ctx):
            return self._text_seqs(exprs[0], ctx)
        return self.seqs(exprs[0], ctx)

    def _process_seqs(self, call, qualname, ctx):
        """Argv alternatives of a process start that runs no shell."""
        if qualname in _PROCESS_VARARGS:
            return self._seq_of(call.args, ctx)
        args = [*call.args[:1], *(k.value for k in call.keywords if k.arg in ("args", "cmd"))][:1]
        if not args:
            return []
        return self.seqs(args[0], ctx)

    def _seq_of(self, elts, ctx, seen=frozenset()):
        out = [()]
        for elt in elts:
            if isinstance(elt, ast.Starred):
                out = _concat(out, self.seqs(elt.value, ctx, seen))
            else:
                out = _concat(out, [(_slot(self.words(elt, ctx, seen)),)])
        return out

    def seqs(self, e, ctx, seen=frozenset()):
        """Alternatives of an argv expression, each a tuple of slots."""
        if isinstance(e, (ast.List, ast.Tuple)):
            return self._seq_of(e.elts, ctx, seen)
        if isinstance(e, ast.Name):
            return self._name_seqs(e.id, ctx, seen)
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add) and not self._is_text(e, ctx):
            return _concat(self.seqs(e.left, ctx, seen), self.seqs(e.right, ctx, seen))
        if isinstance(e, ast.IfExp):  # one branch runs: neither is proven
            branches = [*self.seqs(e.body, ctx, seen), *self.seqs(e.orelse, ctx, seen)]
            return [tuple((v, True, s) for v, _o, s in alt) for alt in branches][:_MAX_ALTERNATIVES]
        if isinstance(e, ast.Call):
            name = ast.unparse(e.func)
            if name in ("list", "tuple") and len(e.args) == 1:
                return self.seqs(e.args[0], ctx, seen)
            if (self.qualname(e.func, ctx["path"]) or name) == "shlex.split" and e.args:
                return self._text_seqs(e.args[0], ctx)
            returns = self._returns(e, ctx)
            if returns is not None:
                out = self._returned(
                    returns,
                    lambda r, c: self.seqs(r, c),
                    lambda alts, b: [s for alt in alts for s in self._substitute(alt, b)],
                    lambda a, b: (a + b)[:_MAX_ALTERNATIVES],
                )
                if out:
                    return out
        if self._is_text(e, ctx):
            return self._text_seqs(e, ctx)
        return [(_slot(self.elements(e, ctx, seen), splice=True),)]

    def _element_seqs(self, e, ctx, seen):
        """Argv alternatives of one item of the iterable *e* (``for args in (...)``)."""
        if isinstance(e, (ast.List, ast.Tuple, ast.Set)):
            out = [s for elt in e.elts for s in self.seqs(elt, ctx, seen)]
            return out if len(out) <= _MAX_ALTERNATIVES else _concat(out, [()])
        if isinstance(e, ast.Name):
            events = self._events(ctx).get(e.id)
            if events and all(k == "assign" for k, _v, _f in events):
                return [s for _k, v, _f in events for s in self._element_seqs(v, ctx, seen | {e.id})]
        return [(_slot({_UNKNOWN if v is _EVERY else v for v in self.elements(e, ctx, seen)}, splice=True),)]

    def _name_seqs(self, name, ctx, seen):
        unresolved = [(_slot({_UNKNOWN}, splice=True),)]
        if name in seen:
            return unresolved
        seen = seen | {name}
        if name in ctx["parametrized"]:
            out = []
            for case in ctx["parametrized"][name]:
                out.extend(
                    self._element_seqs(case[1], ctx, seen) if isinstance(case, tuple) else self.seqs(case, ctx, seen)
                )
            return out[:_MAX_ALTERNATIVES] if len(out) <= _MAX_ALTERNATIVES else _concat(out, [()])
        events = self._events(ctx).get(name)
        if events:
            bases, mutations = [], []
            for kind, value, flag in events:
                if kind == "assign":
                    bases.append(self.seqs(value, ctx, seen))
                elif kind == "iter":
                    alternatives = self._element_seqs(value, ctx, seen)
                    exits, direct = self._loop_exit_state(value, ctx)
                    if exits:
                        # Preserve each possible argv without claiming it runs.
                        alternatives = [tuple((v, True, s) for v, _o, s in alt) for alt in alternatives]
                        container = self._literal_container(value, ctx)
                        if direct and isinstance(container, (ast.List, ast.Tuple)) and container.elts:
                            alternatives += self.seqs(container.elts[0], ctx, seen)
                    bases.append(alternatives)
                elif kind in ("unpack", "opaque"):
                    words = self.elements(value, ctx, seen) if value is not None else {_UNKNOWN}
                    bases.append([(_slot(words, splice=True),)])
                else:
                    mutations.append((kind, value, flag))
            if name in ctx["params"]:
                bases.append([(_slot(self._param(name, ctx, True), splice=True),)])
            if len(bases) > 1 and mutations or any(k == "insert_any" for k, _v, _f in mutations):
                # rebinding and mutation interleave: keep every word, not their order
                words = {v for alts in bases for seq in alts for vals, _o, _s in seq for v in vals}
                for kind, value, _flag in mutations:
                    words |= (
                        self.words(value, ctx, seen)
                        if kind.startswith(("append", "insert"))
                        else self.elements(value, ctx, seen)
                    )
                return [(_slot(words, splice=True),)]
            out = [alt for alts in bases for alt in alts] or [()]
            for kind, value, flag in mutations:
                if kind in ("append", "insert"):
                    part = [(_slot(self.words(value, ctx, seen), flag == "cond", flag == "loop"),)]
                elif flag == "loop":
                    part = [(_slot(self.elements(value, ctx, seen), splice=True),)]
                else:
                    part = self.seqs(value, ctx, seen)
                    if flag == "cond":
                        part = [tuple((v, True, s) for v, _o, s in alt) for alt in part]
                out = _concat(part, out) if kind == "insert" else _concat(out, part)
            return out
        if name in ctx["params"]:
            return [(_slot(self._param(name, ctx, True), splice=True),)]
        sources = None if self.is_registry(ast.Name(id=name), ctx["path"]) else self._global_sources(name, ctx)
        if not sources:
            return unresolved
        out = [alt for v, c in sources for alt in self.seqs(v, c, seen)]
        return out if len(out) <= _MAX_ALTERNATIVES else _concat(out, [()])


def _applying_conftests(path, conftests):
    """The conftests in *path*'s folder or a folder above it."""
    folder = path.replace("\\", "/").rpartition("/")[0]
    applying = []
    for c in conftests:
        where = c.replace("\\", "/").rpartition("/")[0]
        if c != path and (not where or folder == where or folder.startswith(where + "/")):
            applying.append(c)
    return applying


def _dispatch_reach(scope, test_paths):
    """Yield the nonempty reach of each root, in dispatch scan order."""
    conftests = [p for p in test_paths if p.replace("\\", "/").rsplit("/", 1)[-1] == "conftest.py"]
    # A direct production registry subscript may have no symbol edge to
    # the registry. Inspect all test roots so that graph incompleteness
    # cannot exclude a caller before readable() checks its dispatch body.
    for path in sorted(test_paths):
        info = scope.file(path)
        if info is None:
            continue
        applying = _applying_conftests(path, conftests)
        active = None if scope.implicit_fixtures else set()
        fixture_reach = scope.fixture_reach(path, applying, active)
        launches, loaded = scope.loaded_effects(path, applying, active)
        writes = None
        wildcard_seen = False
        for fn_name in [*sorted(info["functions"]), None]:  # None: module-level code runs on import
            reach = scope.reach_root(path, fn_name)
            if fn_name is None:
                reach.update(fixture_reach)  # the conftest fixtures its tests run
            if launches:
                reach.any = True  # a loaded helper starts a process whose argv is not read
            if reach.unrelated and not reach.any:
                # Environment writes matter when they can change the program a
                # resolved, otherwise unrelated launch would execute.
                if writes is None:
                    writes = any(scope.writes_environment(p) for p in loaded)
                reach.any = writes
            # A wildcard is a file-level possibility. Preserve all keyed
            # evidence and per-function registry iterations, but store an
            # otherwise identical wildcard only once per file.
            if reach.every or reach.run or reach.may or (reach.any and not wildcard_seen):
                yield path, fn_name or "<module>", reach.every, sorted(reach.run), sorted(reach.may), reach.any
                wildcard_seen |= reach.any
        scope.release(path)


def _dispatch_source_stamp(root, paths, sources=None, tests=()):
    """Fingerprint live source bytes, including edits the index has not seen."""
    digest = hashlib.sha256()
    for path in paths:
        raw = sources.read(root, path) if sources is not None and path in tests else (root / path).read_bytes()
        digest.update(hashlib.sha256(raw).digest())
    return digest.hexdigest()


DISPATCH_CACHE_DEFINITION = (
    "hit: reused dispatch rows; miss: scanned because the sidecar was absent or its key differed; "
    "unusable: a cache lookup was unavailable or its data was rejected; "
    "write_failed: scanned but could not publish the sidecar."
)

_DISPATCH_CACHE_MAX_BYTES = 64 * 1024 * 1024


def _dispatch_analyzer_stamp():
    """Hash the dispatch analyser and the test classification it calls during reach."""
    digest = hashlib.sha256()
    for source in (__file__, changed_files.__file__, file_roles.__file__, test_conventions.__file__):
        if not source:
            raise OSError("analyser source path unavailable")
        digest.update(hashlib.sha256(Path(source).read_bytes()).digest())
    return digest.hexdigest()


def _read_dispatch_cache(path, key, test_paths):
    """Read only bounded, regular sidecars and validate rows for the active scope."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("dispatch sidecar is not a regular file")
    with path.open("rb") as handle:
        payload = handle.read(_DISPATCH_CACHE_MAX_BYTES + 1)
    if len(payload) > _DISPATCH_CACHE_MAX_BYTES:
        raise ValueError("dispatch sidecar exceeds its size limit")
    envelope = json.loads(payload)
    if not isinstance(envelope, list) or len(envelope) not in (2, 3):
        raise ValueError("invalid dispatch sidecar envelope")
    cached_key, rows = envelope[:2]
    if not isinstance(cached_key, str) or not re.fullmatch(r"[0-9a-f]{64}", cached_key) or not isinstance(rows, list):
        raise ValueError("invalid dispatch sidecar key or rows")
    if cached_key != key:
        return None

    if len(envelope) != 3 or not isinstance(envelope[2], list):
        raise ValueError("missing nested command edges")
    parents = {}
    for pair in envelope[2]:
        if not (
            isinstance(pair, list)
            and len(pair) == 2
            and (pair[0] is None or isinstance(pair[0], str))
            and pair[0] not in parents
            and isinstance(pair[1], list)
            and all(isinstance(k, str) for k in pair[1])
        ):
            raise ValueError("invalid nested command edges")
        parents[pair[0]] = set(pair[1])

    roots = set(test_paths)
    for row in rows:
        if not isinstance(row, list) or len(row) != 6:
            raise ValueError("invalid dispatch sidecar row")
        path, name, every, run, may, any_key = row
        if not (
            isinstance(path, str)
            and path in roots
            and isinstance(name, str)
            and isinstance(every, bool)
            and isinstance(run, list)
            and isinstance(may, list)
            and all(isinstance(k, str) for k in chain(run, may))
            and isinstance(any_key, bool)
        ):
            raise ValueError("invalid dispatch sidecar row fields")
    return rows, parents


def _write_dispatch_cache(path, key, rows, parents):
    """Publish a rebuildable sidecar atomically from a private sibling directory."""
    # Store edges independently of the handler requested by this caller.
    edges = [[child, sorted(parents[child])] for child in sorted(parents, key=lambda k: (k is None, k))]
    payload = json.dumps([key, rows, edges], ensure_ascii=True, separators=(",", ":")).encode("ascii")
    if len(payload) > _DISPATCH_CACHE_MAX_BYTES:
        raise ValueError("dispatch sidecar exceeds its size limit")
    # Every writer owns its staging directory. Concurrent replacements are
    # safe because each reader validates the key before using the full rows.
    with tempfile.TemporaryDirectory(prefix=f".{path.name}.", dir=path.parent) as staging:
        with tempfile.NamedTemporaryFile(dir=staging, delete=False) as handle:
            handle.write(payload)
        os.replace(handle.name, path)


def _implicit_fixtures(root, test_paths):
    """External fixture activation makes per-test pruning unreliable.

    Only this decision affects reach. Recheck it before publishing cache
    rows so creating a config or changing an override also invalidates them.
    """
    if os.environ.get("PYTEST_ADDOPTS") or os.environ.get("PYTEST_PLUGINS"):
        return True
    if not any(PurePosixPath(p).name == "conftest.py" for p in test_paths):
        return False
    directories = {d for p in test_paths for d in PurePosixPath(p).parents}
    for directory in directories:
        for config in (
            "pytest.ini",
            ".pytest.ini",
            "pytest.toml",
            ".pytest.toml",
            "pyproject.toml",
            "setup.cfg",
            "tox.ini",
        ):
            try:
                contents = (root / directory / config).read_bytes().lower()
            except FileNotFoundError:
                continue
            if any(key in contents for key in (b"usefixtures", b"python_functions", b"python_classes")):
                return True
    return False


# Small projects can race harmlessly through the cheaper atomic replacement.
_DISPATCH_JOIN_MIN_FILES = 64
_DISPATCH_JOIN_TIMEOUT = 60.0


@contextmanager
def _dispatch_builder(path, test_count):
    """Let another process finish a costly scan, with bounded independent fallback.

    Only cold requests take this lock. The stable sibling survives process
    exit, but its OS lock does not. Replacing the data file cannot change
    the identity of the locked file.
    """
    if test_count < _DISPATCH_JOIN_MIN_FILES:
        yield False
        return

    from roam.guard_log import _lock_file_nonblocking, _open_lock_file

    handle = None
    locked = False
    try:
        try:
            handle = _open_lock_file(path.with_suffix(".lock"))
            deadline = time.monotonic() + _DISPATCH_JOIN_TIMEOUT
            delay = 0.02
            # On Windows two creators can both observe a zero-length
            # file. The second initialization write can then collide
            # with the first process's byte lock. Retry that race once.
            retried = False
            while True:
                try:
                    locked = _lock_file_nonblocking(handle)
                except PermissionError:
                    if retried:
                        raise
                    retried = True
                if locked:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, 0.25)
        except (OSError, ImportError) as exc:
            log_swallowed("affected-tests:dispatch-coordination", exc)
        yield locked
    finally:
        if handle is not None:
            handle.close()  # Releases the OS lock even after a failed scan.


def _dispatch_cache_rows(conn, scope, test_paths, python_paths, *, log_errors=False):
    """Reuse one registry scope per index, across commands and handler keys."""
    from roam import __version__

    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    if not db_path:
        return _dispatch_reach(scope, test_paths), {"state": "unusable", "reason": "no_database_path"}
    cache_path = Path(db_path).with_name(Path(db_path).name + ".dispatch.json")
    source_paths = sorted(set(python_paths) | {p for p, _ in chain(scope.registries, scope.flood)})
    try:
        scope.implicit_fixtures = _implicit_fixtures(scope.root, test_paths)
        source_stamp = _dispatch_source_stamp(scope.root, source_paths, scope.test_sources, set(test_paths))
        analyzer = _dispatch_analyzer_stamp()
    except OSError as exc:
        if log_errors:
            log_swallowed("affected-tests:dispatch-cache-input", exc)
        return _dispatch_reach(scope, test_paths), {"state": "unusable", "input_error": f"{type(exc).__name__}: {exc}"}
    key = hashlib.sha256(
        json.dumps(
            [
                __version__,
                analyzer,
                sys.version,
                sys.platform,
                sys.flags.optimize,
                os.environ.get("PYTHONHASHSEED"),
                scope.implicit_fixtures,
                sorted(scope.module_paths.items()),
                sorted(scope.flood.items()),
                # Scope analysis uses registry membership. Handler keys are
                # intersected with the resulting rows after the cache lookup.
                sorted(scope.registries),
                source_paths,
                test_paths,
                source_stamp,
            ]
        ).encode()
    ).hexdigest()
    status = {"state": "miss"}
    try:
        cached = _read_dispatch_cache(cache_path, key, test_paths)
        if cached is not None:
            rows, scope.command_parents = cached
            return rows, {"state": "hit"}
    except FileNotFoundError:
        status["reason"] = "sidecar_missing"
    except (OSError, ValueError, RecursionError) as exc:
        if log_errors:
            log_swallowed("affected-tests:dispatch-cache-read", exc)
        status.update(state="unusable", read_error=f"{type(exc).__name__}: {exc}")
    else:
        status["reason"] = "key_mismatch"

    def unchanged():
        return scope.implicit_fixtures == _implicit_fixtures(
            scope.root, test_paths
        ) and source_stamp == _dispatch_source_stamp(scope.root, source_paths)

    with _dispatch_builder(cache_path, len(test_paths)) as coordinated:
        changed = False
        if coordinated:
            # A writer may have published between the miss and our turn.
            # Recheck source bytes and settings after waiting, including
            # edits that have not yet reached the SQLite index.
            try:
                cached = _read_dispatch_cache(cache_path, key, test_paths)
                if cached is not None:
                    if unchanged():
                        rows, scope.command_parents = cached
                        return rows, {"state": "hit"}
                    changed = True
                    scope.implicit_fixtures = True  # Activation settings may have changed too.
            except FileNotFoundError:
                # The sidecar may have disappeared while waiting for the writer.
                status["reason"] = "sidecar_missing"
            except (OSError, ValueError, RecursionError) as exc:
                status.update(state="unusable", read_error=f"{type(exc).__name__}: {exc}")

        rows = list(_dispatch_reach(scope, test_paths))
        scope.command_parents = _nested_command_parents(scope)
        try:
            if changed or not unchanged():
                raise OSError("project source changed during dispatch scan")
            _write_dispatch_cache(cache_path, key, rows, scope.command_parents)
        except (OSError, ValueError) as exc:
            # The first fingerprint can predate an edit. Subsequent import
            # and input scans must not reuse those bytes after a failed check.
            if scope.test_sources is not None:
                scope.test_sources.data.clear()
            if log_errors:
                log_swallowed("affected-tests:dispatch-cache-write", exc)
            status.update(state="write_failed", write_error=f"{type(exc).__name__}: {exc}")
        return rows, status


def _report_dispatch_cache_errors(status):
    for phase in ("input", "read", "write"):
        if error := status.get(f"{phase}_error"):
            click.echo(f"Dispatch cache {phase}: {error}", err=True)


def _nested_command_parents(scope):
    """Trace possible CLI re-entry in registered handler modules.

    A test can invoke a parent command which invokes the group again.
    Module-level evidence includes conditional helper calls, so even a
    literal route is only a possibility. Unresolved argv stays broad.
    """
    owners = {}
    for path, name in sorted(scope.registries):
        info = scope.file(path)
        for node in info["globals"].get(name, ()) if info else ():
            if not isinstance(node, ast.Dict) or not all(
                isinstance(k, ast.Constant) and isinstance(k.value, str) for k in node.keys
            ):
                continue
            exact, _ = _index_handler_keys(node)
            for (module, _fn), keys in exact.items():
                if module in scope.module_paths:
                    owners.setdefault(scope.module_paths[module], set()).update(keys)

    parents = {}
    for path, keys in owners.items():
        try:
            if b"invoke" not in (scope.root / path).read_bytes():
                continue
        except OSError:
            parents.setdefault(None, set()).update(keys)
            continue
        info = scope.file(path)
        if not info:
            parents.setdefault(None, set()).update(keys)
            continue
        for node in ast.walk(info["tree"]):
            if (
                not isinstance(node, ast.Call)
                or not node.args
                or not isinstance(node.func, (ast.Name, ast.Attribute))
                or _function_name(node.func) != "invoke"
            ):
                continue
            group = scope.target(node.args[0], path)
            if scope.click_kind(group) != "group":
                continue
            args = _invocation_args(node, 1)
            children = {None}
            if (
                args
                and isinstance(args[0], (ast.List, ast.Tuple))
                and all(isinstance(word, ast.Constant) and isinstance(word.value, str) for word in args[0].elts)
            ):
                reach = _Reach()
                argv = tuple(_slot({word.value}) for word in args[0].elts)
                _reach_argv(argv, scope.arity(group), True, reach)
                children = reach.run or reach.may or {None}
            for child in children:
                parents.setdefault(child, set()).update(keys)

    return parents


def _nested_command_routes(scope, targets, wildcard):
    parents = scope.command_parents
    if parents is None:  # no cache path, or a cache input was unavailable
        parents = _nested_command_parents(scope)
    # Shortest named routes take precedence over a less specific forwarding
    # site. Visit a parent once even in mutually recursive compositions.
    routes = {key: key for key in sorted(targets)}
    for seeds in (sorted(targets), (None,)):
        pending = deque(seeds)
        while pending:
            child = pending.popleft()
            for parent in sorted(parents.get(child, ())):
                if parent not in routes:
                    routes[parent] = f"{parent} -> {routes.get(child, wildcard)}"
                    pending.append(parent)
    return {name: route for name, route in routes.items() if name not in targets}


def _dispatch_relations(conn, root, registries, reached, handler_keys, exclude, *, dispatch_cache=None, sources=None):
    """Tests proven to run a handler key, every key, or a possible handler key."""
    cli_hits, every_hits, possible_hits = {}, {}, {}
    if not reached:
        if dispatch_cache is not None:
            dispatch_cache.update(state="unusable", reason="no_reached_registry")
        return cli_hits, every_hits, possible_hits
    flood_hops = _bfs_reverse_callers(conn, set(reached))
    flood = {}
    for row in batched_in(
        conn,
        "SELECT s.id, s.name, f.path FROM symbols s JOIN files f ON f.id = s.file_id WHERE s.id IN ({ph})",
        list(flood_hops),
    ):
        flood[(row["path"], row["name"])] = flood_hops[row["id"]][0]
    module_paths, test_paths = {}, []
    python_paths = [row["path"] for row in conn.execute("SELECT path FROM files WHERE language = 'python'")]
    for path in python_paths:
        module = _python_module_name(path)
        if module:
            module_paths.setdefault(module, path)
        # Caller-specific exclusions usually affect only projection. An
        # excluded conftest also changes fixture reach for other test files,
        # so keep that exclusion in the scope and in the source-stamped key.
        if is_test_file(path) and not (path in exclude and path.replace("\\", "/").rsplit("/", 1)[-1] == "conftest.py"):
            test_paths.append(path)
    by_registry = {registries[rid][:2] for rid in reached}
    registry_name = registries[reached[0]][1]
    scope = _DispatchScope(root, module_paths, flood, by_registry)
    scope.test_sources = sources
    rows, status = _dispatch_cache_rows(conn, scope, test_paths, python_paths, log_errors=dispatch_cache is None)
    if dispatch_cache is not None:
        dispatch_cache.update(status)
    wildcard = f"{registry_name}[*]"
    nested = _nested_command_routes(scope, handler_keys, wildcard)
    for path, name, every, run, may, any_key in rows:
        if path in exclude:
            continue
        if every:
            every_hits[(path, name)] = flood.get((path, name), 1)
        if path not in cli_hits:
            hit = min(handler_keys.intersection(run), default=None)
            if hit is not None:
                cli_hits[path] = hit
        # A broad launch in a shared helper must not mask a later named
        # possibility in this file. Neither is proof of execution.
        previous = possible_hits.get(path, wildcard)
        maybe = min(handler_keys.intersection(may), default=None)
        if maybe is not None and (previous.endswith("[*]") or " -> " in previous):
            possible_hits[path] = maybe
        elif previous.endswith("[*]"):
            forwarded = min(
                (nested[k] for k in chain(run, may) if k in nested),
                key=lambda route: (route.endswith("[*]"), route.count(" -> "), route),
                default=None,
            )
            if forwarded and (previous == wildcard or not forwarded.endswith("[*]")):
                possible_hits[path] = forwarded
            elif any_key:
                possible_hits.setdefault(path, wildcard)
    return cli_hits, every_hits, possible_hits


# ---------------------------------------------------------------------------
# Core: gather affected tests for a set of symbol IDs
# ---------------------------------------------------------------------------


_KIND_ORDER = {"DIRECT": 0, "CLI_INVOKE": 1, "TRANSITIVE": 2, "MODULE_IMPORT": 3, "CLI_POSSIBLE": 4, "COLOCATED": 5}


def _wildcard_possible(entry):
    via = entry.get("via")
    return entry["kind"] == "CLI_POSSIBLE" and (not via or via.endswith("[*]"))


def count_kinds(results):
    """Per-kind entry counts keyed by envelope field name (``"cli_invoke"``, ...).

    Every kind is present, so consumers' counts always sum to ``len(results)``.
    """
    counts = {kind.lower(): 0 for kind in _KIND_ORDER}
    for r in results:
        counts[r["kind"].lower()] = counts.get(r["kind"].lower(), 0) + 1
    return counts


def _test_case_name(path, name, kind, qualified_name="", decorators=""):
    """Return a case label only for a recognized test definition."""
    if kind == "test":
        return name
    if not path.endswith(".py") or Path(path).name == "conftest.py":
        return None
    if kind not in {"function", "method"} or not name.startswith("test"):
        return None
    if re.search(r"(?:^|,)@(?:pytest\.)?fixture(?=[(,]|$)", decorators):
        return None
    if kind == "function" and "." in qualified_name:
        return None
    return name


def _gather_affected_tests(
    conn,
    target_sym_ids,
    target_file_paths,
    root=None,
    *,
    dispatch_cache=None,
    uninspected=None,
    colocated_paths=None,
    sources=None,
):
    """Return a sorted list of affected test entries.

    Each entry is a dict with keys:
        file, symbol (optional),
        kind (DIRECT|CLI_INVOKE|TRANSITIVE|MODULE_IMPORT|CLI_POSSIBLE|COLOCATED),
        hops, via (optional).
    """
    root = Path(root) if root is not None else find_project_root()
    if sources is None:
        sources = _TestSources()
    registries, handler_keys = _keyed_registries(conn, root)

    # BFS from all target symbols; keyed registries are recorded, not expanded
    reachable = _bfs_reverse_callers(conn, target_sym_ids, frozenset(registries))

    # Collect caller symbols that live in test files
    test_entries = {}  # keyed by (file, symbol_name) to dedupe

    if reachable:
        caller_ids = [sid for sid in reachable if sid not in target_sym_ids]
        if caller_ids:
            rows = batched_in(
                conn,
                "SELECT s.id, s.name, s.kind, s.qualified_name, s.decorators, f.path as file_path "
                "FROM symbols s "
                "JOIN files f ON s.file_id = f.id "
                "WHERE s.id IN ({ph})",
                caller_ids,
            )

            for r in rows:
                if not is_test_file(r["file_path"]):
                    continue
                hops, via = reachable[r["id"]]
                name = _test_case_name(
                    r["file_path"], r["name"], r["kind"], r["qualified_name"] or "", r["decorators"] or ""
                )
                key = (r["file_path"], name)
                kind = "DIRECT" if hops == 1 else "TRANSITIVE"

                # Keep the shortest path if we see a duplicate
                if key in test_entries and test_entries[key]["hops"] <= hops:
                    continue

                test_entries[key] = {
                    "file": r["file_path"],
                    "symbol": name,
                    "symbol_kind": r["kind"] if name else None,
                    "kind": kind,
                    "hops": hops,
                    "via": via if hops > 1 else None,
                }

    # File-level relations with no call edge into the target.  A file is
    # listed once: only files not already selected gain a file-level entry.
    seen_files = {e["file"] for e in test_entries.values()}

    def _add_file_entry(path, kind, via):
        if path in seen_files:
            return
        seen_files.add(path)
        test_entries[(path, None)] = {
            "file": path,
            "symbol": None,
            "symbol_kind": None,
            "kind": kind,
            "hops": None,
            "via": via,
        }

    # Through a reached keyed registry: a test proven to run a reached
    # handler's key is CLI_INVOKE; one that runs every entry keeps the path
    # (TRANSITIVE); one the analysis cannot rule out is CLI_POSSIBLE.
    reached = sorted((reachable[rid][0], rid) for rid in registries if rid in reachable)
    target_keys = set()
    for sid in reachable:
        target_keys.update(handler_keys.get(sid, ()))
    exclude = set(target_file_paths)
    cli_hits, every_hits, possible_hits = _dispatch_relations(
        conn,
        root,
        registries,
        [rid for _h, rid in reached],
        target_keys,
        exclude,
        dispatch_cache=dispatch_cache,
        sources=sources,
    )
    if every_hits:
        registry_hops, registry_id = reached[0]
        kinds = {}
        for r in batched_in(
            conn,
            "SELECT s.name, s.kind, s.qualified_name, s.decorators, f.path "
            "FROM symbols s JOIN files f ON s.file_id = f.id WHERE f.path IN ({ph})",
            sorted({path for path, _name in every_hits}),
        ):
            kinds[(r["path"], r["name"])] = r
        for (path, name), hops in sorted(every_hits.items()):
            hops += registry_hops
            symbol = kinds.get((path, name))
            name = (
                _test_case_name(path, name, symbol["kind"], symbol["qualified_name"] or "", symbol["decorators"] or "")
                if symbol
                else None
            )
            key = (path, name)
            if key in test_entries and test_entries[key]["hops"] <= hops:
                continue
            test_entries[key] = {
                "file": path,
                "symbol": name,
                "symbol_kind": symbol["kind"] if name else None,
                "kind": "TRANSITIVE",
                "hops": hops,
                "via": registries[registry_id][1],
            }
            seen_files.add(path)

    # MODULE_IMPORT: the test imports a target module.
    target_modules = {m for m in map(_python_module_name, target_file_paths) if m}
    import_hits = _test_module_imports(conn, root, target_modules, exclude, sources)
    import_hits.update(_test_js_module_imports(conn, root, target_file_paths, exclude | seen_files, uninspected))
    for path, key in cli_hits.items():
        _add_file_entry(path, "CLI_INVOKE", key)
    for path, module in import_hits.items():
        _add_file_entry(path, "MODULE_IMPORT", module)
    for path, via in possible_hits.items():
        _add_file_entry(path, "CLI_POSSIBLE", via)

    # Colocated tests (filename-pattern match, not in call graph)
    # A changed test is a target for real callers and imports. Its
    # directory alone need not select its entire suite as neighbours.
    sources = set(target_file_paths if colocated_paths is None else colocated_paths)
    if sources:
        for cf in _find_colocated_tests(conn, sources):
            if cf not in exclude:
                _add_file_entry(cf, "COLOCATED", None)

    # A specific command is a better lead than a file-wide wildcard.
    results = sorted(
        test_entries.values(),
        key=lambda e: (_KIND_ORDER.get(e["kind"], 9), _wildcard_possible(e), e["hops"] or 999, e["file"]),
    )

    return results


_REVIEW_LIMIT = 8
_REVIEW_SITE_LIMIT = 4
_REVIEW_DEFINITION = (
    "Review only. Inspect the indexed call or module import. The runtime path is unverified. "
    "These files are excluded from the selection and run commands."
)


def _selftest_reviews(conn, target_ids, target_paths, selected):
    """Keep local checks and custom Python drivers out of pytest selection."""
    modules = {m for path in target_paths if path.endswith(".py") and (m := _python_module_name(path))}
    if not modules or not target_ids:
        return []
    reviews = {}
    calls = batched_in(
        conn,
        "SELECT f.path AS caller_file, e.line AS caller_line, s.name AS caller_symbol, "
        "dst.path AS target_file, t.name AS target_symbol "
        "FROM edges e JOIN symbols s ON s.id=e.source_id JOIN files f ON f.id=s.file_id "
        "JOIN symbols t ON t.id=e.target_id JOIN files dst ON dst.id=t.file_id "
        f"WHERE e.target_id IN ({{ph}}) AND e.kind IN ({', '.join('?' for _ in CALL_EDGE_KINDS)}) "
        "AND e.line > 0 AND f.language='python' "
        "AND s.kind IN ('function','method') AND s.name IN ('selftest','self_test')",
        sorted(target_ids),
        post=CALL_EDGE_KINDS,
    )
    for row in sorted(calls, key=lambda r: (r["caller_file"], r["caller_line"], r["target_symbol"])):
        path = row["caller_file"]
        if path not in selected and not is_test_file(path):
            reviews.setdefault(path, {"file": path, "reason": "selftest_call", **dict(row)})

    # Driver filenames alone are weak evidence. Require an actual import
    # outside TYPE_CHECKING, even when it lives inside the driver function.
    root = find_project_root()
    for row in conn.execute("SELECT path FROM files WHERE language='python' AND path LIKE '%selftest%' ORDER BY path"):
        path = row["path"]
        if path in reviews or path in selected or path in target_paths or is_test_file(path):
            continue
        if "selftest" not in PurePosixPath(path).stem.lower().split("_"):
            continue
        tree = _parse_python(root, path)
        if tree and (matched := modules & _runtime_imports(tree)):
            reviews[path] = {"file": path, "reason": "selftest_import", "module": min(matched)}
    return list(reviews.values())


def _print_review_suggestions(reviews, *, total=None):
    click.echo(f"\n{_REVIEW_DEFINITION}")
    for item in reviews[:_REVIEW_LIMIT]:
        click.echo(f"  {item['file']}")
        if item.get("reason") == "selftest_import":
            click.echo(f"    Imports {item['module']} (symbol use unconfirmed)")
            continue
        for site in (item, *item.get("additional_call_sites", [])):
            click.echo(
                f"    {site['caller_file']}:{site['caller_line']} {site['caller_symbol']} -> {site['target_symbol']}"
            )
        if omitted := item.get("call_sites_omitted"):
            click.echo(f"    {omitted} more call site{'s' if omitted != 1 else ''}")
    total = len(reviews) if total is None else total
    if total > _REVIEW_LIMIT:
        click.echo(f"  Showing {_REVIEW_LIMIT} of {total} review suggestions.")


def _django_feature_reviews(conn, target_ids, target_paths, selected):
    """Suggest API tests for inspection without adding a relation to the selection graph."""
    # Require a feature name like custom_fields. Framework modules like views,
    # models and api_views recur independently across apps.
    generic = {"api", "base", "common", "core", "helpers", "models", "serializers", "utils", "views"}
    features = {
        path
        for path in target_paths
        if re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z][a-z0-9]*)+\.py", PurePosixPath(path).name)
        and set(PurePosixPath(path).stem.split("_")) - generic
    }
    if not features or not target_ids:
        return []

    # Check the app declaration rather than treating every Python package as
    # a Django app. Only look at tests directly inside its tests/ directory.
    apps = set()
    root = find_project_root()
    for row in conn.execute(
        "SELECT f.path FROM files f WHERE f.path GLOB '*/apps.py' AND f.file_role = 'source' "
        "AND EXISTS (SELECT 1 FROM symbols s WHERE s.file_id = f.id AND s.kind = 'class' "
        "AND s.signature GLOB 'class *(AppConfig)')"
    ):
        tree = _parse_python(root, row["path"])
        if tree and "django.apps.AppConfig" in _runtime_imports(tree):
            apps.add(PurePosixPath(row["path"]).parent)
    if not apps:
        return []

    # Prefer views to other consumers and preserve separate operations such
    # as a create and an update in the same source file.
    calls = batched_in(
        conn,
        "SELECT src.path AS caller_file, e.line AS caller_line, COALESCE(s.qualified_name, s.name) AS caller_symbol, "
        "dst.path AS target_file, t.name AS target_symbol "
        "FROM edges e JOIN symbols s ON s.id = e.source_id JOIN files src ON src.id = s.file_id "
        "JOIN symbols t ON t.id = e.target_id JOIN files dst ON dst.id = t.file_id "
        f"WHERE e.target_id IN ({{ph}}) AND e.kind IN ({', '.join('?' for _ in CALL_EDGE_KINDS)}) "
        "AND e.line > 0 "
        "AND src.file_role = 'source' AND src.language = 'python' AND dst.file_role = 'source'",
        sorted(target_ids),
        post=CALL_EDGE_KINDS,
    )
    candidates = {}
    for row in calls:
        if row["target_file"] not in features:
            continue
        caller = PurePosixPath(row["caller_file"])
        target = PurePosixPath(row["target_file"])
        app = next((p for p in caller.parents if p in apps), None)
        if not app or app == target.parent or app.parent != target.parent.parent:
            continue
        path = str(app / "tests" / f"test_{target.name}")
        if path in selected or path in target_paths:
            continue
        is_view = "views" in caller.parts or caller.name == "views.py" or caller.name.endswith("_views.py")
        rank = (not is_view, row["caller_file"], row["caller_line"], row["target_file"], row["target_symbol"])
        candidates.setdefault(path, {})[rank] = dict(row)

    matches = batched_in(
        conn,
        "SELECT f.path FROM files f WHERE f.path IN ({ph}) AND f.file_role = 'test' "
        "AND EXISTS (SELECT 1 FROM symbols s WHERE s.file_id = f.id AND s.kind IN ('function', 'method') "
        "AND s.name GLOB 'test_*')",
        sorted(candidates),
    )
    reviews = []
    for path in sorted(r["path"] for r in matches):
        sites = candidates[path]
        ranks = sorted(sites)[:_REVIEW_SITE_LIMIT]
        item = {"file": path, **sites[ranks[0]]}
        if len(ranks) > 1:
            item["additional_call_sites"] = [sites[key] for key in ranks[1:]]
        if len(sites) > len(ranks):
            item["call_sites_omitted"] = len(sites) - len(ranks)
        reviews.append(item)
    return reviews


# ---------------------------------------------------------------------------
# File input candidates for explicit and staged file changes
# ---------------------------------------------------------------------------


def _reads_loop_path(loop: ast.For) -> bool:
    """Require a direct read on the iteration variable in this lexical scope."""
    name = loop.target.id
    pending = list(loop.body)
    found = False
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == name:
                return False
            continue
        if isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            continue
        if isinstance(node, ast.Name) and node.id == name and not isinstance(node.ctx, ast.Load):
            return False
        if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name == name:
            return False
        if isinstance(node, ast.MatchMapping) and node.rest == name:
            return False
        if isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) == name:
            return False
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"read_text", "read_bytes"}
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == name
        ):
            found = True
        pending.extend(ast.iter_child_nodes(node))
    return found


def _python_file_inputs(source, test_path, targets):
    """Recognize simple pathlib reads and possible input arguments, without running test code."""
    tree = ast.parse(source)
    root_helper, path_type, pathlib_module = object(), object(), object()
    subprocess_module, shutil_module = object(), object()

    def literal(node):
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    def path_of(node, names):
        if isinstance(node, ast.Name):
            path = names.get(node.id)
            return path if isinstance(path, PurePosixPath) else None
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and names.get(node.func.id) is root_helper
            and not node.args
            and not node.keywords
        ):
            return PurePosixPath(".")
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            base = path_of(node.left, names)
            part = literal(node.right)
            if base is not None and part:
                return base / part
        if isinstance(node, ast.Call) and (
            (isinstance(node.func, ast.Name) and names.get(node.func.id) is path_type)
            or (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "Path"
                and isinstance(node.func.value, ast.Name)
                and names.get(node.func.value.id) is pathlib_module
            )
        ):
            if len(node.args) == 1 and not node.keywords:
                arg = node.args[0]
                if isinstance(arg, ast.Name) and arg.id == "__file__":
                    return PurePosixPath(test_path)
                if value := literal(arg):
                    return PurePosixPath(value)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "with_name":
            base = path_of(node.func.value, names)
            leaf = literal(node.args[0]) if len(node.args) == 1 and not node.keywords else None
            if (
                base is not None
                and base.name
                and leaf
                and leaf not in {".", ".."}
                and "/" not in leaf
                and "\\" not in leaf
            ):
                return base.with_name(leaf)
            return None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "resolve":
            return path_of(node.func.value, names)
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            base = path_of(node.value, names)
            if base is not None and base.parts:
                return base.parent
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
            base = path_of(node.value.value, names)
            idx = node.slice
            if (
                base is not None
                and isinstance(idx, ast.Constant)
                and type(idx.value) is int
                and 0 <= idx.value < len(base.parents)
            ):
                return base.parents[idx.value]
        return None

    def input_value(node, names):
        # A fixed tuple of independently known paths can drive a file scan.
        # Avoid mutable lists, unpacking and computed iterable contents.
        if isinstance(node, ast.Tuple):
            return tuple(path for part in node.elts if (path := path_of(part, names)) is not None)
        if isinstance(node, ast.Name) and isinstance(names.get(node.id), tuple):
            return names[node.id]
        return path_of(node, names)

    def file_argument(arg, names):
        if (
            isinstance(arg, ast.Call)
            and isinstance(arg.func, ast.Name)
            and arg.func.id == "str"
            and "str" not in names
            and len(arg.args) == 1
            and not arg.keywords
        ):
            arg = arg.args[0]
        path = path_of(arg, names)
        return path.as_posix() if path is not None else literal(arg)

    def directory_reads(loop, names):
        # Match only the supplied change set. Never expand a pattern on disk.
        iterator = loop.iter
        if (
            isinstance(iterator, ast.Call)
            and isinstance(iterator.func, ast.Name)
            and iterator.func.id == "sorted"
            and "sorted" not in names
            and len(iterator.args) == 1
        ):
            iterator = iterator.args[0]
        if isinstance(iterator, (ast.Name, ast.Tuple)):
            paths = input_value(iterator, names)
            if isinstance(paths, tuple) and _reads_loop_path(loop):
                yield from (path.as_posix() for path in paths if path.as_posix() in targets)
            return
        if not (
            isinstance(iterator, ast.Call)
            and isinstance(iterator.func, ast.Attribute)
            and iterator.func.attr in {"glob", "rglob"}
            and len(iterator.args) == 1
            and not iterator.keywords
        ):
            return
        base = path_of(iterator.func.value, names)
        pattern = literal(iterator.args[0])
        if base is None or base.is_absolute() or ".." in base.parts or not pattern:
            return
        recursive = iterator.func.attr == "rglob" or pattern.startswith("**/")
        pattern = pattern.removeprefix("**/")
        if not pattern or "/" in pattern or "\\" in pattern or "**" in pattern or not _reads_loop_path(loop):
            return
        # Path.glob uses the host platform's default case rules. Path
        # operations below are lexical and never expand the glob.
        base = Path(base)
        for target in targets:
            path = Path(target)
            if path == base or ".." in path.parts or not path.is_relative_to(base):
                continue
            if (recursive or path.parent == base) and fnmatch(path.name, pattern):
                yield target

    def scan(body, bindings):
        for stmt in body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                for alias in stmt.names:
                    name = alias.asname or alias.name
                    bindings[name] = None
                    if isinstance(stmt, ast.Import):
                        if alias.name == "subprocess":
                            bindings[name] = subprocess_module
                        elif alias.name == "pathlib":
                            bindings[name] = pathlib_module
                        elif alias.name == "shutil":
                            bindings[name] = shutil_module
                    elif stmt.module == "pathlib" and not stmt.level and alias.name == "Path":
                        bindings[name] = path_type
                    elif alias.name in {"repo_root", "project_root", "find_project_root"}:
                        # Conventional helper names are hints only. Never invoke them.
                        bindings[name] = root_helper
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bindings[stmt.name] = None
                local = bindings.copy()
                if not isinstance(stmt, ast.ClassDef):
                    for arg in ast.walk(stmt.args):
                        if isinstance(arg, ast.arg):
                            local[arg.arg] = None
                yield from scan(stmt.body, local)
                continue
            # Keep branch-local bindings local and visit each read once.
            if isinstance(stmt, ast.If):
                if not _type_checking(stmt):
                    yield from scan(stmt.body, bindings.copy())
                yield from scan(stmt.orelse, bindings.copy())
                stmt = stmt.test
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                for body_part in (stmt.body, stmt.orelse, stmt.finalbody):
                    yield from scan(body_part, bindings.copy())
                for handler in stmt.handlers:
                    local = bindings.copy()
                    if handler.name:
                        local[handler.name] = None
                    yield from scan(handler.body, local)
                continue
            if isinstance(stmt, ast.For) and isinstance(stmt.target, ast.Name):
                yield from directory_reads(stmt, bindings)
                bindings[stmt.target.id] = None
            for call in ast.walk(stmt):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                method = call.func
                if method.attr in {"read_text", "read_bytes"}:
                    path = path_of(method.value, bindings)
                    if path is not None and path.as_posix() in targets:
                        yield path.as_posix()
                elif (
                    method.attr in {"copy", "copy2", "copyfile"}
                    and isinstance(method.value, ast.Name)
                    and bindings.get(method.value.id) is shutil_module
                ):
                    # Only the source can supply a copied fixture, never the destination.
                    src = (
                        call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "src"), None)
                    )
                    value = file_argument(src, bindings)
                    if value in targets:
                        yield value
                elif (
                    method.attr == "run"
                    and isinstance(method.value, ast.Name)
                    and bindings.get(method.value.id) is subprocess_module
                    and call.args
                    and isinstance(call.args[0], (ast.List, ast.Tuple))
                    and all(k.arg not in (None, "cwd", "shell") for k in call.keywords)
                ):
                    for arg in call.args[0].elts[1:]:
                        value = file_argument(arg, bindings)
                        if value in targets and "/" in value:
                            yield value
            # RHS reads use the old binding, including p = shutil.copy(p, dst).
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
                value = input_value(stmt.value, bindings)
                for dest in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
                    if isinstance(dest, ast.Name):
                        bindings[dest.id] = value

    return set(scan(tree.body, {}))


def _test_file_inputs(conn, root, targets, selected, sources):
    """Find additional candidates. An input path alone cannot establish coverage."""
    hits, unreadable = {}, []
    root = root.resolve()
    leaves = {p.rsplit("/", 1)[-1] for p in targets}
    for row in conn.execute("SELECT path FROM files WHERE language IN ('python', 'javascript') ORDER BY path"):
        path = row["path"]
        if path in selected or path in targets or not is_test_file(path):
            continue
        try:
            file = root / path
            if not file.resolve().is_relative_to(root) or not file.is_file():
                unreadable.append(path)
                continue
            source = sources.text(root, path, strict=True)
            if path.endswith(".py") and not any(
                token in source for token in ("read_text", "read_bytes", "subprocess", "shutil")
            ):
                continue
            directory_scan = (
                path.endswith(".py") and "glob" in source and ("read_text" in source or "read_bytes" in source)
            )
            if not directory_scan and len(leaves) < 32 and not any(leaf in source for leaf in leaves):
                continue
            if path.endswith(".py"):
                matches = _python_file_inputs(source, path, targets)
            else:
                matches = node_file_inputs(source, path) & targets
            if matches:
                hits[path] = min(matches)
        except (OSError, SyntaxError, UnicodeError, ValueError, RecursionError):
            unreadable.append(path)
    return hits, unreadable


def _include_file_inputs(conn, root, targets, entries, sources=None):
    """Add file readers once for both file-level selection and Verify."""
    if not targets:
        return []
    # A possible CLI launch or a naming convention can hide a file reader.
    # Preserve stronger graph/import evidence and keep just one file hint.
    weak = {"CLI_POSSIBLE", "COLOCATED"}
    strong = {row["file"] for row in entries if row["kind"] not in weak}
    hits, unreadable = _test_file_inputs(conn, root, set(targets), strong, sources or _TestSources())
    if hits:
        readers = [
            dict(file=path, symbol=None, symbol_kind=None, kind="FILE_INPUT", hops=None, via=via)
            for path, via in hits.items()
        ]
        entries[:] = (
            [row for row in entries if row["kind"] not in weak]
            + readers
            + [row for row in entries if row["kind"] in weak and row["file"] not in hits]
        )
    return unreadable


_TEST_FILENAME = re.compile(
    r"(?:test_.*\.py|.*_test\.(?:go|py|rb)|.*_spec\.rb|.*\.(?:test|spec)\.[cm]?[jt]sx?|.*Tests?\.(?:php|java|cs|kt|swift))"
)


def _available_test_file(root, path):
    """Check that the conventional test path is a real file inside this checkout."""
    return bool(_TEST_FILENAME.fullmatch(PurePosixPath(path).name)) and _available_file(root, path)


def _available_file(root, path):
    file = Path(root) / path
    try:
        return file.resolve().is_relative_to(Path(root).resolve()) and file.is_file() and not file.is_symlink()
    except (OSError, RuntimeError):
        return False


def _staged_test_inputs(root, paths):
    """Keep actual Git paths independent of graph freshness and runner evidence."""
    candidates = []
    reviews = []
    paths = sorted({p for p in paths if is_test_file(p) or _TEST_FILENAME.fullmatch(PurePosixPath(p).name)})
    if not paths:
        return candidates, reviews

    # A cached deletion can leave a perfectly readable working copy. Check
    # once for the whole changeset, with the same rename policy as the path scan.
    result, error = changed_files.run_git_comparison(
        root, ["git", "diff", "--cached", "--no-renames", "--diff-filter=D", "--name-only", "-z"], None
    )
    deleted = set()
    if not error:
        deleted = {changed_files.decode_git_path(p) for p in result.stdout.split(b"\0") if p}
    root = root.resolve()
    for path in paths:
        file = root / path
        if error:
            reason = "deletion_status_unknown"
        elif path in deleted:
            reason = "deleted"
        else:
            if not _available_file(root, path):
                reason = "unavailable"
            elif not _TEST_FILENAME.fullmatch(file.name):
                reason = "support_or_unclassified"
            else:
                candidates.append(dict(file=path, symbol=None, kind="CHANGED_TEST", hops=0, via="staged test filename"))
                continue
        reviews.append({"file": path, "reason": reason})
    return candidates, reviews


# Resolve targets -> (symbol_ids, file_paths)
def _resolve_file_symbols(conn, path):
    """Return ``(sym_ids, fpaths, tier)`` for a file-path-like target.

    Pattern-1 Variant D Wave B shim (audit reference:
    ``(internal memo)``). Delegates to
    :func:`roam.commands.resolve.resolve_file_symbols` so the silent
    LIKE %name substring fallback is surfaced via a tier discriminator
    rather than collapsed into the same shape as an exact-path match.

    Returns a 3-tuple ``(sym_ids, fpaths, tier)``:

    - ``sym_ids``: ``set[int]`` of symbol ids owned by the resolved file
      (empty on miss).
    - ``fpaths``: ``set[str]`` containing the canonical file path
      (empty on miss).
    - ``tier``: ``"file"`` (exact match), ``"file_substring"`` (LIKE
      fallback), or ``None`` (no match). Pass directly to
      :func:`roam.output.formatter.resolution_disclosure` so callers
      flip ``partial_success: true`` on the substring path.

    Pre-Wave-B this helper returned a 2-tuple ``(sym_ids, fpaths)`` and
    silently collapsed both tiers — the canonical Variant D failure
    shape. ``cmd_preflight`` and ``cmd_plan`` import this name; both
    are updated to consume the new 3-tuple shape in the same wave.
    """
    _file_id, sym_ids, file_path, tier = resolve_file_symbols(conn, path)
    if file_path is None:
        return set(), set(), None
    return sym_ids, {file_path}, tier


def _looks_like_file(target):
    """Heuristic: does the target string look like a file path?"""
    return "/" in target or "\\" in target or target.endswith(".py")


def _qualified_file_target(target):
    """Recognize path:symbol before whole-file routing in test selection and preflight."""
    path, name = _parse_file_hint(target)
    if path and ("/" in path or "." in path) and "/" not in name:
        return path, name
    return None, target


def _exact_symbol_in_file(conn, path, name):
    """Keep a path-qualified test request within that file, even on a miss."""
    from roam.db.queries import SYMBOL_BY_NAME, SYMBOL_BY_QUALIFIED

    for sql in (SYMBOL_BY_QUALIFIED, SYMBOL_BY_NAME):
        rows = conn.execute(sql + " AND f.path = ? ORDER BY s.id", (name, path.removeprefix("./"))).fetchall()
        if rows:
            return dict(rows[0]), [dict(row) for row in rows[1:]]
    return None, []


def _emit_target_not_found(target, verdict, json_mode):
    if json_mode:
        disclosure = resolution_disclosure("unresolved", target=target)
        click.echo(
            to_json(
                json_envelope(
                    "affected-tests",
                    summary={"verdict": verdict, "state": "not_found", **disclosure},
                    **disclosure,
                )
            )
        )
    else:
        click.echo(verdict)
    raise SystemExit(1)


def _test_reason(row):
    """Explain one static match without promising discovery by the test runner."""
    kind, via = row["kind"], row["via"]
    if kind == "CHANGED_TEST":
        return "staged test filename"
    if kind == "DIRECT":
        return "1 hop in the indexed graph"
    if kind == "TRANSITIVE":
        return f"{row['hops']} hops" + (f" via {via}" if via else "")
    if kind == "CLI_INVOKE":
        return f"invokes '{via}'"
    if kind == "MODULE_IMPORT":
        return f"imports {via}"
    if kind == "FILE_INPUT":
        return f"possible file input: {via}"
    if kind == "CLI_POSSIBLE":
        if _wildcard_possible(row):
            return "possible CLI launch, command unresolved"
        return f"may invoke '{via}'"
    return "directory or naming convention"


def _first_test_files(by_file, limit, *, entries, changed):
    """Preserve the existing strength order and spend one slot per distinct file."""
    selected = list(islice(by_file.values(), min(limit, len(by_file))))
    counts = {
        "first": limit,
        "candidate_files": len(by_file),
        "candidate_entries": entries,
        "omitted_test_files": len(by_file) - len(selected),
        "omitted_test_entries": entries - len(selected),
    }
    message = ""
    if counts["omitted_test_entries"]:
        message = f"Partial early list, {len(selected)} of {len(by_file)} test files."
        if entries > len(by_file):
            message += f" Showing {len(selected)} of {entries} matches."
        # Staged tests always come first, once per path. Say if even those are cut.
        if changed > limit:
            omitted = changed - limit
            counts["omitted_changed_tests"] = omitted
            message += f" Omitted {omitted} staged test file{'s' if omitted != 1 else ''}."
        message += " Rerun without --first for all candidates."
    return selected, counts, message


# ---------------------------------------------------------------------------
# CLI command
# ---------------------------------------------------------------------------


@roam_capability(
    name="affected-tests",
    category="workflow",
    summary="Trace from a changed symbol or file to test files that exercise it",
    maturity="stable",
    mcp_expose=True,
    mcp_preset=("review", "refactor", "debug", "architecture", "compile-curated", "full"),
    side_effect=False,
    task_required=False,
    destructive=False,
    stale_sensitive=True,
    ai_safe=True,
    requires_index=True,
)
@click.command("affected-tests")
@click.argument("target", required=False, default=None)
@click.option("--staged", is_flag=True, help="Find tests for staged changes")
@click.option(
    "--first",
    type=click.IntRange(min=1),
    metavar="N",
    help="Suggest at most N distinct test files, with the strongest reason for each.",
)
@click.option(
    "--command",
    "show_command",
    is_flag=True,
    help="Output runnable commands in text mode. JSON includes the same commands in test_commands.",
)
@click.pass_context
def affected_tests_cmd(ctx, target, staged, show_command, first=None):
    """Trace from a changed symbol or file to test files that exercise it.

    Unlike ``test-map`` (which maps test topology for a specific symbol),
    this command suggests test candidates for staged or specified changes.
    Runtime file reads and configuration discovery can affect other tests.
    An empty selection does not establish that tests can be skipped.

    TARGET is a symbol name or file path.  Use --staged to automatically
    find tests for all staged changes.

    Use --first N for a quick first run. Roam computes the full static
    selection, then keeps one match per file in strength order. The limit
    applies to suggested files. Some runners execute a whole package.
    Run broader checks before relying on the result.

    \b
    Kinds, strongest first:
      CHANGED_TEST   a staged file with a conventional test filename
      DIRECT         a test symbol calls or references the target
      CLI_INVOKE     a test runs the target's registered key ("pr-replay")
                     in command position of an argv: in process, e.g.
                     CliRunner().invoke(cli, [...]), or in a subprocess
                     (python -m roam pr-replay, roam pr-replay)
      TRANSITIVE     a test reaches the target through callers; at a keyed
                     registry the walk continues only into tests that run
                     every entry of the registry
      MODULE_IMPORT  a Python test imports the target module, including a
                     literal absolute import_module call through an unshadowed
                     top-level importlib binding, or an indexed JS/TS dependency
                     matches a value, side effect, require or dynamic import
      FILE_INPUT     a test may read a changed file or pass it to a process.
                     Includes shutil copies, fixed tuples and pathlib glob loops.
      CLI_POSSIBLE   the analysis cannot rule out that a test runs the
                     target: a computed or read-only key, the key after
                     the command, an unresolved argv or program
      COLOCATED      a test file matches by directory or naming convention
    CLI_INVOKE, MODULE_IMPORT, CLI_POSSIBLE, COLOCATED and FILE_INPUT are file-level:
    they list only test files that no stronger entry already selects.

    Review suggestions list up to eight additional Django test files named
    for a feature used by their app, with up to four indexed call sites
    per file. Inspect their runtime path manually.
    These files stay outside the test selection and generated commands.

    \b
    Code a test loads is read too: the conftests that apply, modules in
    pytest_plugins, and project modules imported up to 3 imports deep.
    A conftest fixture a test requests by name, or an autouse one, counts
    as part of the test; an import under if TYPE_CHECKING: proves nothing.
    Blind spots include computed module names, __import__, setters and launchers fetched through
    getattr (getattr(subprocess, 'run')), argv changed at run time before
    the launch by setup_module or other module-level mutation, fixtures
    requested dynamically through request.getfixturevalue, plugins
    registered by entry points or the -p flag, launches from production
    code the test calls, and anything past 3 imports.

    \b
    Examples:
      roam affected-tests handle_login
      roam affected-tests src/auth.py:handle_login
      roam affected-tests src/auth.py
      roam affected-tests --staged --command

    See also ``test-map`` (test topology for one symbol), ``preflight``
    (pre-change safety), and ``pr-risk`` (overall PR risk score).
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    sarif_mode = ctx.obj.get("sarif") if ctx.obj else False
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0
    ensure_index()

    if not target and not staged:
        if json_mode:
            click.echo(
                to_json(
                    json_envelope(
                        "affected-tests",
                        summary={
                            "verdict": "no TARGET symbol/file or --staged provided",
                            "state": "usage_error",
                            "partial_success": True,
                        },
                        status="usage_error",
                        isError=True,
                        error_code="USAGE_ERROR",
                        error="no TARGET symbol/file or --staged provided",
                        hint="Pass a TARGET symbol/file or use --staged.",
                    )
                )
            )
        else:
            click.echo("Provide a TARGET symbol/file or use --staged.")
        raise SystemExit(1)

    with open_db(readonly=True) as conn:
        all_sym_ids = set()
        all_file_paths = set()
        target_label = target or "staged changes"
        # A ranked exact-name match can still have multiple definitions.
        # File-qualified requests require both parts to match exactly.
        resolution_tier: str = "symbol"
        resolved_target_label: str | None = None
        ambiguity = ""
        choices = []
        search_hint = ""

        staged_status = {}
        unindexed_paths = []
        staged_message = ""
        staged_tests = []
        staged_reviews = []
        if staged:
            try:
                changed, git_error = get_changed_files_status(find_project_root(), staged=True)
            except Exception as exc:  # noqa: BLE001
                log_swallowed("affected-tests:staged_git", exc)
                changed, git_error = [], GIT_ERROR
            # Git supplies repository-relative paths. Only an exact match is evidence
            # for the staged file, even if an indexed file has the same basename.
            indexed = resolve_exact_changed_files(conn, changed)
            all_file_paths.update(indexed)
            all_sym_ids.update(
                row["id"]
                for row in batched_in(conn, "SELECT id FROM symbols WHERE file_id IN ({ph})", list(indexed.values()))
            )
            unindexed_paths = sorted(set(changed) - all_file_paths)
            staged_tests, staged_reviews = _staged_test_inputs(find_project_root(), changed)
            if git_error:
                staged_status = {"state": "git_error", "git_error": git_error}
                staged_message = f"Could not read staged changes ({git_error})."
            elif not changed and not target:
                staged_status = {"state": "no_staged_changes", "git_error": None}
                staged_message = "No staged changes found."
            elif unindexed_paths:
                staged_status = {
                    "state": "staged_paths_unindexed",
                    "unindexed_staged_files": len(unindexed_paths),
                    "staged_files": len(changed),
                }
                staged_message = f"{len(unindexed_paths)} of {len(changed)} staged paths absent from the index."
            if not changed and not target:
                staged_status["tests"] = []  # Existing empty-stage summary field.
            if staged_reviews:
                staged_status["staged_test_reviews"] = len(staged_reviews)
                omitted = max(0, len(staged_reviews) - _REVIEW_LIMIT)
                if omitted:
                    staged_status["staged_test_reviews_omitted"] = omitted
                staged_message = (
                    f"{staged_message} Review {len(staged_reviews)} staged test-related path(s) separately."
                ).strip()
            target_label = f"staged changes ({len(changed)} file{'s' if len(changed) != 1 else ''})"

        input_paths = set(all_file_paths)
        # Explicit target (may combine with --staged)
        if target:
            target_norm = target.replace("\\", "/")
            path, name = _qualified_file_target(target_norm)
            qualified = path is not None
            # A qualified symbol like Response.json also looks like config.
            # Only promote a bare config name when the exact file exists.
            if not qualified and (
                _looks_like_file(target_norm)
                or (
                    file_roles.classify_file(target_norm) == file_roles.ROLE_CONFIG
                    and resolve_exact_changed_files(conn, [target_norm])
                )
            ):
                sym_ids, fpaths, file_tier = _resolve_file_symbols(conn, target_norm)
                # Pattern-1 Variant D Wave B: ``file_tier`` distinguishes
                # an exact-path resolution (``"file"``) from a degraded
                # LIKE %name substring fallback (``"file_substring"``).
                # An empty sym_ids set on a successful ``file`` resolution
                # is a valid shape (file indexed with zero symbols), so
                # gate the not-found branch on tier=None rather than
                # ``not sym_ids`` — preserves the resolved-but-empty
                # tier-disclosable shape.
                if file_tier is None:
                    _emit_target_not_found(target, f"File not found in index: {target}", json_mode)
                resolution_tier = file_tier
                all_sym_ids.update(sym_ids)
                all_file_paths.update(fpaths)
                if file_tier == "file":
                    input_paths.update(fpaths)
                # ``resolved_target_label`` echoes the canonical path that
                # was actually resolved (post-substring-match). Surfaces
                # the substring drift in the disclosure.target field so
                # agents see the gap between input and resolved file.
                if fpaths:
                    resolved_target_label = next(iter(fpaths))
            else:
                if qualified:
                    sym, alternatives = _exact_symbol_in_file(conn, path, name)
                else:
                    sym, alternatives = find_symbol_with_alternatives(conn, target)
                if sym is None:
                    _emit_target_not_found(target, f"Symbol not found: {target}", json_mode)
                # Only the unqualified resolver can return a fuzzy match.
                resolution_tier = sym.get("_resolution_tier", "symbol")
                resolved_target_label = sym["qualified_name"] or sym["name"]
                if qualified or (alternatives and resolution_tier == "symbol"):
                    resolved_target_label = f"{sym['file_path']}:{resolved_target_label}"
                all_sym_ids.add(sym["id"])
                all_file_paths.add(sym["file_path"])
                target_label = f"{sym['name']} ({abbrev_kind(sym['kind'])}, {loc(sym['file_path'], sym['line_start'])})"
                if alternatives and resolution_tier == "symbol":
                    choices = [
                        f"{row['file_path']}:{row['qualified_name'] or row['name']}" for row in [sym, *alternatives]
                    ]
                    ambiguity = (
                        f"Ambiguous target ({len(choices)} matches). Showing one candidate. "
                        "Check the definition and use file:qualified_name."
                    )
                elif (
                    not staged
                    and resolution_tier == "symbol"
                    and sym["file_path"].endswith(".py")
                    and re.fullmatch(r"[a-zA-Z_]\w{0,79}", sym["name"], re.ASCII)
                ):
                    # Keep the literal executable after agent-contract truncation.
                    search_hint = f"roam grep --test-only -F {sym['name']}"

        # A resolver can find a config file exactly without knowing who
        # reads it at runtime. Keep known results on mixed code/config edits.
        config_paths = sorted(
            p
            for p in all_file_paths
            if file_roles.classify_file(p) == file_roles.ROLE_CONFIG
            or (p.startswith(".github/workflows/") and p.endswith((".yml", ".yaml")))
        )
        config_message = (
            "Runtime configuration dependencies are unverified. Run the broader project checks." if config_paths else ""
        )
        # Gather affected tests
        dispatch_cache = {}
        results = []
        unreadable = []
        sources = _TestSources()
        if all_sym_ids or all_file_paths:
            results = _gather_affected_tests(
                conn,
                all_sym_ids,
                all_file_paths,
                dispatch_cache=dispatch_cache,
                uninspected=unreadable,
                sources=sources,
            )
        unreadable = sorted(
            set(unreadable).union(_include_file_inputs(conn, find_project_root(), input_paths, results, sources))
        )
        if staged_tests or staged_reviews:
            # One entry per changed test. A stale edge must never turn a
            # staged deletion or a support path into a runnable test.
            handled = {item["file"] for item in chain(staged_tests, staged_reviews)}
            results = staged_tests + [item for item in results if item["file"] not in handled]
        if unreadable:
            config_message = (
                config_message + f" Input scan incomplete for {len(unreadable)} test file(s). Run broader checks."
            ).strip()
        if not json_mode or sarif_mode:
            _report_dispatch_cache_errors(dispatch_cache)

        # Review-only hints must not reintroduce files omitted by --first.
        best_by_file = {}
        for row in results:
            best_by_file.setdefault(row["file"], row)
        selection_counts = {}
        selection_message = ""
        if first is not None:
            results, selection_counts, selection_message = _first_test_files(
                best_by_file, first, entries=len(results), changed=len(staged_tests)
            )
            seen_order = [r["file"] for r in results]
        else:
            seen_order = list(best_by_file)
        project = find_project_root()
        launchers = {}
        commands, unknown_runners = affected_test_commands(project, seen_order, runner_reviews=launchers)
        runner_reviews = [
            node_runner_review(project, manifest, entry, _REVIEW_LIMIT if i < _REVIEW_LIMIT else 0)
            for i, (manifest, entry) in enumerate(launchers.items())
        ]
        runner_notice = ""
        if unknown_runners:
            count = len(unknown_runners)
            runner_notice = f"Unknown runner for {count} file{'s' if count != 1 else ''}."
        for review in runner_reviews[:_REVIEW_LIMIT]:
            runner_notice += f" Check {review['manifest']} scripts.test and {review['entry']} for file selection."
            if review.get("local_imports"):
                first_import = review["local_imports"][0]
                runner_notice += f" Line {first_import['line']} imports {first_import['path']}."
        pytest_cmd = "\n".join(entry["command"] for entry in commands if entry["runner"] == "pytest")
        unknown_message = unknown_runner_message(unknown_runners) if unknown_runners else ""

        if show_command and not json_mode and not sarif_mode:
            if selection_message:
                click.echo(f"# {selection_message}")
            if staged_message:
                click.echo(f"# {staged_message}")
            if config_message:
                click.echo(f"# {config_message}")
            if ambiguity:
                click.echo(f"# {ambiguity}")
                return
            for command in test_run_lines({"test_commands": commands}, command_only=True):
                click.echo(command)
            if unknown_message:
                click.echo(f"# {unknown_message}")
                if runner_reviews:
                    click.echo(f"# {runner_notice}")
            if not seen_order and not staged_message and not config_message:
                click.echo("# No test candidates found. Check runtime inputs before skipping tests.")
            return

        staged_incomplete = bool(staged_reviews) or staged_status.get("state") in {
            "git_error",
            "staged_paths_unindexed",
        }
        if sarif_mode:
            from roam.output.sarif import affected_tests_to_sarif, with_sarif_disclosures, write_sarif

            sarif = affected_tests_to_sarif({"summary": {"target": target_label}, "tests": results})
            notices = [staged_message] if staged_incomplete else []
            if runner_notice:
                notices.append(runner_notice)
            if selection_message:
                notices.append(selection_message)
            if staged_tests:
                notices.append(f"{len(staged_tests)} staged test candidates outside graph rules. Use JSON for paths.")
            if ambiguity:
                notices.append(ambiguity)
            if config_message:
                notices.append(config_message)
            click.echo(write_sarif(with_sarif_disclosures(sarif, notices)))
            return

        if selection_message:
            verdict = f"{selection_message} Target {target_label}."
        elif results:
            verdict = (
                f"{len(results)} test candidate{'s' if len(results) != 1 else ''} in "
                f"{len(seen_order)} file{'s' if len(seen_order) != 1 else ''} for {target_label}"
            )
        else:
            verdict = f"No test candidates found for {target_label}"
            if not config_message:
                verdict += ". Check runtime inputs before skipping tests."

        reviews = []
        if ambiguity:
            verdict = f"{ambiguity} {verdict}"
        elif resolution_tier not in {"fuzzy", "file_substring"}:
            reviews = _django_feature_reviews(conn, all_sym_ids, all_file_paths, best_by_file.keys())
            reviews.extend(_selftest_reviews(conn, all_sym_ids, all_file_paths, best_by_file.keys()))
        review_counts = {}
        if reviews:
            review_counts["review_suggestions"] = len(reviews)
            if len(reviews) > _REVIEW_LIMIT:
                review_counts["review_suggestions_omitted"] = len(reviews) - _REVIEW_LIMIT
            verdict = f"{verdict.rstrip('.')}. Review {len(reviews)} additional file{'s' if len(reviews) != 1 else ''}."
        if results or reviews:
            search_hint = ""
        if runner_notice:
            verdict = f"{verdict.rstrip('.')}. {runner_notice}"

        # JSON output
        if json_mode:
            kind_counts = count_kinds(results)

            if staged_message and not (all_sym_ids or all_file_paths or results):
                verdict = staged_message

            # W1245 Pattern-2 variant-D: suffix the verdict when the symbol
            # target resolved through a degraded tier so LAW-6 single-line
            # consumers still see the disclosure. The --staged + file paths
            # stay implicit ``symbol`` (set-build aggregations are not
            # fallback resolutions). Pattern-1 Variant D Wave B adds the
            # ``file_substring`` case: distinct from the exact-``file``
            # tier so agents can tell a substring LIKE-fallback match from
            # a fully-resolved exact-path success.
            if resolution_tier == "fuzzy":
                verdict = f"{verdict} [fuzzy resolution]"
            elif resolution_tier == "file_substring":
                verdict = f"{verdict} [file substring match]"
            if staged_incomplete and not (all_sym_ids or all_file_paths):
                resolution_tier = "unresolved"
            disclosure = resolution_disclosure(
                resolution_tier,
                target=resolved_target_label if resolved_target_label is not None else target_label,
            )
            # A static selection can be complete even if the package's
            # launcher is unknown. A requested first run needs both.
            if selection_message or (runner_notice and (first is not None or show_command)):
                disclosure["partial_success"] = True
            if ambiguity:
                disclosure["partial_success"] = True
                disclosure["target_matches"] = len(choices)

            if staged_incomplete:
                disclosure["partial_success"] = True
                if staged_message != verdict:
                    verdict = f"{verdict.rstrip('.')}. {staged_message}"
            if config_message:
                disclosure["partial_success"] = True
                verdict = f"{verdict.rstrip('.')}. {config_message}"
            click.echo(
                to_json(
                    json_envelope(
                        "affected-tests",
                        summary={
                            "verdict": verdict,
                            **staged_status,
                            "target": target_label,
                            "selection_scope": "static_candidates",
                            **({"unknown_runner_count": len(unknown_runners)} if unknown_runners else {}),
                            "total_tests": len(results),
                            **selection_counts,
                            **({"changed_test": kind_counts["changed_test"]} if staged_tests else {}),
                            "direct": kind_counts["direct"],
                            "transitive": kind_counts["transitive"],
                            "colocated": kind_counts["colocated"],
                            "cli_invoke": kind_counts["cli_invoke"],
                            "module_import": kind_counts["module_import"],
                            "file_input": kind_counts.get("file_input", 0),
                            "cli_possible": kind_counts["cli_possible"],
                            "candidate_files_by_kind": count_kinds(best_by_file.values()),
                            "candidate_cli_wildcard_files": sum(
                                _wildcard_possible(row) for row in best_by_file.values()
                            ),
                            "test_files": len(seen_order),
                            **({"next_commands": [search_hint]} if search_hint else {}),
                            **review_counts,
                            **disclosure,
                        },
                        budget=token_budget,
                        tests=[
                            {
                                "file": r["file"],
                                "symbol": r["symbol"],
                                "kind": r["kind"],
                                "hops": r["hops"],
                                "via": r["via"],
                                **({"reason": _test_reason(r)} if first is not None else {}),
                            }
                            for r in results
                        ],
                        pytest_command="" if ambiguity else pytest_cmd,
                        test_commands=[] if ambiguity else commands,
                        **({"target_choices": choices[:8]} if choices else {}),
                        unknown_runner_files=unknown_runners,
                        **({"runner_reviews": runner_reviews} if runner_reviews else {}),
                        **(
                            {
                                "review_suggestions": reviews[:_REVIEW_LIMIT],
                                "review_suggestions_definition": _REVIEW_DEFINITION,
                            }
                            if reviews
                            else {}
                        ),
                        **({"unindexed_staged_paths": unindexed_paths} if unindexed_paths else {}),
                        **({"staged_test_reviews": staged_reviews[:_REVIEW_LIMIT]} if staged_reviews else {}),
                        **({"unverified_config_paths": config_paths} if config_paths else {}),
                        **({"uninspected_test_paths": unreadable} if unreadable else {}),
                        test_files=seen_order,
                        dispatch_cache=dispatch_cache,
                        dispatch_cache_definition=DISPATCH_CACHE_DEFINITION,
                        **disclosure,
                    )
                )
            )
            return

        # Text output
        if staged_message:
            click.echo(staged_message)
            for item in staged_reviews[:_REVIEW_LIMIT]:
                click.echo(f"  {item['file']} ({item['reason']})")
            if len(staged_reviews) > _REVIEW_LIMIT:
                click.echo(f"  Showing {_REVIEW_LIMIT} of {len(staged_reviews)} staged test-related paths.")
            if not (all_sym_ids or all_file_paths or results):
                return
        if config_message:
            verdict += f". {config_message}"
        click.echo(f"VERDICT: {verdict}")
        if search_hint:
            click.echo(f"Inspect name mentions in tests with {search_hint}")
        if ambiguity:
            for choice in choices[:8]:
                click.echo(f"  {choice}")
            commands = []
        if results:
            click.echo(f"\nAffected tests for {target_label}:\n")

        for r in results:
            kind_tag = f"{r['kind']:<13s}"

            if r["symbol"]:
                label = f"{r['file']}::{r['symbol']}"
            else:
                label = r["file"]

            click.echo(f"  {kind_tag} {label:<55s} ({_test_reason(r)})")

        if reviews:
            _print_review_suggestions(reviews)
        if not results:
            return
        click.echo()
        for command in test_run_lines({"test_commands": commands}):
            click.echo(f"Run: {command}")
        if unknown_message:
            click.echo(unknown_message)
