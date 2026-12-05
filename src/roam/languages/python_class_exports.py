"""Resolve class identities from explicit Python module declarations or re-exports."""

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

    def _bindings(self, module):
        stem = module.replace(".", "/")
        paths = [
            p
            for prefix in ("", "src/")
            for suffix in (".py", "/__init__.py")
            if (p := prefix + stem + suffix) in self.files
        ]
        if len(paths) != 1:
            return None, {}
        path = paths[0]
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
                    destination = "class" if node is direct and isinstance(node, ast.ClassDef) else None
                    bindings.setdefault(node.name, []).append(destination)
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        dest = None
                        if node is direct and isinstance(node, ast.ImportFrom):
                            try:
                                source = resolve_name("." * node.level + (node.module or ""), package)
                                dest = (source, alias.name)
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

    def resolve(self, source_file, module, name):
        source_module = source_file.removeprefix("src/").removesuffix(".py").replace("/", ".")
        if not module:
            module = source_module.removesuffix(".__init__")
        elif module.startswith("."):
            try:
                module = resolve_name(module, source_module.rpartition(".")[0])
            except (ValueError, ImportError):
                return None
        visited = set()
        while (module, name) not in visited:
            visited.add((module, name))
            path, bindings = self.bindings(module)
            # A change in *any* barrel on this lookup can retarget the original
            # consumer even when the barrel declares no symbols of its own.
            if self.dependencies is not None and path and path != source_file:
                self.dependencies[source_file, module] = path
            candidates = bindings.get(name, ())
            if len(candidates) != 1 or "*" in bindings:
                break
            destination = candidates[0]
            if destination == "class":
                matches = [
                    sym
                    for sym in self.symbols.get(name, ())
                    if sym["file_path"] == path and sym.get("qualified_name") == name
                ]
                return matches[0] if len(matches) == 1 else None
            if not destination:
                break
            module, name = destination
        return None
