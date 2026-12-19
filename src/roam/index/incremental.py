"""Change detection for incremental re-indexing."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath

from roam.db.connection import find_project_root
from roam.git_utils import git_status_paths, project_relative_git_paths
from roam.index.manifest import MATH_SIGNALS_VERSION, GitSnapshot, latest_manifest
from roam.index.parser import FOXPRO_MEMO_SUFFIXES, _pack_scx_sct, detect_language, memo_lookup_scope
from roam.languages.registry import JS_FAMILY_LANGUAGES


def file_hash(path: str | Path) -> str:
    """Hash the indexed representation, including FoxPro method memo bytes."""
    if str(path).lower().endswith(tuple(FOXPRO_MEMO_SUFFIXES)):
        table = Path(path)
        return hashlib.sha256(_pack_scx_sct(table, table.read_bytes(), report=False)).hexdigest()
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def file_matches_index(
    path: str | Path, mtime: float | None, digest: str | None, *, compare_content: bool = False
) -> bool:
    """Use mtime as a fast path only when a content comparison is optional."""
    if (
        not compare_content
        and mtime is not None
        and not str(path).lower().endswith(tuple(FOXPRO_MEMO_SUFFIXES))
        and abs(os.stat(path).st_mtime - mtime) < 0.001
    ):
        return True
    return file_hash(path) == digest


def _git_content_paths(conn, root: Path, snapshot: GitSnapshot) -> set[str] | None:
    """Bound timestamp-independent checks using current and previously dirty paths."""
    from roam.db.freshness import (
        _CheckDeadline,
        _git_diff_paths,
        _is_git_oid,
        _latest_index_manifest,
        _manifest_dirty_paths,
        _manifest_notes,
    )

    root = root.resolve()
    git_root = find_project_root(root)
    if not (git_root / ".git").exists():
        return set()
    row = _latest_index_manifest(conn)
    if row is None or snapshot.status is None:
        return None
    _, indexed_head, dirty_hash, notes, _ = row
    prior = _manifest_dirty_paths(dirty_hash, _manifest_notes(notes))
    if prior is None or not (_is_git_oid(indexed_head) and _is_git_oid(snapshot.head)):
        return None
    diff_paths, _, _ = _git_diff_paths(git_root, indexed_head, snapshot.head, _CheckDeadline())
    if diff_paths is None:
        # When Git cannot bound the changes, verify the whole retained set.
        return None
    return project_relative_git_paths(git_status_paths(snapshot.status).union(prior, diff_paths), root, git_root)


def js_extractor_versions_need_refresh(manifest: dict | None) -> bool:
    """Check the extractor stamps used for JS/TS and embedded script blocks."""
    from roam.languages.javascript_lang import JavaScriptExtractor
    from roam.languages.typescript_lang import TypeScriptExtractor

    versions = ((manifest or {}).get("component_versions") or {}).get("extractors")
    return (
        not isinstance(versions, dict)
        or versions.get("javascript") != JavaScriptExtractor.VERSION
        or versions.get("typescript") != TypeScriptExtractor.VERSION
    )


def python_extractor_refresh_paths(conn, manifest: dict | None) -> set[str]:
    """Keep current Python rows in a legacy index with no component manifest."""
    from roam.languages.python_lang import PythonExtractor

    versions = ((manifest or {}).get("component_versions") or {}).get("extractors")
    version = versions.get("python") if isinstance(versions, dict) else None
    if version == PythonExtractor.VERSION:
        return set()
    if version is not None:
        return {row[0] for row in conn.execute("SELECT path FROM files WHERE language='python'")}
    return {
        row[0]
        for row in conn.execute(
            "SELECT f.path FROM files f LEFT JOIN symbols s ON s.file_id=f.id WHERE f.language='python' "
            "GROUP BY f.id HAVING COUNT(s.id)=0 OR MAX(s.extractor_version IS NOT ?)",
            (PythonExtractor.VERSION,),
        )
    }


def extractor_refresh_languages(languages, manifest: dict | None) -> set[str]:
    """Compare only indexed extractors. Python and the JS family have extra scope rules."""
    from roam.languages.base import LanguageExtractor
    from roam.languages.registry import get_extractor, versioned_languages

    versions = ((manifest or {}).get("component_versions") or {}).get("extractors")
    versions = versions if isinstance(versions, dict) else {}
    candidates = set(languages).intersection(versioned_languages()) - set(JS_FAMILY_LANGUAGES) - {"python"}
    stale = set()
    for lang in candidates:
        try:
            current = str(getattr(type(get_extractor(lang)), "VERSION", LanguageExtractor.VERSION))
        except (ImportError, ValueError, AttributeError, TypeError):
            # A missing optional extractor cannot provide a reliable refresh stamp.
            continue
        if versions.get(lang) != current:
            stale.add(lang)
    return stale


def _changed_django_roots(current, stored, added, modified, removed):
    """Revisit importers when a launcher or a competing module appears or disappears."""
    roots = {p.removesuffix("manage.py") for p in (*added, *modified, *removed) if p.endswith("/manage.py")}
    changes = {p for p in (*added, *removed) if p.endswith(".py")}
    if not changes or not stored:
        return roots
    paths = current | stored
    for launcher in paths:
        if not launcher.endswith("/manage.py"):
            continue
        project = launcher.removesuffix("manage.py")
        if project in roots:
            continue
        # Compare file and package forms under the exact roots used by the
        # resolver. A previous ambiguous lookup left no dependency to follow.
        for path in changes:
            for prefix in ("", "src/", project):
                if not path.startswith(prefix):
                    continue
                stem = path.removeprefix(prefix).removesuffix(".py").removesuffix("/__init__")
                bases = ("", "src/", project) if prefix == project else (project,)
                alternatives = {base + stem + suffix for base in bases for suffix in (".py", "/__init__.py")}
                if (alternatives - {path}) & paths:
                    roots.add(project)
                    break
            if project in roots:
                break
    return roots


def _changed_js_alias_roots(current, stored, added, removed):
    """Find nested @/ source trees gaining or losing a competing outer file.

    An added target has no incoming edges, and an ambiguous alias previously
    had no resolved target. In both cases the normal neighbor walk misses it.
    """

    def split(path):
        prefix, _, relative = ("/" + path).rpartition("/src/")
        stem = os.path.splitext(relative)[0].removesuffix(".d").removesuffix("/index")
        return PurePosixPath(prefix.lstrip("/")), stem

    changed = {split(path) for path in (*added, *removed) if path.startswith("src/") or "/src/" in path}
    if not changed:
        return {}
    names = {name for _, name in changed}
    owners = {}
    for path in current | stored:
        if not (path.startswith("src/") or "/src/" in path):
            continue
        prefix, name = split(path)
        if name in names:
            owners.setdefault(name, set()).add(prefix)
    roots = {}
    for name, prefixes in owners.items():
        for prefix in prefixes:
            if any(
                outer in prefixes and ((prefix, name) in changed or (outer, name) in changed)
                for outer in prefix.parents
            ):
                roots.setdefault(prefix, set()).add(os.fsencode("@/" + name))
    return roots


@memo_lookup_scope()
def get_index_changed_files(
    conn,
    file_paths: list[str],
    root: Path,
    *,
    git_snapshot: GitSnapshot | None = None,
    package_scopes: dict | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Determine which files have been added, modified, or removed.

    Compares the given file_paths against what is stored in the database.
    Git-reported paths always use content. Other paths can use the mtime fast path.

    Args:
        conn: SQLite connection with files table populated.
        file_paths: Current list of relative file paths on disk.
        root: Project root directory.
        git_snapshot: Git state captured before reading source files.

    Returns:
        (added, modified, removed) - three lists of relative file paths.
    """
    # Load stored file state
    rows = conn.execute("SELECT path, mtime, hash, language FROM files").fetchall()
    stored = {row["path"]: (row["mtime"], row["hash"]) for row in rows}

    current_set = set(file_paths)
    stored_set = set(stored.keys())

    added = sorted(current_set - stored_set)
    removed = sorted(stored_set - current_set)

    # A package upgrade can change call extraction while source bytes stay identical.
    # Vue and Svelte script blocks can use either extractor, so refresh the family together.
    family_paths = {row["path"] for row in rows if row["language"] in JS_FAMILY_LANGUAGES}
    has_python = any(row["language"] == "python" for row in rows)
    previous = latest_manifest(conn) if rows else None
    from roam.db.freshness import _manifest_notes

    notes = _manifest_notes((previous or {}).get("notes"))
    refresh_paths = set()
    if family_paths:
        old_scopes = notes.get("js_package_scopes")
        if js_extractor_versions_need_refresh(previous) or not isinstance(old_scopes, dict):
            refresh_paths = family_paths
        else:
            if package_scopes is None:
                from roam.languages.js_package_entry import package_scope_snapshot

                package_scopes = package_scope_snapshot(root, file_paths)
            changed_dirs = {
                directory for directory, entry in package_scopes.items() if entry != old_scopes.get(directory)
            }
            if changed_dirs:
                refresh_paths = {path for path in family_paths if PurePosixPath(path).parent.as_posix() in changed_dirs}
        alias_roots = _changed_js_alias_roots(current_set, stored_set, added, removed)
        if alias_roots:
            for path in family_paths & current_set:
                groups = [alias_roots[p] for p in PurePosixPath(path).parents if p in alias_roots]
                if not groups:
                    continue
                try:
                    source = (root / path).read_bytes()
                except OSError:
                    refresh_paths.add(path)
                    continue
                if any(alias in source for aliases in groups for alias in aliases):
                    refresh_paths.add(path)
    if has_python:
        refresh_paths.update(python_extractor_refresh_paths(conn, previous))

    if rows:
        # A previous build can mix old and new bits, even with no change in
        # their total. Reparse owners of *all* stored signals exactly once.
        if notes.get("math_signals_version") != MATH_SIGNALS_VERSION:
            refresh_paths.update(
                row[0]
                for row in conn.execute(
                    "SELECT path FROM files WHERE id IN "
                    "(SELECT s.file_id FROM math_signals m JOIN symbols s ON s.id=m.symbol_id)"
                )
            )
        retry = notes.get("math_signals_retry")
        if isinstance(retry, list):
            refresh_paths.update(path for path in retry if isinstance(path, str))
        stale = extractor_refresh_languages({row["language"] for row in rows}, previous)
        for row in rows:
            # Previously unrecognized extensions may already have file-only rows.
            if row["language"] in stale or (not row["language"] and detect_language(row["path"]) is not None):
                refresh_paths.add(row["path"])

    modified = []
    content_paths = _git_content_paths(conn, root, git_snapshot) if git_snapshot is not None and stored else set()
    for path in sorted(current_set & stored_set):
        full_path = root / path
        stored_mtime, stored_hash = stored[path]
        try:
            if path in refresh_paths or not file_matches_index(
                full_path, stored_mtime, stored_hash, compare_content=content_paths is None or path in content_paths
            ):
                modified.append(path)
        except OSError:
            # File disappeared between discovery and check
            removed.append(path)

    # A nested Django launcher can establish or retire an import root even
    # when no previous edge existed to invalidate its consumers.
    changed_roots = _changed_django_roots(current_set, stored_set, added, modified, removed) if has_python else set()
    if changed_roots:
        modified = sorted(
            set(modified)
            | {
                path
                for path in (current_set & stored_set) - set(removed)
                if path.endswith(".py") and path.startswith(tuple(changed_roots))
            }
        )
    return added, modified, removed
