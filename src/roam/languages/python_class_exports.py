"""Resolve Python class and function identities through explicit module exports."""

from __future__ import annotations

import ast
from functools import cache
from importlib.util import resolve_name
from pathlib import Path


class PythonClassExports:
    def __init__(self, root, files_by_path, symbols_by_name, dependencies):
        self.root = Path(root or ".")
        self.files = files_by_path
        self.symbols = symbols_by_name
        self.dependencies = dependencies
        self.bindings = cache(self._bindings)
        self._launcher = cache(self._django_launcher)
        self._scope = cache(self._project_prefix)

    def _django_launcher(self, path):
        if path not in self.files:
            return False
        try:
            tree = ast.parse((self.root / path).read_bytes())
        except (OSError, SyntaxError, ValueError):
            return False
        # A filename, comment or quoted example alone cannot establish a root.
        commands = {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and not node.level and node.module == "django.core.management"
            for alias in node.names
            if alias.name == "execute_from_command_line"
        }
        return bool(commands) and any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in commands
            for node in ast.walk(tree)
        )

    def _project_prefix(self, source_file):
        parent = source_file.rpartition("/")[0]
        while parent:
            prefix = parent + "/"
            if self._launcher(prefix + "manage.py"):
                return prefix
            parent = parent.rpartition("/")[0]
        return ""

    def _bindings(self, module, project, relative_to):
        stem = module.replace(".", "/")
        prefixes = (relative_to,) if relative_to is not None else dict.fromkeys(("", "src/", project))
        paths = [
            (prefix, p)
            for prefix in prefixes
            for suffix in (".py", "/__init__.py")
            if (p := prefix + stem + suffix) in self.files
        ]
        if len(paths) != 1:
            return None, {}
        prefix, path = paths[0]
        try:
            statements = ast.parse((self.root / path).read_bytes()).body
        except (OSError, SyntaxError, ValueError):
            return None, {}
        package = module if path.endswith("/__init__.py") else module.rpartition(".")[0]
        bindings = {}
        for direct in statements:
            pending = [direct]
            while pending:
                node = pending.pop()
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    destination = None
                    if node is direct:
                        destination = "class" if isinstance(node, ast.ClassDef) else "function"
                    bindings.setdefault(node.name, []).append(destination)
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        dest = None
                        if node is direct and isinstance(node, ast.ImportFrom):
                            try:
                                source = resolve_name("." * node.level + (node.module or ""), package)
                                # A relative re-export stays with the package
                                # that defined it, even inside a nested app.
                                dest = (source, alias.name, prefix if node.level else None)
                            except (ImportError, ValueError):
                                pass
                        bindings.setdefault(alias.asname or alias.name.split(".")[0], []).append(dest)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                    bindings.setdefault(node.id, []).append(None)
                elif not isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                        bindings.setdefault(node.name, []).append(None)
                    if isinstance(node, ast.MatchMapping) and node.rest:
                        bindings.setdefault(node.rest, []).append(None)
                    pending.extend(ast.iter_child_nodes(node))
        return path, bindings

    def resolve(self, source_file, module, name, *, allow_function=False):
        project = self._scope(source_file)
        # A file directly under src/ can use src as its package (including
        # a namespace package). Keep the conventional src/ import root for
        # nested packages unless src itself declares a package.
        root = project
        if (
            not root
            and source_file.startswith("src/")
            and source_file.count("/") > 1
            and "src/__init__.py" not in self.files
        ):
            root = "src/"
        source_module = source_file.removeprefix(root).removesuffix(".py").replace("/", ".")
        # Even the repository root ("") is a specific location. Only absolute
        # imports can search across roots and must abstain on a collision.
        relative_to = root if not module or module.startswith(".") else None
        if not module:
            module = source_module.removesuffix(".__init__")
        elif module.startswith("."):
            try:
                module = resolve_name(module, source_module.rpartition(".")[0])
            except (ValueError, ImportError):
                return None
        visited = set()
        while (module, name, relative_to) not in visited:
            visited.add((module, name, relative_to))
            path, bindings = self.bindings(module, project, relative_to)
            # A change in *any* barrel on this lookup can retarget the original
            # consumer even when the barrel declares no symbols of its own.
            if self.dependencies is not None and path and path != source_file:
                self.dependencies[source_file, module] = path
            candidates = bindings.get(name, ())
            if len(candidates) != 1 or "*" in bindings:
                break
            destination = candidates[0]
            if destination in ("class", "function"):
                if destination == "function" and not allow_function:
                    return None
                matches = [
                    sym
                    for sym in self.symbols.get(name, ())
                    if sym["file_path"] == path and sym.get("qualified_name") == name
                ]
                return matches[0] if len(matches) == 1 else None
            if not destination:
                break
            module, name, relative_to = destination
        return None
