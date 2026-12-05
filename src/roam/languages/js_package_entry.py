"""Read a local package's root self-reference from its declared entry points."""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath

_SOURCE_SUFFIXES = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"}


def _entry_from_manifest(manifest: Path, root: Path) -> tuple[str, str] | None:
    try:
        if manifest.stat().st_size > 1_000_000 or not manifest.resolve().is_relative_to(root.resolve()):
            return None
        data = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError, RecursionError, RuntimeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("name"), str):
        return None

    # Only the root export is relevant for a reference to the package's exact name.
    exports = data.get("exports")
    if isinstance(exports, dict) and "." in exports:
        if any(not key.startswith(".") for key in exports):
            return None
        exports = exports["."]
    if isinstance(exports, str):
        targets = {exports}
    elif isinstance(exports, dict) and exports and exports.keys() <= {"import", "require", "default", "types"}:
        # Module lookup is shared by ESM and CommonJS. A branch available to
        # only one consumer does not establish a common runtime entry.
        if "default" not in exports and not {"import", "require"} <= exports.keys():
            return None
        runtime = [value for key, value in exports.items() if key != "types"]
        if not runtime or not all(isinstance(value, str) for value in runtime):
            return None
        targets = set(runtime)
    else:
        return None

    if targets <= {"./dist/index.js", "./dist/index.cjs"}:
        # cm-buildhelper's single literal input supplies both of these bundle formats.
        # Inspect the declaration without executing the package's prepare script.
        deps = (data.get("dependencies"), data.get("devDependencies"))
        scripts = data.get("scripts")
        prepare = scripts.get("prepare") if isinstance(scripts, dict) else None
        match = re.fullmatch(r"cm-buildhelper[ \t]+([a-zA-Z0-9_./-]+)", prepare) if isinstance(prepare, str) else None
        if match and any(isinstance(group, dict) and "@codemirror/buildhelper" in group for group in deps):
            targets = {"./" + match[1].removeprefix("./")}
    if len(targets) != 1:
        return None
    entry = next(iter(targets))
    relative = PurePosixPath(entry)
    if not entry.startswith("./") or "\\" in entry or ".." in relative.parts or relative.suffix not in _SOURCE_SUFFIXES:
        return None
    if entry.endswith((".d.ts", ".d.mts", ".d.cts")):
        return None
    source = manifest.parent / relative
    try:
        if not source.resolve().is_relative_to(manifest.parent.resolve()) or not source.is_file():
            return None
    except (OSError, RuntimeError):
        return None
    return data["name"], source.relative_to(root).as_posix()


def _nearest_package_entry(root: Path, path: PurePosixPath, cache: dict) -> tuple[str, str] | None:
    if path.is_absolute() or ".." in path.parts:
        return None
    visited = []
    package = None
    for directory in path.parents:
        if directory in cache:
            package = cache[directory]
            break
        visited.append(directory)
        manifest = root / directory / "package.json"
        if manifest.is_file():
            package = _entry_from_manifest(manifest, root)
            break
    for directory in visited:
        cache[directory] = package
    return package


def package_self_source(root: Path, source_file: str, module: str, cache: dict) -> str | None:
    """Resolve an exact self-import inside the nearest package scope, caching each directory."""
    package = _nearest_package_entry(root, PurePosixPath(source_file), cache)
    return package[1] if package is not None and package[0] == module else None


def package_scope_snapshot(root: Path, file_paths: list[str]) -> dict[str, list[str] | None]:
    """Capture each JS source directory's effective self-import before resolving any edges."""
    from roam.index.parser import detect_language
    from roam.languages.registry import JS_FAMILY_LANGUAGES

    scopes = {}
    cache = {}
    for file_path in file_paths:
        if detect_language(file_path) not in JS_FAMILY_LANGUAGES:
            continue
        path = PurePosixPath(file_path)
        directory = path.parent.as_posix()
        if directory not in scopes:
            entry = _nearest_package_entry(root, path, cache)
            scopes[directory] = list(entry) if entry else None
    return scopes
