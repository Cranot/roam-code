"""Verify import statements against the indexed symbol table (hallucination firewall).

W1229: SARIF is deliberately surfaced via the global ``--sarif`` flag.
cmd_verify_imports emits per-import rows (each carrying ``file`` / ``line``
/ ``name`` / ``status`` / ``suggestions``) which the
:func:`roam.output.sarif.verify_imports_to_sarif` projection maps onto two
closed-enum rule ids — ``invalid-import`` (unresolved with fuzzy-match
candidates; warning band) and ``hallucination-import`` (unresolved with no
candidates; error band — the canonical hallucination-firewall signal for
LLM-generated code). See W1229 audit (Wave 15) + the SHIP path in
:mod:`tests.test_sarif_disclosure_coverage` (cmd_verify_imports removed
from ``_KNOWN_MISSING``).
"""

from __future__ import annotations

import functools
import os
import posixpath
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

import click

from roam.capability import roam_capability
from roam.commands.resolve import ensure_index
from roam.db.connection import find_project_root, open_db
from roam.db.edge_kinds import import_in_clause
from roam.output.formatter import format_table, json_envelope, to_json

if TYPE_CHECKING:
    from roam.languages.vitest_ownership import VitestOwnership

# ---------------------------------------------------------------------------
# Python stdlib module names (for filtering false positives)
# ---------------------------------------------------------------------------

# sys.stdlib_module_names ships in Python 3.10+; pyproject.toml pins
# requires-python = ">=3.11", so this attribute is always present.
_PYTHON_STDLIB: frozenset[str] = frozenset(sys.stdlib_module_names) | frozenset(
    {"_msi", "_overlapped", "_winapi", "msvcrt", "winreg", "winsound"}
)


def _is_stdlib_module(name: str) -> bool:
    """Return True if *name* is a Python stdlib module (top-level check)."""
    top = name.split(".")[0]
    return top in _PYTHON_STDLIB


# ---------------------------------------------------------------------------
# Declared third-party dependencies (for filtering false positives)
# ---------------------------------------------------------------------------

# Distribution name -> import name, for the common mismatches. 10 entries —
# the high-frequency offenders; everything else assumes dist == import name
# after lowercasing and dash->underscore.
_DIST_TO_IMPORT_ALIASES: dict[str, str] = {
    "pyyaml": "yaml",
    "pillow": "PIL",
    "beautifulsoup4": "bs4",
    "scikit-learn": "sklearn",
    "python-dateutil": "dateutil",
    "opencv-python": "cv2",
    "protobuf": "google",
    "msgpack-python": "msgpack",
    "attrs": "attr",
    "pyjwt": "jwt",
}

_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")

# ---------------------------------------------------------------------------
# Which host languages this command actually has a dependency model for
# ---------------------------------------------------------------------------

# Only two languages carry a real model of where an import may legitimately
# come from WITHOUT being in the index: Python (``sys.stdlib_module_names``,
# above) and Node/JS (``_NODE_BUILTINS`` + the nearest package.json, below).
# For every other language the index is the only oracle, and a repo's index
# does not contain that language's standard library -- so `import "net/http"`
# in Go and `import java.util.List` in Java resolve against nothing. Measured:
# 9 of 9 Go+Java imports in a valid two-language repo published as
# ``unresolved``, 4 of them escalating to SARIF ``hallucination-import`` at
# level ``error``. Those rows are now ``unverifiable`` -- emitted, never
# dropped, but out of the ``unresolved`` numerator and never ``error``.
_LANGS_WITH_STDLIB_MODEL: frozenset[str] = frozenset(
    {"python", "javascript", "typescript", "tsx", "jsx", "vue", "svelte"}
)

# Config/doc host languages whose files legitimately EMBED Python-shaped
# snippets -- a `python -c "import json"` heredoc in a .yml CI step, a
# ``local-exec`` provisioner in .tf/.hcl, an inline script in a .toml task
# runner, a fenced ```python example in .md scanned under ``--include-docs``.
# These hosts keep the legacy Python-regex scan + Python stdlib model
# (`test_verify_imports_should_not_flag_stdlib_in_yaml`,
# ``TestDocFileExclusion.test_markdown_import_reported_with_include_docs``).
# This allowlist is deliberately SMALL and explicit: it names the hosts where
# "Python-shaped by construction" is actually true, instead of granting that
# assumption to every language the dispatch never heard of. Before the
# inversion, "not in an 11-name list" meant "scan with Python regexes and
# publish unresolved": Elixir/Julia `import Foo.Bar` matched ``_PY_IMPORT``,
# Lua `require("socket")` matched ``_JS_REQUIRE``, and both escalated to SARIF
# ``hallucination-import`` at level ``error`` when FTS found nothing nearby.
_PY_SNIPPET_CONFIG_HOSTS: frozenset[str] = frozenset(
    {
        "yaml",
        "hcl",
        "toml",
        "bash",
        # Docs are skipped by default; under ``--include-docs`` their fenced
        # Python examples are deliberately scanned and flagged (legacy,
        # test-asserted behaviour).
        "markdown",
        "mdx",
    }
)


def _import_is_unverifiable(language: str | None, file_path: str = "") -> bool:
    """True when this command cannot decide an unresolved import in *language*.

    INVERTED default (task #149): a language is decidable only when it is in
    ``_LANGS_WITH_STDLIB_MODEL`` (Python / the JS family -- the two real
    dependency models) or in ``_PY_SNIPPET_CONFIG_HOSTS`` (config/doc hosts
    whose Python-heredoc contents the Python model legitimately covers).
    EVERYTHING else -- Go and Java as before, but equally Lua, Elixir, Julia,
    C, Haskell, ..., and a file whose language is unknown (``None`` / ``""``,
    e.g. a ``--path`` target absent from the files table) -- has exactly one
    oracle, the index, and the index never contains that language's standard
    library or its package manager's tree. "Not in the index" is therefore
    not evidence of "does not exist". Say so instead of forcing the answer
    into ``unresolved`` / SARIF ``hallucination-import``.

    ``file_path`` keeps the ``_is_python_file`` extension fallback: a ``.py``
    file missing from the files table is still Python, not unknown.
    """
    lang = (language or "").lower()
    if lang in _LANGS_WITH_STDLIB_MODEL:
        return False
    if lang in _PY_SNIPPET_CONFIG_HOSTS:
        return False
    if _is_python_file(language, file_path):
        return False
    return True


def _import_name_for_requirement(req: str) -> str | None:
    """Map one requirement string to its top-level import name (or None)."""
    m = _REQ_NAME_RE.match(req)
    if not m:
        return None
    dist = m.group(1).lower()
    return _DIST_TO_IMPORT_ALIASES.get(dist, dist.replace("-", "_"))


def _load_toml(path: str) -> dict:
    """Load TOML with stdlib tomllib, retaining the defensive optional fallback."""
    try:
        import tomllib
    except ImportError:  # Defensive optional parser fallback
        import tomli as tomllib  # type: ignore[no-redef]
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def _extract_pyproject_deps(proj: dict) -> list[str]:
    """Return all requirement strings from a pyproject [project] section."""
    reqs = list(proj.get("dependencies") or [])
    for group in (proj.get("optional-dependencies") or {}).values():
        reqs.extend(group or [])
    return [str(r) for r in reqs]


def _pyproject_requirements(project_root: str) -> list[str]:
    """Every requirement string from pyproject [project] dependencies +
    all optional-dependency groups. Empty list when absent/broken."""
    pyproject = os.path.join(project_root, "pyproject.toml")
    if not os.path.isfile(pyproject):
        return []
    try:
        data = _load_toml(pyproject)
        return _extract_pyproject_deps(data.get("project") or {})
    except Exception as exc:  # noqa: BLE001 — a broken pyproject must not kill the scan
        from roam.observability import log_swallowed

        log_swallowed("verify_imports.declared_deps.pyproject", exc)
        return []


def _parse_req_file(path: str) -> list[str]:
    """Return non-comment, non-flag lines from one requirements*.txt."""
    reqs: list[str] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith(("#", "-")):
                reqs.append(line)
    return reqs


def _requirements_txt_requirements(project_root: str) -> list[str]:
    """Requirement strings from every requirements*.txt at the root."""
    reqs: list[str] = []
    try:
        import glob as _glob

        for req_file in _glob.glob(os.path.join(project_root, "requirements*.txt")):
            reqs.extend(_parse_req_file(req_file))
    except OSError as exc:
        from roam.observability import log_swallowed

        log_swallowed("verify_imports.declared_deps.requirements", exc)
    return reqs


def _declared_dependency_modules(project_root: str) -> frozenset[str]:
    """Lowercased top-level import names declared as dependencies of this project.

    Sources: pyproject ``[project] dependencies`` + every optional-dependency
    group, plus any ``requirements*.txt`` at the root. A declared dependency
    cannot be a hallucinated import — it just is not in the index (we index
    the repo, not site-packages). Dogfooded on this repo: without this
    allowlist the firewall flagged ``click`` (a literal [project] dependency)
    as unresolved in every file that imports it.
    """
    reqs = _pyproject_requirements(project_root) + _requirements_txt_requirements(project_root)
    return frozenset(name.lower() for req in reqs if (name := _import_name_for_requirement(req)))


def _optional_or_self_dependency_modules(project_root: str) -> frozenset[str]:
    """Names that are legitimate for this package but may be uninstalled."""
    pyproject = os.path.join(project_root, "pyproject.toml")
    if not os.path.isfile(pyproject):
        return frozenset()
    try:
        project = _load_toml(pyproject).get("project") or {}
    except Exception as exc:  # noqa: BLE001 - malformed metadata is disclosed elsewhere
        from roam.observability import log_swallowed

        log_swallowed("verify_imports.optional_deps.pyproject", exc)
        return frozenset()
    requirements = [req for group in (project.get("optional-dependencies") or {}).values() for req in (group or [])]
    names = {name.lower() for req in requirements if (name := _import_name_for_requirement(str(req)))}
    if project.get("name"):
        names.add(str(project["name"]).lower().replace("-", "_"))
    return frozenset(names)


# Node.js built-in modules — the JS analog of _PYTHON_STDLIB. 42 entries
# (the stable core set; both bare and `node:`-prefixed forms are accepted).
# Dogfooded on a Node/TS server repo: without this, `import crypto from
# "crypto"` FAILed as a hallucination in every server file.
_NODE_BUILTINS: frozenset[str] = frozenset(
    {
        "assert",
        "async_hooks",
        "buffer",
        "child_process",
        "cluster",
        "console",
        "constants",
        "crypto",
        "dgram",
        "diagnostics_channel",
        "dns",
        "domain",
        "events",
        "fs",
        "http",
        "http2",
        "https",
        "inspector",
        "module",
        "net",
        "os",
        "path",
        "perf_hooks",
        "process",
        "punycode",
        "querystring",
        "readline",
        "repl",
        "stream",
        "string_decoder",
        "sys",
        "timers",
        "tls",
        "trace_events",
        "tty",
        "url",
        "util",
        "v8",
        "vm",
        "wasi",
        "worker_threads",
        "zlib",
    }
)


def _is_node_builtin(module_path: str) -> bool:
    """True for Node built-ins, bare (``crypto``) or prefixed (``node:crypto``),
    including subpaths (``fs/promises``)."""
    if module_path.startswith("node:"):
        return True
    name = module_path
    return name.split("/")[0] in _NODE_BUILTINS


_JS_DEP_SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")

# Hard cap on workspace package.json files read per scan — keeps a pathological
# `workspaces: ["**"]` monorepo bounded.
_MAX_WORKSPACE_PACKAGE_FILES = 50


def _iter_pattern_package_files(project_root: str, pattern: str):
    """Yield existing ``package.json`` paths under one workspace glob *pattern*."""
    import glob as _glob

    root = os.path.realpath(project_root)
    if os.path.isabs(pattern) or ".." in pattern.replace("\\", "/").split("/"):
        return
    for hit in sorted(_glob.glob(os.path.join(root, pattern))):
        pkg = os.path.join(hit, "package.json")
        try:
            contained = os.path.commonpath((root, os.path.realpath(pkg))) == root
        except ValueError:
            contained = False
        if contained and os.path.isfile(pkg):
            yield pkg


def _workspace_package_files(project_root: str, workspaces) -> list[str]:
    """Glob workspace patterns (npm/yarn/pnpm-style ``packages/*``) relative to
    *project_root* and return the existing workspace ``package.json`` paths,
    capped at :data:`_MAX_WORKSPACE_PACKAGE_FILES`. Best-effort: a malformed
    ``workspaces`` value yields an empty list."""
    if isinstance(workspaces, dict):  # yarn object form: {"packages": [...]}
        workspaces = workspaces.get("packages")
    if not isinstance(workspaces, list):
        return []
    patterns = [p for p in workspaces if isinstance(p, str) and p]
    files: list[str] = []
    for pattern in patterns:
        for pkg in _iter_pattern_package_files(project_root, pattern):
            if pkg in files:
                continue
            files.append(pkg)
            if len(files) >= _MAX_WORKSPACE_PACKAGE_FILES:
                return files
    return files


# Per-process cache keyed on project_root: the helper used to be re-invoked per
# FILE inside _scan_file_imports (one package.json parse per scanned JS file).
@functools.lru_cache(maxsize=8)
def _declared_js_dependency_packages(project_root: str) -> frozenset[str]:
    """Package names declared in package.json (dependencies, devDependencies,
    peerDependencies, optionalDependencies). The npm analog of
    :func:`_declared_dependency_modules`: a declared package cannot be a
    hallucinated import — node_modules is never indexed. Dogfooded on a Vue3
    app: without this, `import { ref } from "vue"` flagged `vue` in every
    SFC.

    Monorepo-aware: when the root package.json declares ``workspaces`` (array
    or yarn ``{"packages": [...]}`` object), the dep sections of each globbed
    workspace package.json are merged in, PLUS each workspace package's own
    ``name`` — intra-monorepo imports like ``@myorg/utils`` must resolve even
    though only the consuming app declares them transitively."""
    pkg = os.path.join(project_root, "package.json")
    if not os.path.isfile(pkg):
        return frozenset()
    data = _read_package_json(pkg, "verify_imports.declared_deps.package_json")
    if data is None:
        return frozenset()
    names = _dep_section_names(data)
    for ws_pkg in _workspace_package_files(project_root, data.get("workspaces")):
        ws_data = _read_package_json(ws_pkg, "verify_imports.declared_deps.workspace_package_json")
        if ws_data is None:
            continue
        names |= _dep_section_names(ws_data)
        ws_name = ws_data.get("name")
        if isinstance(ws_name, str) and ws_name:
            names.add(ws_name)
    return frozenset(names)


def _read_package_json(path: str, swallow_key: str) -> dict | None:
    """Parse one package.json; a missing/broken file logs under *swallow_key*
    and returns None (best-effort contract shared by root + workspace reads)."""
    import json as _json

    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            data = _json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("package.json must contain an object")
        return data
    except (OSError, ValueError) as exc:
        from roam.observability import log_swallowed

        log_swallowed(swallow_key, exc)
        return None


def _dep_section_names(data: dict) -> set[str]:
    """Package names across the four dependency sections of a package.json."""
    names: set[str] = set()
    for key in _JS_DEP_SECTIONS:
        section = data.get(key)
        if isinstance(section, dict):
            names.update(name for name in section if isinstance(name, str) and name)
    return names


@functools.lru_cache(maxsize=128)
def _dependency_packages_from_package_json(package_json: str) -> frozenset[str]:
    """Read one package.json dependency set, cached across importing files."""
    data = _read_package_json(package_json, "verify_imports.declared_deps.package_json")
    return frozenset(_dep_section_names(data)) if data is not None else frozenset()


@functools.lru_cache(maxsize=8)
def _workspace_root_development_packages(project_root: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return explicitly declared members and shared root development tools.

    Sibling runtime dependencies are not declarations for the importing package.
    Root tooling is shared only inside a declared workspace, never an unrelated
    nested package or repository. Cache lifetime is one verification scan.
    """
    data = _read_package_json(os.path.join(project_root, "package.json"), "verify_imports.workspace_root")
    if data is None:
        return frozenset(), frozenset()
    members = frozenset(
        os.path.realpath(path) for path in _workspace_package_files(project_root, data.get("workspaces"))
    )
    development = _dep_section_names({"devDependencies": data.get("devDependencies")})
    return members, frozenset(development)


def _nearest_js_dependency_packages(
    project_root: str, file_path: str, ownership: VitestOwnership | None = None
) -> frozenset[str]:
    """Return nearest-package dependencies plus declared workspace root tooling."""
    if ownership is not None:
        # Runner ownership and package membership both follow the physical importer.
        source = ownership.canonical_source(file_path)
        if source is None:
            return frozenset()
        root, directory = str(ownership.root), str(source.parent)
    else:
        root = os.path.realpath(project_root)
        directory = os.path.dirname(os.path.realpath(os.path.join(root, file_path)))
        try:
            if os.path.commonpath((root, directory)) != root:
                return frozenset()
        except ValueError:
            return frozenset()

    while True:
        package_json = os.path.join(directory, "package.json")
        if os.path.isfile(package_json):
            dependencies = _dependency_packages_from_package_json(package_json)
            if directory != root:
                ancestor = directory
                while ancestor != root:
                    if os.path.lexists(os.path.join(ancestor, ".git")):
                        return dependencies
                    ancestor = os.path.dirname(ancestor)
                members, development = _workspace_root_development_packages(root)
                if os.path.realpath(package_json) in members:
                    return dependencies | development
            return dependencies
        if directory == root:
            return frozenset()
        parent = os.path.dirname(directory)
        if parent == directory:
            return frozenset()
        directory = parent


def _consume_string_char(text: str, i: int, out: list[str]) -> tuple[int, bool]:
    """Copy one in-string-literal character (escape pairs stay intact);
    return ``(next_index, still_inside_string)``."""
    c = text[i]
    out.append(c)
    if c == "\\" and i + 1 < len(text):
        out.append(text[i + 1])
        return i + 2, True
    return i + 1, c != '"'


def _comment_end(text: str, i: int) -> int | None:
    """When a ``//`` or ``/* */`` comment starts at *i*, return the index just
    past it (unterminated comments run to EOF); otherwise None."""
    n = len(text)
    if text[i] != "/" or i + 1 >= n:
        return None
    if text[i + 1] == "/":
        j = text.find("\n", i)
        return n if j < 0 else j
    if text[i + 1] == "*":
        j = text.find("*/", i + 2)
        return n if j < 0 else j + 2
    return None


def _strip_jsonc(text: str) -> str:
    """Strip JSONC-isms (``//`` and ``/* */`` comments, trailing commas) so
    ``json.loads`` can parse tsconfig/jsconfig files. String-aware character
    scan — comments inside string literals (``"https://x"``) survive."""
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        if in_str:
            i, in_str = _consume_string_char(text, i, out)
            continue
        comment_end = _comment_end(text, i)
        if comment_end is not None:
            i = comment_end
            continue
        c = text[i]
        if c == '"':
            in_str = True
        out.append(c)
        i += 1
    # Trailing commas before a closing brace/bracket.
    return re.sub(r",\s*([}\]])", r"\1", "".join(out))


@functools.lru_cache(maxsize=256)
def _tsconfig_data(path: str) -> dict:
    import json

    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.loads(_strip_jsonc(fh.read()))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        from roam.observability import log_swallowed

        log_swallowed("verify_imports.js_path_aliases", exc)
        return {}


@functools.lru_cache(maxsize=1024)
def _nearest_js_config(root: str, directory: str) -> str:
    for name in ("tsconfig.json", "jsconfig.json"):
        path = posixpath.join(directory, name)
        if os.path.isfile(os.path.join(root, path)):
            return path
    return _nearest_js_config(root, posixpath.dirname(directory)) if directory else ""


def _local_tsconfig(root: str, directory: str, referenced: str) -> str:
    path = posixpath.normpath(posixpath.join(directory, referenced))
    if os.path.isabs(path) or path == ".." or path.startswith("../"):
        return ""
    if os.path.isdir(os.path.join(root, path)):
        return posixpath.join(path, "tsconfig.json")
    return path if path.endswith(".json") else path + ".json"


@functools.lru_cache(maxsize=256)
def _ts_project(root: str, config: str, ancestors: frozenset[str] = frozenset()) -> dict:
    """Load local configuration, preserving each option's declaring directory."""
    if not config or config in ancestors:
        return {}
    data = _tsconfig_data(os.path.join(root, config))
    if not data:
        return {}
    here = posixpath.dirname(config)
    result = {}
    parent = data.get("extends")
    if isinstance(parent, str) and parent.startswith("."):
        inherited = _ts_project(root, _local_tsconfig(root, here, parent), ancestors | {config})
        # References are never inherited.
        result.update({k: v for k, v in inherited.items() if k != "references"})
    for key in ("include", "exclude", "files"):
        if isinstance(data.get(key), list):
            result[key] = [posixpath.normpath(posixpath.join(here, x)) for x in data[key] if isinstance(x, str)]
    options = data.get("compilerOptions")
    if isinstance(options, dict):
        if isinstance(options.get("baseUrl"), str):
            result["base"] = posixpath.normpath(posixpath.join(here, options["baseUrl"]))
        if isinstance(options.get("paths"), dict):
            result["paths"] = options["paths"]
            result["paths_base"] = here
    result["directory"] = here
    refs = data.get("references")
    if isinstance(refs, list):
        result["references"] = [
            _local_tsconfig(root, here, ref["path"])
            for ref in refs
            if isinstance(ref, dict) and isinstance(ref.get("path"), str)
        ]
    return result


@functools.lru_cache(maxsize=512)
def _ts_scope_pattern(pattern: str) -> str:
    # TS treats a directory literal as recursively including its contents.
    if pattern == ".":
        pattern = "**/*"
    elif not re.search(r"[*?.]", posixpath.basename(pattern)):
        pattern = posixpath.join(pattern, "**", "*")
    return pattern


def _ts_scope_match(pattern: str, file: str) -> bool:
    from roam._glob_match import _doublestar_match

    return _doublestar_match(file, _ts_scope_pattern(pattern))


def _ts_project_owns(project: dict, file: str) -> bool:
    if file in project.get("files", ()):
        return True
    includes = project.get("include", [] if "files" in project else [posixpath.join(project["directory"], "**/*")])
    return any(_ts_scope_match(p, file) for p in includes) and not any(
        _ts_scope_match(p, file) for p in project.get("exclude", ())
    )


def _applicable_js_projects(project_root: str, file_path: str):
    """Yield the supported project scopes that include the importer."""
    file_path = file_path.replace("\\", "/")
    pending = [_nearest_js_config(project_root, posixpath.dirname(file_path))]
    seen = set()
    while pending:
        config = pending.pop()
        if not config or config in seen:
            continue
        seen.add(config)
        project = _ts_project(project_root, config)
        if not project:
            continue
        pending.extend(project.get("references", ()))
        if file_path and not _ts_project_owns(project, file_path):
            continue
        yield project


def _js_path_aliases(project_root: str, file_path: str = "") -> dict[str, list[str]]:
    """Use only the configs that include this importer; ambiguous mappings stay unresolved."""
    applicable = []
    for project in _applicable_js_projects(project_root, file_path):
        base = project.get("base", project.get("paths_base", ""))
        rules = {}
        for key, targets in project.get("paths", {}).items():
            if isinstance(targets, list):
                rules[key] = [
                    "./" + posixpath.normpath(posixpath.join(base, target))
                    for target in targets
                    if isinstance(target, str) and not os.path.isabs(target)
                ]
        applicable.append(rules)
    if not applicable:
        return {}
    if len(applicable) == 1:
        return applicable[0]
    # Keep agreed mappings and reserve conflicting patterns with no targets:
    # dropping one would silently allow a broader wildcard to win.
    combined = {}
    for key in dict.fromkeys(key for rules in applicable for key in rules):
        targets = applicable[0].get(key, [])
        combined[key] = targets if all(rules.get(key) == targets for rules in applicable) else []
    return combined


def _rewrite_js_alias(specifier: str, aliases: dict[str, list[str]]) -> list[str]:
    """An exact mapping wins, otherwise try substitutions of the longest matching prefix."""
    if specifier in aliases:
        return aliases[specifier]
    longest, candidates = -1, []
    for key, targets in aliases.items():
        prefix, star, suffix = key.partition("*")
        if not star or "*" in suffix or len(prefix) <= longest:
            continue
        if specifier.startswith(prefix) and specifier.endswith(suffix) and len(specifier) >= len(prefix) + len(suffix):
            middle = specifier[len(prefix) : len(specifier) - len(suffix)]
            longest = len(prefix)
            candidates = [target.replace("*", middle, 1) for target in targets]
    return candidates


def _js_module_is_declared(module_path: str, js_deps: frozenset[str]) -> bool:
    """True when a bare JS module specifier belongs to a declared package.

    Handles scoped packages (``@scope/pkg`` and ``@scope/pkg/sub``) and
    deep imports (``lodash/debounce`` -> ``lodash``). Relative/absolute
    specifiers are never matched here (they resolve via the file index)."""
    if not js_deps or module_path.startswith((".", "/")):
        return False
    if module_path in js_deps:
        return True
    parts = module_path.split("/")
    top = "/".join(parts[:2]) if module_path.startswith("@") and len(parts) >= 2 else parts[0]
    return top in js_deps


def _is_python_file(language: str | None, file_path: str) -> bool:
    """Return True if the file is a Python source file."""
    if language and language.lower() in ("python", "py"):
        return True
    return file_path.endswith(".py") or file_path.endswith(".pyi")


# Documentation extensions whose ``import`` lines are code-fence EXAMPLES, not
# real imports. Dogfooded 2026-07-15: verify-imports flagged ``import x`` lines
# inside fenced code blocks in ``.md`` / ``.mdx`` files as unresolved
# hallucinations. Prose files are not a source tree, so they are skipped by
# default; ``--include-docs`` restores the old (scan-everything) behaviour.
_DOC_FILE_EXTENSIONS: tuple[str, ...] = (".md", ".mdx")


def _is_doc_file(file_path: str) -> bool:
    """Return True for markdown/MDX docs (``import`` lines there are examples)."""
    return file_path.lower().endswith(_DOC_FILE_EXTENSIONS)


_TRIPLE_QUOTE_RE = re.compile(r'"""|\'\'\'')


def _track_triple_quote_state(line: str, in_string: str | None) -> tuple[str | None, bool]:
    """Track whether subsequent lines sit inside a Python triple-quoted
    string; *in_string* is the active delimiter or None. Returns
    ``(state_after_line, line_started_inside_string)``.

    Import-shaped text inside docstrings and fixture strings is documentation,
    not imports — without this the scanner flagged its own docstring (a line
    reading "import statements inside ...") and planted-fixture blobs in test
    files. Best-effort parity scan, comment-aware when outside a string; the
    same precision class as the rest of the raw-line scanner."""
    started_inside = in_string is not None
    pos = 0
    while True:
        if in_string is None:
            opener = _next_string_opener(line, pos)
            if opener is None:
                break
            in_string, pos = opener
        else:
            j = line.find(in_string, pos)
            if j < 0:
                break
            pos = j + 3
            in_string = None
    return in_string, started_inside


def _next_string_opener(line: str, pos: int) -> tuple[str, int] | None:
    """Next triple-quote opener in *line* at/after *pos* — unless a ``#``
    comment claims the rest of the line first. Returns ``(delimiter,
    scan_resume_index)`` or None."""
    m = _TRIPLE_QUOTE_RE.search(line, pos)
    hash_idx = line.find("#", pos)
    if m is None or (0 <= hash_idx < m.start()):
        return None
    return m.group(0), m.end()


# ---------------------------------------------------------------------------
# Import pattern regexes
# ---------------------------------------------------------------------------

# Python: import X, from X import Y
_PY_IMPORT = re.compile(r"^\s*import\s+([\w.]+)")
_PY_FROM_IMPORT = re.compile(r"^\s*from\s+([\w.]+)\s+import\s+([\w*][\w,\s*]*)")

# JavaScript / TypeScript: import { X } from 'Y', import X from 'Y', require('X')
_JS_IMPORT_FROM = re.compile(r"""^\s*import\s+(?:\{([^}]+)\}\s+from|(\w+)\s+from)\s+['"]([^'"]+)['"]""")
_JS_REQUIRE = re.compile(r"""(?:require|import)\s*\(\s*['"]([^'"]+)['"]\s*\)""")

# Go: import "pkg" or import ( "pkg" )
_GO_IMPORT = re.compile(r"""^\s*(?:import\s+)?["']([^"']+)["']""")


# ---------------------------------------------------------------------------
# Multi-line import statement joining (task #148)
# ---------------------------------------------------------------------------

# Physical-line cap per logical statement. A pathological unterminated brace
# (e.g. `import {` inside generated text) must not buffer the whole file: on
# overflow the buffered lines replay individually -- the pre-joiner behavior.
_JOINER_MAX_LINES = 64

# A JS-family line that BEGINS an import statement: `import {`, `import Foo`,
# `import * as ns`, `import 'spec'`, `import type ...`. The lookahead excludes
# `import.meta` (property access) and `import(` (dynamic import expression),
# neither of which opens a joinable statement.
_JS_IMPORT_OPENER = re.compile(r"""^\s*import\b\s*(?=[{*'"\w])""")

# A quoted module specifier anywhere in the (merged) statement text.
_JS_QUOTED_SPEC = re.compile(r"""['"][^'"]+['"]""")


def _py_effective_text(line: str) -> str:
    """*line* with any ``#`` comment tail removed.

    Used only for the joiner's paren/backslash bookkeeping so a ``)`` or
    ``\\`` inside a trailing comment cannot miscount; extraction still sees
    the merged statement text. A ``#`` inside a string literal on an
    import-shaped line over-trims, which at worst degrades to the replay
    path -- the same precision class as the rest of the raw-line scanner.
    """
    idx = line.find("#")
    return line if idx < 0 else line[:idx]


class _ImportStatementJoiner:
    """Join multi-line import statements into one logical line (task #148).

    Every import regex above is single-line, so ``import {\\n  a,\\n} from
    'x';`` matched nothing (the opener line has no specifier; the closer
    fails the ``^\\s*import`` anchor) and ``from pkg import (\\n  alpha,\\n)``
    dropped the ENTIRE module path (the ``(`` fails ``_PY_FROM_IMPORT``'s
    member group). Both shapes sailed through the firewall unverified.

    Contract:

    - The caller feeds only lines that survived its comment/docstring state
      machine -- string/comment content can neither arm nor feed the
      accumulator because it is never handed over.
    - A merged statement is attributed to the FIRST physical line number, so
      every reported ``file:line`` stays honest.
    - Bounded and fail-open, never an exception: at most
      ``_JOINER_MAX_LINES`` lines buffer into one statement. On overflow, on
      a new import opener arriving mid-statement (the buffered "opener" was
      text the state machine could not see, e.g. a JS template literal), and
      at EOF, the buffered lines REPLAY individually at their own line
      numbers -- exactly the pre-joiner behavior.
    - Single-line statements never enter the buffer: any line the extractor
      already handles is emitted verbatim, so every currently-extracted form
      keeps the same names and line numbers.
    """

    __slots__ = ("_mode", "_lines", "_nums")

    def __init__(self, mode: str) -> None:
        self._mode = mode  # "py" (Python + config hosts) | "js" (JS family)
        self._lines: list[str] = []
        self._nums: list[int] = []

    def feed(self, line_num: int, line: str) -> list[tuple[int, str]]:
        """Feed one physical line; return ``(line_num, text)`` units ready
        for extraction. Empty while a statement is accumulating."""
        if self._lines:
            return self._continue(line_num, line)
        if self._arms(line):
            self._lines.append(line)
            self._nums.append(line_num)
            return []
        return [(line_num, line)]

    def flush(self) -> list[tuple[int, str]]:
        """Replay buffered lines individually (EOF / overflow / abort)."""
        units = list(zip(self._nums, self._lines))
        self._lines = []
        self._nums = []
        return units

    # -- accumulation ------------------------------------------------------

    def _continue(self, line_num: int, line: str) -> list[tuple[int, str]]:
        if self._is_opener(line):
            # A new import statement cannot begin inside an unfinished one,
            # so the buffered opener was not really an import. Degrade to
            # per-line and process the new line from scratch.
            units = self.flush()
            units.extend(self.feed(line_num, line))
            return units
        self._lines.append(line)
        self._nums.append(line_num)
        if self._complete():
            first = self._nums[0]
            merged = self._merged_statement()
            self._lines = []
            self._nums = []
            return [(first, merged)]
        if len(self._lines) >= _JOINER_MAX_LINES:
            return self.flush()
        return []

    def _arms(self, line: str) -> bool:
        """True when *line* opens a statement that needs continuation."""
        if self._mode == "py":
            if not line.lstrip().startswith(("from ", "import ")):
                return False
            eff = _py_effective_text(line)
            return eff.count("(") > eff.count(")") or eff.rstrip().endswith("\\")
        if not _JS_IMPORT_OPENER.match(line):
            return False
        if _JS_IMPORT_FROM.match(line) or _JS_REQUIRE.search(line):
            return False  # complete single-line statement: extract as today
        if line.count("{") > line.count("}"):
            return True
        if ";" in line:
            return False  # terminated, just not an extractable shape
        return not _JS_QUOTED_SPEC.search(line)

    def _is_opener(self, line: str) -> bool:
        if self._mode == "py":
            return line.lstrip().startswith(("from ", "import "))
        return bool(_JS_IMPORT_OPENER.match(line))

    def _complete(self) -> bool:
        if self._mode == "py":
            if _py_effective_text(self._lines[-1]).rstrip().endswith("\\"):
                return False
            merged = self._merged_raw()
            return merged.count("(") <= merged.count(")")
        merged = self._merged_raw()
        if merged.count("{") > merged.count("}"):
            return False
        if _JS_IMPORT_FROM.match(merged) or _JS_REQUIRE.search(merged):
            return True
        return ";" in merged or bool(_JS_QUOTED_SPEC.search(merged))

    def _merged_raw(self) -> str:
        if self._mode == "py":
            parts = []
            for raw in self._lines:
                eff = _py_effective_text(raw).strip()
                if eff.endswith("\\"):
                    eff = eff[:-1].rstrip()
                parts.append(eff)
        else:
            parts = [raw.strip() for raw in self._lines]
        return " ".join(p for p in parts if p)

    def _merged_statement(self) -> str:
        merged = self._merged_raw()
        if self._mode == "py" and merged.startswith("from "):
            # ``from x import (a, b)`` -- the parens fail _PY_FROM_IMPORT's
            # member group and drop the module path. Neutralize them; the
            # module path (the only thing Python extraction validates) is
            # untouched.
            merged = merged.replace("(", " ").replace(")", " ")
        return merged


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------


def _extract_import_names_from_line(line: str, language: str | None) -> list[str]:
    """Extract imported symbol/module names from a single source line.

    Returns a list of name strings that should be validated against the index.

    Language is checked first so JS-style imports (``import Bar from 'x'``)
    in ``.js``/``.ts``/``.vue``/``.svelte`` files don't accidentally hit
    the Python ``import Bar`` regex — that misattribution made every Vue
    SFC import look like a 1-name Python import and dropped the module
    path entirely.
    """
    names: list[str] = []
    lang = (language or "").lower()
    is_js_like = lang in (
        "javascript",
        "typescript",
        "tsx",
        "jsx",
        "vue",
        "svelte",
    )

    # JavaScript / TypeScript / Vue SFC / Svelte: try JS shapes first.
    if is_js_like:
        m = _JS_IMPORT_FROM.match(line)
        if m:
            # Module-path-only contract (2026-06-12, mirrors the Python
            # from-import fix): braced/default names are MEMBERS of the
            # module and cannot be validated against the index — `import
            # { ref } from "vue"` flagged `ref` and `vue` on every Vue file
            # (30 FPs on one SFC). The FULL module path is kept (not the
            # last segment) so package.json matching sees scoped packages.
            names.append(m.group(3))
            return names

        m = _JS_REQUIRE.search(line)
        if m:
            names.append(m.group(1))
            return names
        # JS-like files don't fall through to the Python regex.
        return names

    # Python
    m = _PY_FROM_IMPORT.match(line)
    if m:
        # Validate the MODULE path only. Member names cannot be reliably
        # validated against the index: stdlib members (``from collections
        # import defaultdict``) are not modules, and internal re-exports /
        # ``__init__`` aliases are not always indexed symbols — dogfooded
        # 2026-06-12: member checking produced 28 false positives across 4
        # of this repo's own files while the module check alone caught the
        # planted hallucination. Precision-first: the module IS the
        # hallucination signal.
        names.append(m.group(1))
        return names

    m = _PY_IMPORT.match(line)
    if m:
        names.append(m.group(1))
        return names

    # JavaScript / TypeScript (fallback for files of unknown language)
    m = _JS_IMPORT_FROM.match(line)
    if m:
        braced = m.group(1)
        default = m.group(2)
        module_path = m.group(3)
        names.append(module_path.split("/")[-1])  # last segment
        if braced:
            for part in braced.split(","):
                part = part.strip()
                if part:
                    name = part.split(" as ")[0].strip() if " as " in part else part
                    names.append(name)
        if default:
            names.append(default)
        return names

    m = _JS_REQUIRE.search(line)
    if m:
        module_path = m.group(1)
        names.append(module_path.split("/")[-1])
        return names

    # Go
    if lang in ("go",):
        m = _GO_IMPORT.match(line)
        if m:
            pkg = m.group(1)
            names.append(pkg.split("/")[-1])
            return names

    return names


def _get_file_language(
    conn: sqlite3.Connection,
    file_path: str,
    *,
    lang_by_path: dict[str, str | None] | None = None,
) -> str | None:
    """Look up language for a file path from the index.

    When ``lang_by_path`` (a ``{path: language}`` map built once per run) is
    supplied, the lookup is an O(1) dict hit instead of a per-call SELECT —
    same result, including ``None`` for an unknown path. Callers without the
    map fall back to the single-row query.
    """
    if lang_by_path is not None:
        return lang_by_path.get(file_path)
    row = conn.execute("SELECT language FROM files WHERE path = ?", (file_path,)).fetchone()
    return row["language"] if row else None


class _FilePathIndex:
    """In-memory index over ``files.path`` mirroring the ``path LIKE`` fallbacks.

    Built ONCE per run from the same ``files`` rows the per-miss ``path LIKE``
    queries scanned. Every miss in :func:`_check_name_exists` otherwise fired a
    LEADING-wildcard ``LIKE`` (``%/{name}.%`` etc.) — un-indexable, so a full
    scan of ``files`` per unresolved import (~9.6k scans on roam-code). These
    structures make each check an O(1) set hit (O(bucket) for the rare
    underscore case).

    SQLite ``LIKE`` semantics replicated exactly:
      * ASCII-case-insensitive — keys are lowercased; the matcher lowercases
        the probe name.
      * ``_`` in the probe name is a single-char wildcard — handled via
        length-bucketed char-by-char compare (``_`` matches any one char).
      * ``%`` cannot appear in an import name (the extractor regexes restrict
        names to ``[\\w.]`` / path last-segments), and ``/`` likewise — names
        carrying either route to the caller's SQL fallback so correctness is
        never traded for the fast path.
    """

    def __init__(self, paths: list[str]) -> None:
        # path LIKE '%/{name}.%' : a '/'-preceded segment whose text up to its
        #   first '.' equals {name} (as a LIKE pattern).
        # path LIKE '{name}.%'   : the whole path's text up to its first '.'
        #   equals {name} (root-relative; '%' prefix absent).
        # Both reduce to: {name} == <stem before first '.'> of some segment,
        # so one stem set serves the OR of the two patterns.
        seg_stems: set[str] = set()
        # path LIKE '%/{name}' : basename (segment after last '/') equals {name}.
        basenames: set[str] = set()
        # path = {name} : exact, case-SENSITIVE equality (no LIKE, no wildcard).
        exact: set[str] = set()
        # Package modules from ``pkg/__init__.py``. The file-stem probes catch
        # ``pkg.mod`` via the final ``mod`` segment, but package imports such as
        # ``from roam.runtime import hotspots`` validate the package itself
        # (``roam.runtime``). Treat every suffix of the package path as
        # importable so src-layout paths like ``src/roam/runtime/__init__.py``
        # resolve as both ``roam.runtime`` and ``runtime``.
        package_modules: set[str] = set()
        for p in paths:
            exact.add(p)
            pl = p.lower()
            sl = pl.rfind("/")
            basenames.add(pl[sl + 1 :] if sl >= 0 else pl)
            if pl.endswith("/__init__.py") or pl == "__init__.py":
                parts = pl[: -len("/__init__.py")].split("/") if pl != "__init__.py" else []
                for start in range(len(parts)):
                    package_modules.add(".".join(parts[start:]))
            # whole-path stem (pattern '{name}.%')
            dot = pl.find(".")
            if dot > 0:
                seg_stems.add(pl[:dot])
            # per-'/'-segment stems (pattern '%/{name}.%')
            start = 0
            while True:
                j = pl.find("/", start)
                if j < 0:
                    break
                seg = pl[j + 1 :]
                k = seg.find(".")
                if k > 0:
                    seg_stems.add(seg[:k])
                start = j + 1
        self._seg_stems = seg_stems
        self._basenames = basenames
        self.paths = exact
        self._seg_stems_by_len: dict[int, list[str]] = defaultdict(list)
        for s in seg_stems:
            self._seg_stems_by_len[len(s)].append(s)
        self._basenames_by_len: dict[int, list[str]] = defaultdict(list)
        for b in basenames:
            self._basenames_by_len[len(b)].append(b)
        self._package_modules = package_modules

    @staticmethod
    def _like_set_match(name_lower: str, exact_set: set[str], by_len: dict[int, list[str]]) -> bool:
        """True iff *name_lower* matches an entry treating ``_`` as a wildcard."""
        if "_" not in name_lower:
            return name_lower in exact_set
        bucket = by_len.get(len(name_lower))
        if not bucket:
            return False
        for cand in bucket:
            if all(a == "_" or a == c for a, c in zip(name_lower, cand)):
                return True
        return False

    def module_file_match(self, name: str) -> bool:
        """Mirror ``path LIKE '%/{name}.%' OR path LIKE '{name}.%'``."""
        return self._like_set_match(name.lower(), self._seg_stems, self._seg_stems_by_len)

    def sfc_file_match(self, name: str) -> bool:
        """Mirror ``path LIKE '%/{name}' OR path = {name}`` (Vue/Svelte SFC)."""
        if self._like_set_match(name.lower(), self._basenames, self._basenames_by_len):
            return True
        # path = ? is exact case-sensitive equality.
        return name in self.paths

    def package_module_match(self, name: str) -> bool:
        """Return True when *name* maps to a package ``__init__.py`` path."""
        return name.lower() in self._package_modules


def _build_file_path_index(conn: sqlite3.Connection) -> _FilePathIndex:
    """Load every ``files.path`` once into a :class:`_FilePathIndex`."""
    paths = [r["path"] for r in conn.execute("SELECT path FROM files")]
    return _FilePathIndex(paths)


def _check_name_exists(
    conn: sqlite3.Connection,
    name: str,
    *,
    symbol_names: set[str] | None = None,
    symbol_qnames: set[str] | None = None,
    file_index: _FilePathIndex | None = None,
) -> bool:
    """Check if a name exists as a symbol name, qualified_name, or file path.

    When both pre-loaded ``symbol_names`` / ``symbol_qnames`` sets are supplied
    (built once per run), the dominant ``name = ? OR qualified_name = ?`` probe
    — which runs for every import name — becomes an O(1) set membership instead
    of a per-name SELECT. This is exact: membership in either set is true iff
    the query would return a row.

    The file-path fallbacks fire on a symbol-table miss. When ``file_index``
    (a :class:`_FilePathIndex` built once per run) is supplied, those
    leading-wildcard ``path LIKE`` queries — a full scan of ``files`` per miss —
    become in-memory set lookups with semantics identical to the SQL. Callers
    without the index fall back to the direct queries. The dotted-module
    fallback stays a symbol-table query (cheap, indexable).
    """
    # Check symbols table (set fast-path when both preloaded; else query)
    if symbol_names is not None and symbol_qnames is not None:
        if name in symbol_names or name in symbol_qnames:
            return True
    else:
        row = conn.execute(
            "SELECT 1 FROM symbols WHERE name = ? OR qualified_name = ? LIMIT 1",
            (name, name),
        ).fetchone()
        if row:
            return True

    if file_index is not None:
        if file_index.package_module_match(name):
            return True
    else:
        module_path = name.replace(".", "/")
        row = conn.execute(
            "SELECT 1 FROM files WHERE path LIKE ? OR path = ? LIMIT 1",
            (f"%/{module_path}/__init__.py", f"{module_path}/__init__.py"),
        ).fetchone()
        if row:
            return True

    # Vue / Svelte SFC import: name retains the extension
    # (e.g. ``import Bar from '@/components/Bar.vue'`` extracts ``Bar.vue``).
    # Match the file by exact filename (``%/Bar.vue`` or ``Bar.vue``) and,
    # for the symbol form, by stem (``Bar`` is synthesised as a component
    # symbol by the TypeScript extractor for every .vue / .svelte file).
    lower = name.lower()
    if lower.endswith(".vue") or lower.endswith(".svelte"):
        # A '/' or '%' in the name escapes the in-memory index's segment model
        # (import names never carry either, so this fallback is effectively
        # dead — but it keeps the fast path provably exact).
        if file_index is not None and "/" not in name and "%" not in name:
            sfc_hit = file_index.sfc_file_match(name)
        else:
            sfc_hit = (
                conn.execute(
                    "SELECT 1 FROM files WHERE path LIKE ? OR path = ? LIMIT 1",
                    (f"%/{name}", name),
                ).fetchone()
                is not None
            )
        if sfc_hit:
            return True
        # Fallback: synthesised component symbol uses the stem
        stem = name.rsplit(".", 1)[0]
        row = conn.execute(
            "SELECT 1 FROM symbols WHERE name = ? LIMIT 1",
            (stem,),
        ).fetchone()
        if row:
            return True

    # Check if it matches a file path (module name -> file)
    # e.g. "models" -> "models.py" or "src/models.py"
    if file_index is not None and "/" not in name and "%" not in name:
        if file_index.module_file_match(name):
            return True
    else:
        row = conn.execute(
            "SELECT 1 FROM files WHERE path LIKE ? OR path LIKE ? LIMIT 1",
            (f"%/{name}.%", f"{name}.%"),
        ).fetchone()
        if row:
            return True

    # Check for dotted module path (e.g. "os.path" -> look for "path" in symbols)
    if "." in name:
        last_part = name.rsplit(".", 1)[-1]
        row = conn.execute(
            "SELECT 1 FROM symbols WHERE name = ? LIMIT 1",
            (last_part,),
        ).fetchone()
        if row:
            return True
        # The last segment of an internal dotted module path is a FILE, not
        # a symbol ("roam.capability" -> src/roam/capability.py defines no
        # symbol named "capability"). Dogfooded on this repo: the symbols
        # probe alone flagged the package's own modules as unresolved. Try
        # the same module-file match the bare-name path uses.
        if file_index is not None and "/" not in last_part and "%" not in last_part:
            if file_index.module_file_match(last_part):
                return True
        else:
            row = conn.execute(
                "SELECT 1 FROM files WHERE path LIKE ? OR path LIKE ? LIMIT 1",
                (f"%/{last_part}.%", f"{last_part}.%"),
            ).fetchone()
            if row:
                return True

    return False


def _fts_suggestions(conn: sqlite3.Connection, name: str, limit: int = 3) -> list[str]:
    """Use FTS5 to find fuzzy matches for an unresolved import name."""
    suggestions: list[str] = []

    # Tokenize the query
    tokens = name.replace("_", " ").replace(".", " ").split()
    if not tokens:
        return suggestions

    try:
        fts_query = " OR ".join(f'"{t}"*' for t in tokens)
        rows = conn.execute(
            "SELECT s.name, s.qualified_name, f.path as file_path "
            "FROM symbol_fts sf "
            "JOIN symbols s ON sf.rowid = s.id "
            "JOIN files f ON s.file_id = f.id "
            "WHERE symbol_fts MATCH ? "
            "ORDER BY rank "
            "LIMIT ?",
            (fts_query, limit),
        ).fetchall()
        for r in rows:
            display = r["qualified_name"] or r["name"]
            if display not in suggestions:
                suggestions.append(display)
    except sqlite3.Error as _fts_exc:
        # FTS5 not available, try LIKE fallback
        from roam.observability import log_swallowed

        log_swallowed("cmd_verify_imports:fts_suggestions", _fts_exc)
        try:
            rows = conn.execute(
                "SELECT s.name, s.qualified_name "
                "FROM symbols s "
                "WHERE s.name LIKE ? COLLATE NOCASE "
                "ORDER BY s.name LIMIT ?",
                (f"%{name}%", limit),
            ).fetchall()
            for r in rows:
                display = r["qualified_name"] or r["name"]
                if display not in suggestions:
                    suggestions.append(display)
        except sqlite3.Error as _like_exc:
            log_swallowed("cmd_verify_imports:like_suggestions_fallback", _like_exc)

    return suggestions


def _get_edge_imports(conn: sqlite3.Connection, file_path: str | None) -> list[dict]:
    """Get import edges from the edges table, optionally filtered by file.

    W543-followup: source the IN-clause from
    :func:`roam.db.edge_kinds.import_in_clause` so the verifier matches
    plugin-emitted ``'imports'`` rows alongside the canonical singular
    ``'import'``.
    """
    kind_clause = import_in_clause("e.kind")
    if file_path:
        rows = conn.execute(
            "SELECT e.source_id, e.target_id, e.line, "
            "s_src.name AS source_name, s_src.qualified_name AS source_qname, "
            "s_tgt.name AS target_name, s_tgt.qualified_name AS target_qname, "
            "f.path AS file_path "
            "FROM edges e "
            "JOIN symbols s_src ON e.source_id = s_src.id "
            "LEFT JOIN symbols s_tgt ON e.target_id = s_tgt.id "
            "JOIN files f ON s_src.file_id = f.id "
            f"WHERE {kind_clause} AND f.path = ?",
            (file_path,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT e.source_id, e.target_id, e.line, "
            "s_src.name AS source_name, s_src.qualified_name AS source_qname, "
            "s_tgt.name AS target_name, s_tgt.qualified_name AS target_qname, "
            "f.path AS file_path "
            "FROM edges e "
            "JOIN symbols s_src ON e.source_id = s_src.id "
            "LEFT JOIN symbols s_tgt ON e.target_id = s_tgt.id "
            "JOIN files f ON s_src.file_id = f.id "
            f"WHERE {kind_clause}"
        ).fetchall()

    return [dict(r) for r in rows]


def _import_scan_entry(file_path: str, line_num: int, name: str, *, resolved: bool, status: str | None = None) -> dict:
    """Build the per-import scan row used by text/JSON/SARIF consumers.

    ``status`` overrides the resolved/unresolved binary with a third value --
    ``unverifiable`` -- for the case where this command has no way to decide.
    See ``_import_is_unverifiable``.
    """
    return {
        "file": file_path,
        "line": line_num,
        "name": name,
        "status": status or ("resolved" if resolved else "unresolved"),
        "suggestions": [],
    }


def _js_relative_import_resolves(project_root: str, file_path: str, specifier: str, *, asset: bool = False) -> bool:
    """Resolve a relative JS/TS specifier from the importing file's directory."""
    if not specifier.startswith(("./", "../")):
        return False

    root = os.path.abspath(project_root)
    importer_dir = os.path.dirname(os.path.abspath(os.path.join(root, file_path)))
    return _js_source_path_exists(root, os.path.join(importer_dir, specifier), asset=asset)


def _js_source_path_exists(root: str, target: str, *, asset: bool = False) -> bool:
    from roam.languages.js_resolution import source_path_candidates

    root = os.path.abspath(root)
    base = os.path.abspath(target)
    try:
        if os.path.commonpath((root, base)) != root:
            return False
    except ValueError:
        return False

    return (
        os.path.isfile(base) if asset else any(os.path.isfile(candidate) for candidate in source_path_candidates(base))
    )


def _js_directory_import_resolves(conn: sqlite3.Connection, probe: str) -> bool:
    """True when a JS path specifier resolves to an indexed directory."""
    return (
        conn.execute(
            "SELECT 1 FROM files WHERE path LIKE ? LIMIT 1",
            (f"%/{probe}/%",),
        ).fetchone()
        is not None
    )


def _probe_name_for_import(name: str, js_deps: frozenset[str] | None) -> str:
    """Return the symbol/file probe name for one extracted import string."""
    if js_deps is not None and "/" in name:
        return name.split("/")[-1].rsplit(".", 1)[0] or name
    return name


def _vitest_alias_entry(ownership: VitestOwnership, file: str, line: int, name: str) -> dict | None:
    """Bind the spelling to an owning runner before probing the mapped file."""
    specifier, query_mark, query = name.partition("?")
    if not any(config.rewrite(specifier) is not None for config in ownership.configs):
        return None
    owners = ownership.owners_for(file)
    if not any(config.rewrite(specifier) is not None for config in owners):
        return None
    playwright = ownership.playwright_status(file)
    if len(owners) != 1 or playwright:
        entry = _import_scan_entry(file, line, name, resolved=False, status="unverifiable")
        entry.update(
            reason="ambiguous_runner_config",
            runner_resolution="ambiguous",
            runner_configs=sorted(c.path for c in owners),
        )
        if playwright == "confirmed":
            entry["competing_runners"] = ["vitest", "playwright"]
        elif playwright == "possible":
            entry["possible_runners"] = ["playwright"]
        return entry
    owner = owners[0]
    target = None
    if "#" not in specifier and (not query_mark or query in ("raw", "url")):
        target = ownership.alias_target(owner.rewrite(specifier), asset=bool(query_mark))
    entry = _import_scan_entry(file, line, name, resolved=target is not None)
    entry.update(runner_config=owner.path, runner_resolution=entry["status"], resolution_basis="vitest")
    if target is not None:
        entry["target_path"] = target
    return entry


def _check_project_for_runner_row(row: dict, root: str, aliases: dict, deps: frozenset[str] | None, type_only: bool):
    """Keep the independent TS project lookup when runner scope cannot settle the import."""
    name = row["name"]
    if any(_js_source_path_exists(root, os.path.join(root, target)) for target in _rewrite_js_alias(name, aliases)):
        row.update(status="resolved", resolution_basis="typescript_project")
        row.pop("reason", None)
    elif type_only:
        row["resolution_basis"] = "typescript_project"
        if next(_applicable_js_projects(root, row["file"]), None) is None:
            row.update(status="unverifiable", reason="type_project_unverified")
        else:
            declared = deps is not None and (_is_node_builtin(name) or _js_module_is_declared(name, deps))
            row["status"] = "resolved" if declared else "unresolved"
            row.pop("reason", None)


def _scan_import_entry(
    conn: sqlite3.Connection,
    file_path: str,
    line_num: int,
    name: str,
    *,
    project_root: str,
    is_py: bool,
    stdlib_scope: bool = False,
    unverifiable_scope: bool = False,
    js_deps: frozenset[str] | None,
    js_aliases: dict[str, list[str]],
    runner_ownership: VitestOwnership | None = None,
    type_reference: bool = False,
    symbol_names: set[str] | None,
    symbol_qnames: set[str] | None,
    file_index: _FilePathIndex | None,
    declared_deps: frozenset[str] | None,
    optional_or_self_deps: frozenset[str] | None = None,
) -> dict:
    """Validate one extracted import name and return its scan row.

    ``stdlib_scope`` (M5 fix) gates the stdlib skip by the IMPORT's apparent
    language rather than the host file's: it is True for real Python files
    AND for any non-JS/non-Go host whose extraction fell back to the
    Python-shaped regexes (e.g. a `python -c "import json"` heredoc inside a
    YAML CI step). Defaults to ``is_py`` for callers that don't pass it.
    """
    if (stdlib_scope or is_py) and _is_stdlib_module(name):
        return _import_scan_entry(file_path, line_num, name, resolved=True)

    # Vite loads the physical asset named before these explicit query suffixes.
    # Keep the original specifier in the evidence and use exact file identity.
    resource, _, query = name.partition("?")
    asset = js_deps is not None and "vite" in js_deps and query in ("raw", "url")
    specifier = resource if asset else name
    if js_deps is not None and specifier.startswith(("./", "../")):
        resolved = _js_relative_import_resolves(project_root, file_path, specifier, asset=asset)
        entry = _import_scan_entry(file_path, line_num, name, resolved=resolved)
        if not resolved:
            entry["suggestions"] = _fts_suggestions(conn, name)
        return entry

    if runner_ownership is not None and not name.startswith((".", "/", "node:")):
        runner_row = _vitest_alias_entry(runner_ownership, file_path, line_num, name)
        if runner_row is not None:
            if type_reference or runner_row["status"] == "unverifiable":
                _check_project_for_runner_row(runner_row, project_root, js_aliases, js_deps, type_reference)
            return runner_row

    if js_deps is not None and (_is_node_builtin(name) or _js_module_is_declared(name, js_deps)):
        return _import_scan_entry(file_path, line_num, name, resolved=True)

    if any(
        _js_source_path_exists(project_root, os.path.join(project_root, target), asset=asset)
        for target in _rewrite_js_alias(specifier, js_aliases)
    ):
        return _import_scan_entry(file_path, line_num, name, resolved=True)

    if js_deps is not None and not name.startswith("/"):
        entry = _import_scan_entry(file_path, line_num, name, resolved=False)
        entry["suggestions"] = _fts_suggestions(conn, name)
        return entry

    probe_name = _probe_name_for_import(name, js_deps)
    if optional_or_self_deps and is_py and name.split(".")[0].lower() in optional_or_self_deps:
        resolved = _check_name_exists(
            conn,
            probe_name,
            symbol_names=symbol_names,
            symbol_qnames=symbol_qnames,
            file_index=file_index,
        )
        return _import_scan_entry(
            file_path,
            line_num,
            name,
            resolved=resolved,
            status=None if resolved else "optional-unresolved",
        )
    if declared_deps and is_py and name.split(".")[0].lower() in declared_deps:
        return _import_scan_entry(file_path, line_num, name, resolved=True)

    resolved = _check_name_exists(
        conn,
        probe_name,
        symbol_names=symbol_names,
        symbol_qnames=symbol_qnames,
        file_index=file_index,
    )
    if not resolved and js_deps is not None and "/" in name:
        resolved = _js_directory_import_resolves(conn, probe_name)

    if not resolved and unverifiable_scope:
        # The index is the only oracle for this language and it never held the
        # answer. Emit the row -- dropping it would delete the hallucination
        # firewall for Go and Java outright and ship a zero-result SARIF
        # document a code-scanning gate reads as clean -- but do not call it
        # unresolved, and do not offer a suggestion: `strings` -> "App.main"
        # is an invitation to a wrong edit.
        return _import_scan_entry(file_path, line_num, name, resolved=False, status="unverifiable")

    entry = _import_scan_entry(file_path, line_num, name, resolved=resolved)
    if not resolved:
        entry["suggestions"] = _fts_suggestions(conn, name)
    return entry


def _scan_file_imports(
    conn: sqlite3.Connection,
    file_path: str,
    project_root: str,
    *,
    symbol_names: set[str] | None = None,
    symbol_qnames: set[str] | None = None,
    lang_by_path: dict[str, str | None] | None = None,
    file_index: _FilePathIndex | None = None,
    declared_deps: frozenset[str] | None = None,
    optional_or_self_deps: frozenset[str] | None = None,
    unreadable: set[str] | None = None,
    unparsed: set[str] | None = None,
    runner_ownership: VitestOwnership | None = None,
) -> list[dict]:
    """Scan a source file for import statements and validate each one.

    Returns a list of import dicts with keys:
        file, line, name, status (resolved/unresolved), suggestions

    ``unreadable`` is an optional out-parameter. An empty return value is
    AMBIGUOUS on its own: it means either "this file genuinely declares no
    imports" (clean) or "this file could not be read at all" (UNKNOWN). The
    caller cannot tell those apart from ``[]``, and defaulting the second to
    the first is a fail-open -- an unresolved import inside an unreadable
    file silently leaves the numerator and the verdict flips to a clean
    PASS. When a set is supplied, every file whose scan was degraded by an
    I/O failure records its own path here so the caller can disclose the
    UNKNOWN instead of inheriting a clean answer it never computed.
    """
    full_path = os.path.join(project_root, file_path)
    if not os.path.isfile(full_path):
        # Indexed but absent from disk (stale index, moved/deleted file, a
        # ``--path`` filter naming a file that isn't there). The promised
        # check did NOT run -- record the UNKNOWN rather than returning the
        # same ``[]`` that a genuinely import-free file returns.
        if unreadable is not None:
            unreadable.add(file_path)
        return []

    language = _get_file_language(conn, file_path, lang_by_path=lang_by_path)
    lang_lower = (language or "").lower()
    is_js_like = lang_lower in ("javascript", "typescript", "tsx", "jsx", "vue", "svelte")
    # Manifest contents and path aliases are cached across scanned JS files.
    js_deps = _nearest_js_dependency_packages(project_root, file_path, runner_ownership) if is_js_like else None
    js_aliases = _js_path_aliases(project_root, file_path) if is_js_like else {}
    results: list[dict] = []
    seen: set[tuple[str, int]] = set()

    is_py = _is_python_file(language, file_path)
    # The Python stdlib skip (M5 fix: keyed off the IMPORT's apparent
    # language, not the host file's) applies exactly where the extracted
    # names are Python-shaped by construction: real Python files, plus the
    # explicit config/doc hosts whose Python-heredoc contents the Python
    # model legitimately covers (a `python -c "import json"` heredoc in a
    # `.yml` CI step). This is an ALLOWLIST, not the complement of a
    # blocklist: the previous gate (`lang_lower not in
    # _LANGS_WITH_OWN_IMPORT_SYNTAX`) granted the Python stdlib model to
    # every language the 11-name list never heard of, first-dotted-segment
    # matched -- the same enumeration-not-inversion shape that published
    # `import io.totallyfake.doesnotexist.Nope;` (Java) as RESOLVED because
    # `io` is a Python stdlib module. JS/TS hosts stay outside: their names
    # come from JS-specific regexes and can coincidentally collide with a
    # Python stdlib module name (an npm package literally called `os`).
    stdlib_scope = is_py or lang_lower in _PY_SNIPPET_CONFIG_HOSTS
    unverifiable_scope = _import_is_unverifiable(language, file_path)

    # Multi-line statement joiner (task #148) -- only for the languages this
    # command can actually decide (see _import_is_unverifiable): Python and
    # the config hosts get the Python paren/backslash grammar, the JS family
    # gets the brace/specifier grammar. Everything else stays per-line.
    joiner: _ImportStatementJoiner | None = None
    if is_py or lang_lower in _PY_SNIPPET_CONFIG_HOSTS:
        joiner = _ImportStatementJoiner("py")

    def _emit_name(
        stmt_line: int, name: str, spelling: str | None = None, uses: set[str] | None = None, *, runner_import=False
    ) -> None:
        key = (name, stmt_line)
        if key in seen:
            return
        seen.add(key)
        results.append(
            _scan_import_entry(
                conn,
                file_path,
                stmt_line,
                name,
                project_root=project_root,
                is_py=is_py,
                stdlib_scope=stdlib_scope,
                unverifiable_scope=unverifiable_scope,
                js_deps=js_deps,
                js_aliases=js_aliases,
                runner_ownership=runner_ownership if runner_import else None,
                type_reference=bool(uses) and uses <= {"type_query", "inline_type_only", "declaration_only"},
                symbol_names=symbol_names,
                symbol_qnames=symbol_qnames,
                file_index=file_index,
                declared_deps=declared_deps,
                optional_or_self_deps=optional_or_self_deps,
            )
        )
        if spelling is not None:
            results[-1].update(name=spelling, resolved_specifier=name)
        if uses:
            if len(uses) == 1:
                results[-1]["import_use"] = next(iter(uses))
            else:
                results[-1].update(import_use="mixed", import_uses=sorted(uses))

    def _emit_statement(stmt_line: int, stmt_text: str) -> None:
        for name in _extract_import_names_from_line(stmt_text, language):
            _emit_name(stmt_line, name)

    try:
        with open(full_path, "r", encoding="utf-8", errors="replace") as f:
            if is_js_like:
                from roam.languages.js_imports import JsImportSyntaxUnavailable, js_module_specifiers

                spellings = {}
                module_uses = {}
                options = {
                    "spellings": spellings,
                    "module_uses": module_uses,
                    "declaration_file": file_path.lower().endswith((".d.ts", ".d.mts", ".d.cts")),
                }
                try:
                    source = f.read()
                    if runner_ownership is None:
                        imports = js_module_specifiers(source, lang_lower, **options)
                    else:
                        imports = runner_ownership.scan_modules(file_path, source, lang_lower, **options)
                except JsImportSyntaxUnavailable as exc:
                    if unparsed is not None:
                        unparsed.add(file_path)
                    imports = exc.records
                by_site = defaultdict(dict)
                for stmt_line, name, form in imports:
                    if form not in ("import_type", "export_type"):
                        by_site[stmt_line, name][form] = module_uses.get((stmt_line, name, form), "unknown")
                for (stmt_line, name), forms in by_site.items():
                    _emit_name(
                        stmt_line,
                        name,
                        spellings.get((stmt_line, name)),
                        set(forms.values()),
                        runner_import="require" not in forms and "commonjs_require" not in forms.values(),
                    )
                return results
            prev_stripped = ""
            in_triple: str | None = None
            optional_import_indent: int | None = None
            for line_num, line in enumerate(f, start=1):
                stripped = line.strip()
                indent = len(line) - len(line.lstrip(" "))
                if is_py:
                    # Lines inside triple-quoted strings are string content
                    # (docstrings, test fixtures), not imports. They do not
                    # update prev_stripped — a `try:` inside a docstring must
                    # not arm the optional-import guard below.
                    in_triple, started_inside = _track_triple_quote_state(line, in_triple)
                    if started_inside:
                        continue
                # Comment lines are documentation, not imports — without this
                # the scanner matched import shapes inside its OWN regex-doc
                # comments (dogfooded: `require('X')` in a comment flagged X).
                if is_py and stripped.startswith("#"):
                    prev_stripped = stripped
                    continue
                # A try-guarded import is a deliberate OPTIONAL dependency
                # (`try: import orjson` + clean fallback) — by definition not
                # a hallucination. Skip the import block directly under
                # ``try:`` (not just its first line), so multi-import optional
                # adapters like reportlab/watchdog don't leave a residue row.
                is_import_line = stripped.startswith(("import ", "from "))
                if optional_import_indent is not None and (indent < optional_import_indent or not is_import_line):
                    optional_import_indent = None
                if is_import_line and (prev_stripped == "try:" or optional_import_indent == indent):
                    optional_import_indent = indent
                    prev_stripped = stripped
                    continue
                if stripped:
                    prev_stripped = stripped
                if joiner is None:
                    _emit_statement(line_num, line)
                else:
                    # The joiner sits BEHIND the comment/docstring state
                    # machine above: string/comment content never reaches it,
                    # so it can neither arm nor feed the accumulator. A line
                    # that opens a multi-line statement returns no units yet;
                    # the merged statement comes back attributed to its first
                    # physical line; aborted buffers replay per-line.
                    for stmt_line, stmt_text in joiner.feed(line_num, line):
                        _emit_statement(stmt_line, stmt_text)
            if joiner is not None:
                # EOF with an unfinished statement buffered: replay the
                # physical lines individually -- the pre-joiner behavior.
                for stmt_line, stmt_text in joiner.flush():
                    _emit_statement(stmt_line, stmt_text)
    except (OSError, UnicodeDecodeError) as _exc:
        from roam.observability import log_swallowed

        log_swallowed("cmd_verify_imports:source_scan", _exc)
        # The read aborted part-way: ``results`` holds the imports seen
        # BEFORE the failure, and the rest of the file was never examined.
        # A partial scan cannot certify the file clean, so it is an UNKNOWN
        # exactly like the missing-file case above.
        if unreadable is not None:
            unreadable.add(file_path)

    return results


def reset_import_scan_caches() -> None:
    """Keep package and tsconfig reads within the current scan in long-lived clients."""
    _tsconfig_data.cache_clear()
    _ts_project.cache_clear()
    _nearest_js_config.cache_clear()
    _dependency_packages_from_package_json.cache_clear()
    _workspace_root_development_packages.cache_clear()
    _declared_js_dependency_packages.cache_clear()


def verify_imports_for_connection(
    conn: sqlite3.Connection,
    project_root: str,
    file_filter: str | None = None,
    *,
    include_docs: bool = False,
) -> dict:
    """Run the full import verification pipeline against an open DB connection.

    Parameters
    ----------
    conn:
        Open DB connection (readonly is fine for reads; we don't write).
    project_root:
        Absolute path to the project root directory.
    file_filter:
        Optional file path to restrict scanning to a single file.
    include_docs:
        When False (default) ``.md`` / ``.mdx`` files are skipped — their
        ``import`` lines are documentation examples inside fenced code
        blocks, not real imports. Set True to scan docs too.

    Returns
    -------
    dict with keys: imports (list), total, resolved, unresolved,
    files_checked, files_in_scope, files_unreadable

    ``files_checked`` counts files that YIELDED imports -- it is a numerator,
    never the population. ``files_in_scope`` is the population actually asked
    for, and ``files_unreadable`` names the files inside it whose scan could
    not run. A caller that reports only ``files_checked`` publishes a cap as
    if it were a total and cannot distinguish "clean" from "never looked".
    """
    reset_import_scan_caches()
    # 1. Determine which files to check
    if file_filter:
        # Normalize the filter path
        norm = file_filter.replace("\\", "/")
        row = conn.execute(
            "SELECT path FROM files WHERE path = ? OR path LIKE ?",
            (norm, f"%{norm}"),
        ).fetchone()
        if row:
            file_paths = [row["path"]]
        else:
            file_paths = [norm]
    else:
        rows = conn.execute("SELECT path FROM files ORDER BY path").fetchall()
        file_paths = [r["path"] for r in rows]

    # Documentation files carry ``import`` lines only as fenced code-block
    # examples — skip them unless the caller opts in. Applied to both the
    # single-file filter and the full scan so behaviour is uniform.
    if not include_docs:
        file_paths = [fp for fp in file_paths if not _is_doc_file(fp)]

    # Pre-load symbol names / qualified names + a file->language map ONCE so the
    # per-import resolution probe and per-file language lookup are in-memory
    # set/dict hits instead of N+1 SELECTs (the file-scan phase otherwise fired
    # up to ~5 queries per import name -> tens of thousands of round-trips).
    # Output-preserving: set membership is exact for the symbols name/qname
    # probe, and dict.get matches the single-row language SELECT (None for an
    # unknown path).
    symbol_names: set[str] = set()
    symbol_qnames: set[str] = set()
    for r in conn.execute("SELECT name, qualified_name FROM symbols"):
        if r["name"]:
            symbol_names.add(r["name"])
        if r["qualified_name"]:
            symbol_qnames.add(r["qualified_name"])
    lang_by_path: dict[str, str | None] = {
        r["path"]: r["language"] for r in conn.execute("SELECT path, language FROM files")
    }
    # Pre-load the file-path index ONCE so the per-miss ``path LIKE`` fallbacks
    # in ``_check_name_exists`` (leading-wildcard -> un-indexable full scan of
    # ``files`` per unresolved import) become in-memory set lookups. Semantics
    # are identical to the SQL (see _FilePathIndex docstring).
    file_index = _build_file_path_index(conn)
    from roam.languages.vitest_ownership import VitestOwnership

    runner_ownership = VitestOwnership(Path(project_root).resolve(), file_index.paths, full_scan=not file_filter)
    declared_deps = _declared_dependency_modules(project_root)
    optional_or_self_deps = _optional_or_self_dependency_modules(project_root)

    # 2. Scan each file
    all_imports: list[dict] = []
    files_checked: set[str] = set()
    files_unreadable: set[str] = set()
    syntax_unavailable: set[str] = set()

    for fp in file_paths:
        file_imports = _scan_file_imports(
            conn,
            fp,
            project_root,
            symbol_names=symbol_names,
            symbol_qnames=symbol_qnames,
            lang_by_path=lang_by_path,
            file_index=file_index,
            declared_deps=declared_deps,
            optional_or_self_deps=optional_or_self_deps,
            unreadable=files_unreadable,
            unparsed=syntax_unavailable,
            runner_ownership=runner_ownership,
        )
        if file_imports:
            files_checked.add(fp)
            all_imports.extend(file_imports)

    # 3. Also check edge-based imports from the DB.
    # (file, name) index for O(1) edge-dedup against already-found imports —
    # replaces an O(n) linear scan per edge, kept in sync as new edge imports
    # are appended (matches the original growing-scan semantics exactly).
    seen_file_name: set[tuple[str, str]] = {(i["file"], i["name"]) for i in all_imports}
    edge_imports = _get_edge_imports(conn, file_filter)
    for edge in edge_imports:
        target_name = edge.get("target_name") or ""
        if not target_name:
            continue
        # Check if we already found this import from file scanning
        fp = edge["file_path"]
        # Docs are excluded from the file scan above — keep the edge pass
        # consistent so a stray doc-sourced import edge can't reintroduce
        # the code-fence false positive.
        if not include_docs and _is_doc_file(fp):
            continue
        line = edge.get("line") or 0
        if (fp, target_name) in seen_file_name:
            continue

        # Skip Python stdlib modules in edge-based imports too
        edge_lang = _get_file_language(conn, fp, lang_by_path=lang_by_path)
        # JS graph edges name resolved bindings. Only the source specifier is
        # evidence of a module import. A stale binding cannot fill a failed scan.
        if edge_lang in ("javascript", "typescript", "tsx", "jsx", "vue", "svelte"):
            continue
        if _is_python_file(edge_lang, fp) and _is_stdlib_module(target_name):
            all_imports.append(
                {
                    "file": fp,
                    "line": line,
                    "name": target_name,
                    "status": "resolved",
                    "suggestions": [],
                }
            )
            files_checked.add(fp)
            seen_file_name.add((fp, target_name))
            continue

        resolved = edge["target_id"] is not None and _check_name_exists(
            conn,
            target_name,
            symbol_names=symbol_names,
            symbol_qnames=symbol_qnames,
            file_index=file_index,
        )
        # Same three-valued rule as the source-scan pass: an unresolved import
        # in a language this command has no dependency model for is UNKNOWN,
        # not a hallucination.
        edge_optional = (
            not resolved
            and _is_python_file(edge_lang, fp)
            and target_name.split(".")[0].lower() in optional_or_self_deps
        )
        edge_unverifiable = not resolved and not edge_optional and _import_is_unverifiable(edge_lang, fp)
        entry: dict = {
            "file": fp,
            "line": line,
            "name": target_name,
            "status": (
                "optional-unresolved"
                if edge_optional
                else ("unverifiable" if edge_unverifiable else ("resolved" if resolved else "unresolved"))
            ),
            "suggestions": [],
        }
        if not resolved and not edge_unverifiable:
            entry["suggestions"] = _fts_suggestions(conn, target_name)
        all_imports.append(entry)
        files_checked.add(fp)
        seen_file_name.add((fp, target_name))

    total = len(all_imports)
    resolved = sum(1 for i in all_imports if i["status"] == "resolved")
    unverifiable_imports = sum(1 for i in all_imports if i["status"] == "unverifiable")
    optional_unresolved_imports = sum(1 for i in all_imports if i["status"] == "optional-unresolved")
    unresolved = total - resolved - unverifiable_imports - optional_unresolved_imports
    # Name the languages, so a consumer sees WHICH coverage hole produced the
    # bucket rather than having to infer it from the file extensions.
    unverifiable_langs = sorted(
        {
            (_get_file_language(conn, i["file"], lang_by_path=lang_by_path) or "unknown").lower()
            for i in all_imports
            if i["status"] == "unverifiable" and not i.get("reason")
        }
    )

    # Deliberately NOT subtracting ``files_checked``: a file whose source
    # could not be read but which still contributed imports via the DB edge
    # pass was verified against index edges recorded at index time, not
    # against what is on disk now. That is strictly weaker evidence, so it
    # stays disclosed rather than being promoted to "checked".
    return {
        "imports": all_imports,
        "total": total,
        "resolved": resolved,
        "unresolved": unresolved,
        "unverifiable_imports": unverifiable_imports,
        "optional_unresolved_imports": optional_unresolved_imports,
        "unverifiable_languages": unverifiable_langs,
        "files_checked": len(files_checked),
        "files_in_scope": len(file_paths),
        "files_unreadable": sorted(files_unreadable),
        "files_syntax_unavailable": sorted(syntax_unavailable),
    }


# ---------------------------------------------------------------------------
# CLI command
# ---------------------------------------------------------------------------


@roam_capability(
    name="verify-imports",
    category="workflow",
    summary="Validate import/require statements against the indexed symbol table",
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
@click.command("verify-imports")
@click.option("--path", "file_path", default=None, help="Restrict verification to a single file path.")
@click.option(
    "--file",
    "file_path",
    default=None,
    hidden=True,
    help="Deprecated alias for --path. Retained for backward compatibility.",
)
@click.option(
    "--include-docs",
    is_flag=True,
    default=False,
    help=(
        "Also scan .md / .mdx files. By default their import lines are "
        "treated as fenced code-block examples and skipped."
    ),
)
@click.pass_context
def verify_imports_cmd(ctx, file_path, include_docs):
    """Validate import/require statements against the indexed symbol table.

    Flags unresolvable imports and suggests corrections via fuzzy matching.
    Acts as a hallucination firewall for AI-generated code.

    Unlike ``search`` (which finds symbols by name) and ``relate`` (which shows
    symbol relationships), this command validates that import statements in source
    files resolve to indexed symbols -- a hallucination firewall for AI-generated
    imports.
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    sarif_mode = ctx.obj.get("sarif") if ctx.obj else False
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0
    ensure_index()

    project_root = str(find_project_root())

    with open_db(readonly=True) as conn:
        result = verify_imports_for_connection(conn, project_root, file_filter=file_path, include_docs=include_docs)

        # --- SARIF output (W1229) ------------------------------------------
        # SARIF surfaces the closed-enum classification rule catalogue
        # (invalid-import / hallucination-import / unverifiable-file) even
        # on a clean scan so
        # CI consumers see the rule vocabulary regardless of whether any
        # import fired. ``resolved`` rows are filtered upstream by
        # ``verify_imports_to_sarif`` (not actionable). Language is
        # stamped onto each row inside this branch so the SARIF message
        # body can prefix the imported name with the producer's
        # ``language`` column (the JSON envelope keeps the per-import
        # record compact and elides the language field — only the SARIF
        # branch consumes it).
        if sarif_mode:
            from roam.output.sarif import verify_imports_to_sarif, write_sarif

            sarif_findings: list[dict] = []
            # Files the scan was asked to check but could not read are
            # emitted as their own ``unverifiable-file`` rows. Without them
            # a stale index turns every hidden unresolved import into zero
            # SARIF results and a code-scanning gate goes green on a scan
            # that never ran.
            for missing in [*result.get("files_unreadable", []), *result.get("files_syntax_unavailable", [])]:
                sarif_findings.append(
                    {
                        "file": missing,
                        "line": None,
                        "name": missing,
                        "status": "unverifiable",
                        "subject": "file",
                        "reason": "syntax_unavailable"
                        if missing in result.get("files_syntax_unavailable", [])
                        else "unreadable",
                        "language": _get_file_language(conn, missing) or "",
                        "suggestions": [],
                    }
                )
            # ``unverifiable`` import rows are EMITTED, never dropped. Dropping
            # them would delete the hallucination firewall for Go and Java
            # outright: a real `import "github.com/nope/nope"` would become
            # invisible and the document would go out with zero results, which
            # a code-scanning gate reads as clean.
            for i in result["imports"]:
                if i.get("status") not in ("unresolved", "unverifiable"):
                    continue
                lang = _get_file_language(conn, i["file"]) or ""
                sarif_findings.append(
                    {
                        "file": i["file"],
                        "line": i["line"],
                        "name": i["name"],
                        "status": i["status"],
                        "subject": "import",
                        "reason": i.get("reason"),
                        "language": lang,
                        "suggestions": i.get("suggestions", []),
                    }
                )
            click.echo(write_sarif(verify_imports_to_sarif(sarif_findings)))
            return

    imports = result["imports"]
    total = result["total"]
    resolved = result["resolved"]
    unresolved = result["unresolved"]
    files_checked = result["files_checked"]
    files_in_scope = result.get("files_in_scope", files_checked)
    syntax_unavailable = result.get("files_syntax_unavailable", [])
    unreadable_files = result.get("files_unreadable", [])
    unverifiable_files = sorted([*unreadable_files, *syntax_unavailable])
    unverifiable = len(unverifiable_files)
    unverifiable_imports = result.get("unverifiable_imports", 0)
    optional_unresolved_imports = result.get("optional_unresolved_imports", 0)
    unverifiable_languages = result.get("unverifiable_languages", [])
    # A row this command had no dependency model for is a coverage hole, not a
    # finding. It leaves the ``unresolved`` numerator and gets named here.
    unverifiable_note = ""
    if unverifiable_imports:
        reasons = []
        if unverifiable_languages:
            reasons.append("no stdlib/dependency model for " + ", ".join(unverifiable_languages))
        if any(i.get("reason") == "ambiguous_runner_config" for i in imports):
            reasons.append("multiple runner configurations can own the importer")
        if any(i.get("reason") == "type_project_unverified" for i in imports):
            reasons.append("no verified TypeScript project for the type reference")
        unverifiable_note = f"{unverifiable_imports} import{'s' if unverifiable_imports != 1 else ''} UNVERIFIABLE"
        if reasons:
            unverifiable_note += " (" + "; ".join(reasons) + ")"

    # Build verdict.
    #
    # ``unverifiable > 0`` means the scan was asked to check files it could
    # not read, so their imports were never examined. Any unresolved import
    # inside them is missing from ``unresolved``, which makes a "0 unresolved"
    # reading an assertion the command did not earn. The clean verdicts are
    # therefore gated on ``unverifiable == 0``: absent evidence resolves to
    # UNKNOWN, not to PASS.
    stale_hint = "index may be stale — run `roam index`"
    if unverifiable:
        if syntax_unavailable:
            details = [f"source syntax unavailable in {len(syntax_unavailable)} files"]
            if unreadable_files:
                details.append(f"{len(unreadable_files)} files could not be read")
            verdict = f"UNKNOWN: {unresolved} unresolved imports among {total} checked; " + ", ".join(details)
        elif unresolved:
            verdict = (
                f"{unresolved} unresolved imports out of {total} in {files_checked} files; "
                f"{unverifiable} of {files_in_scope} files UNVERIFIABLE (unreadable; {stale_hint})"
            )
        else:
            verdict = (
                f"UNKNOWN: no unresolved imports among {total} checked, but "
                f"{unverifiable} of {files_in_scope} files could not be read — "
                f"their imports were never verified ({stale_hint})"
            )
        if unverifiable_imports:
            verdict += f"; {unverifiable_note}"
    elif total == 0:
        verdict = "No imports found to verify"
    elif unresolved == 0:
        if unverifiable_imports:
            # NOT "all resolved": some were never decided.
            verdict = f"{resolved} of {total} imports resolved across {files_checked} files; {unverifiable_note}"
        elif optional_unresolved_imports:
            verdict = (
                f"{resolved} of {total} imports resolved across {files_checked} files; "
                f"{optional_unresolved_imports} optional-unresolved imports"
            )
        else:
            verdict = f"All {total} imports resolved across {files_checked} files"
    else:
        verdict = f"{unresolved} unresolved imports out of {total} in {files_checked} files"
        if unverifiable_imports:
            verdict += f"; {unverifiable_note}"

    # --- JSON output ---
    if json_mode:
        # Filter to unresolved for compact JSON; include all if few
        import_records = []
        for i in imports:
            rec = dict(i)
            if not rec["suggestions"]:
                del rec["suggestions"]
            import_records.append(rec)

        summary = {
            "verdict": verdict,
            "total_imports": total,
            "resolved": resolved,
            "unresolved": unresolved,
            "optional_unresolved": optional_unresolved_imports,
            "files_checked": files_checked,
            # The population the scan was asked about, published alongside
            # the numerator so a consumer can see the shortfall directly
            # instead of reading ``files_checked`` as if it were the total.
            "files_in_scope": files_in_scope,
            "files_unverifiable": unverifiable,
            "partial_success": bool(unverifiable) or bool(unverifiable_imports),
        }
        # Surfaced only on the degraded path so an all-Python/JS envelope stays
        # byte-identical to what consumers already parse.
        if unverifiable_imports:
            summary["unverifiable"] = unverifiable_imports
            reasons = sorted({i["reason"] for i in imports if i["status"] == "unverifiable" and i.get("reason")})
            if unverifiable_languages or not reasons:
                reasons.append("no_stdlib_model_for_language: " + ", ".join(unverifiable_languages))
            summary["incomplete_reasons"] = reasons
        payload: dict = {"imports": import_records}
        if unverifiable:
            payload["unverifiable_files"] = unverifiable_files
        if syntax_unavailable:
            payload["syntax_unavailable_files"] = syntax_unavailable
        envelope = json_envelope(
            "verify-imports",
            summary=summary,
            budget=token_budget,
            **payload,
        )
        click.echo(to_json(envelope))
        return

    # --- Text output ---
    click.echo(f"VERDICT: {verdict}")
    click.echo()

    if unresolved > 0:
        rows = []
        for i in imports:
            if i["status"] != "unresolved":
                continue
            loc_str = f"{i['file']}:{i['line']}"
            suggestions_str = ", ".join(i["suggestions"]) if i["suggestions"] else "-"
            rows.append([loc_str, i["name"], suggestions_str])

        click.echo(
            format_table(
                ["Location", "Import", "Suggestions"],
                rows,
            )
        )
        click.echo()
        click.echo(f"  {unresolved} unresolved, {resolved} resolved, {files_checked} files checked")
        click.echo()
        click.echo("  Tip: Run `roam search <name>` for more details on a symbol.")
        click.echo("       If recently added, run `roam index` to refresh.")
    elif not unverifiable and not unverifiable_imports and not optional_unresolved_imports:
        # Only claim success when nothing was left unexamined.
        if total > 0:
            click.echo(f"  All {total} imports verified successfully.")
        else:
            click.echo("  No import statements found in indexed files.")

    if optional_unresolved_imports:
        click.echo()
        click.echo(f"  {optional_unresolved_imports} optional/self imports are not installed in this environment:")
        for item in (row for row in imports if row["status"] == "optional-unresolved"):
            click.echo(f"    - {item['file']}:{item['line']}  {item['name']}")

    if unverifiable_imports:
        click.echo()
        click.echo(f"  {unverifiable_note}")
        if unverifiable_languages:
            click.echo(
                "  roam has no standard-library or package-manager model for "
                "these languages, and the index does not contain one — so "
                "'not in the index' is not evidence the import is wrong."
            )
        shown = [i for i in imports if i["status"] == "unverifiable"]
        for i in shown[:10]:
            click.echo(f"    - {i['file']}:{i['line']}  {i['name']}")
        if len(shown) > 10:
            click.echo(f"    ... and {len(shown) - 10} more")

    if syntax_unavailable:
        click.echo()
        click.echo(f"  UNVERIFIABLE: source syntax unavailable in {len(syntax_unavailable)} of {files_in_scope} files.")
        click.echo("  Check script language support and restore the required parser before re-running.")
        for missing in syntax_unavailable[:10]:
            click.echo(f"    - {missing}")
    if unreadable_files:
        click.echo()
        click.echo(f"  UNVERIFIABLE: {len(unreadable_files)} of {files_in_scope} files could not be read.")
        click.echo("  Their imports were NOT checked — this run cannot certify them clean.")
        for missing in unreadable_files[:10]:
            click.echo(f"    - {missing}")
        if len(unreadable_files) > 10:
            click.echo(f"    ... and {len(unreadable_files) - 10} more")
        click.echo()
        click.echo("  Fix: run `roam index` to refresh the index, then re-run.")
