"""Shared JS/TS source-path candidates (not a full compiler resolver)."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

# Vite 7's DEFAULT_EXTENSIONS probes these 7 suffixes in declaration order.
_VITE_EXTENSIONS = (".mjs", ".js", ".mts", ".ts", ".jsx", ".tsx", ".json")


def vite_alias_target(root: Path, replacement: str, *, asset: bool = False) -> str | None:
    """Find a repository file using Vite's default local-file lookup, in order."""
    try:
        base = (root / replacement).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if not base.is_relative_to(root):
        return None
    candidates = [base]
    if not asset:
        if base.suffix in {".js", ".mjs", ".cjs", ".jsx"}:
            candidates.append(base.with_suffix(base.suffix.replace("js", "ts")))
            if base.suffix == ".js":
                candidates.append(base.with_suffix(".tsx"))
        candidates.extend(Path(str(base) + ext) for ext in _VITE_EXTENSIONS)
        # A package manifest can choose a different entry under exports or main.
        if base.is_dir() and not (base / "package.json").exists():
            candidates.extend(base / ("index" + ext) for ext in _VITE_EXTENSIONS)
    for candidate in candidates:
        if candidate.is_file():
            try:
                path = candidate.resolve()
            except (OSError, RuntimeError, ValueError):
                return None
            return path.relative_to(root).as_posix() if path.is_relative_to(root) else None
    return None


def source_path_candidates(path: str) -> tuple[str, ...]:
    """Expand a normalized import path using TypeScript extension substitution.

    An explicit runtime extension is replaced, not appended: ``a.js`` may
    name ``a.ts`` but never ``a.js.ts``. Extensionless paths additionally
    support directory index files and the SFC extensions used by bundlers.
    See https://www.typescriptlang.org/docs/handbook/modules/reference.html#file-extension-substitution.
    Package exports, compiler aliases and runtime existence are separate checks.
    """
    path = path.replace("\\", "/")
    suffix = PurePosixPath(path).suffix
    substitutions = {
        ".js": (".ts", ".tsx", ".d.ts", ".js", ".jsx"),
        ".jsx": (".tsx", ".d.ts", ".jsx"),
        ".mjs": (".mts", ".d.mts", ".mjs"),
        ".cjs": (".cts", ".d.cts", ".cjs"),
    }
    if suffix in substitutions:
        stem = path[: -len(suffix)]
        return tuple(stem + ext for ext in substitutions[suffix])
    extensions = (".ts", ".tsx", ".d.ts", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs", ".json", ".vue", ".svelte")
    if suffix in extensions:
        return (path,)
    # A dot inside a file name (`./app.service`, `./user.dto`) is not an extension.
    return (path, *(path + ext for ext in extensions), *(path + "/index" + ext for ext in extensions))


class ModuleExports:
    """Read explicit local module exports for one resolution pass.

    Local paths use ordered source-path candidates. Duplicate definitions and
    conflicting star exports stay unresolved. Cached AST summaries include
    symbol-free barrels. Cycles stop at the visited module.
    """

    def __init__(self, root, symbols_by_name, *, package_scopes=None):
        from pathlib import Path

        self.root = Path(root or ".")
        self.by_file = {}
        for symbols in symbols_by_name.values():
            for symbol in symbols:
                self.by_file.setdefault(symbol.get("file_path"), []).append(symbol)
        self.cache = {}
        self.instances = set()
        self.class_bases = {}
        self.forwarded_types = {}
        self.alias_rules = {}
        self.source_roots = {}
        self.package_entries = {PurePosixPath(k): v for k, v in (package_scopes or {}).items()}

    def module_path(self, source_file, module):
        import posixpath

        if module.startswith("."):
            bases = [posixpath.normpath(posixpath.join(posixpath.dirname(source_file), module))]
        else:
            bases = self._aliased(source_file, module)
            if bases is None and module.startswith("@/"):
                return self._source_alias(source_file, module[2:])
        for base in bases or ():
            found = next((p for p in source_path_candidates(base) if (self.root / p).is_file()), None)
            if found:
                return found
        if not module.startswith((".", "/")):
            from roam.languages.js_package_entry import package_self_source

            return package_self_source(self.root, source_file, module, self.package_entries)
        return None

    def _source_alias(self, source_file, suffix):
        """Conventional @/ fallback for a source tree or its sibling test tree.

        A nested app can be indexed alongside other apps. Only look along
        the importer's own ancestry. Without a configured mapping, a second
        plausible target in an outer source tree is ambiguous.
        """
        if any(part in {"", ".", ".."} for part in suffix.split("/")) or "\\" in suffix:
            return None
        directory = PurePosixPath(source_file).parent
        if directory not in self.source_roots:
            roots = {}
            for parent in (directory, *directory.parents):
                if parent.name in {"src", "tests", "test", "__tests__"}:
                    roots[parent.parent / "src"] = None
            roots[PurePosixPath("src")] = None
            self.source_roots[directory] = [p for p in roots if (self.root / p).is_dir()]

        target = None
        for root in self.source_roots[directory]:
            paths = source_path_candidates((root / suffix).as_posix())
            found = next((p for p in paths if (self.root / p).is_file()), None)
            if target is None:
                if not found:  # No target in the nearest tree. Do not borrow an outer one.
                    return None
                target = found
            elif found:
                return None
        return target

    def _aliased(self, source_file, module):
        """Targets of ``compilerOptions.paths`` for ``module``, in the order TypeScript tries them."""
        best, targets = -1, []
        for pattern, replacements in self._rules_for(source_file):
            prefix, star, suffix = pattern.partition("*")
            if not star:
                if module == pattern and len(pattern) > best:
                    best, targets = len(pattern), list(replacements)
            elif module.startswith(prefix) and module.endswith(suffix) and len(module) >= len(prefix) + len(suffix):
                if len(prefix) > best:
                    middle = module[len(prefix) : len(module) - len(suffix)]
                    best, targets = len(prefix), [r.replace("*", middle, 1) for r in replacements]
        return targets if best >= 0 else None

    def _rules_for(self, source_file):
        """Path rules of the nearest tsconfig/jsconfig above the file that has any (``extends`` followed)."""
        import posixpath

        directory = posixpath.dirname(source_file.replace("\\", "/"))
        while True:
            if directory not in self.alias_rules:
                rules = None
                for name in ("tsconfig.json", "jsconfig.json"):
                    config = posixpath.join(directory, name) if directory else name
                    if (self.root / config).is_file():
                        rules = self._config_rules(config, set())
                        if rules:
                            break
                self.alias_rules[directory] = rules or []
            if self.alias_rules[directory] or not directory:
                return self.alias_rules[directory]
            directory = posixpath.dirname(directory)

    def _config_rules(self, config, seen):
        import json
        import posixpath
        import re

        if config in seen:
            return []
        seen.add(config)
        try:
            text = (self.root / config).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            return []
        # tsconfig is JSON with comments and trailing commas.
        text = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", text, flags=re.S)
        text = re.sub(r",(\s*[}\]])", r"\1", text)
        try:
            data = json.loads(text)
        except ValueError:
            return []
        options = data.get("compilerOptions") if isinstance(data, dict) else None
        here = posixpath.dirname(config)
        paths = options.get("paths") if isinstance(options, dict) else None
        if isinstance(paths, dict):
            base = posixpath.normpath(posixpath.join(here, options.get("baseUrl") or "."))
            return [
                (pattern, [posixpath.normpath(posixpath.join(base, t)) for t in targets])
                for pattern, targets in paths.items()
                if isinstance(targets, list) and all(isinstance(t, str) for t in targets)
            ]
        parent = data.get("extends") if isinstance(data, dict) else None
        if isinstance(parent, str) and parent.startswith("."):
            parent = posixpath.normpath(posixpath.join(here, parent))
            if not parent.endswith(".json"):
                parent += ".json"
            return self._config_rules(parent, seen)
        return []

    def _summary(self, path):
        if path in self.cache:
            return self.cache[path]
        exports, stars = {}, []
        self.cache[path] = exports, stars
        from roam.index.parser import detect_language
        from roam.parser_pack import get_parser

        language = detect_language(path)
        if language not in {"javascript", "typescript", "tsx", "vue", "svelte"}:
            return exports, stars
        try:
            source = (self.root / path).read_bytes()
            if language in {"vue", "svelte"}:
                from roam.languages.js_imports import component_script_source

                source, language = component_script_source(source)
                if language not in {"typescript", "tsx"}:
                    return exports, stars
            tree = get_parser(language).parse(source)
        except (OSError, ValueError):
            return exports, stars

        from roam.languages.javascript_lang import JavaScriptExtractor
        from roam.languages.js_module_use import recover_import_type_tree

        tree = recover_import_type_tree(source, language, tree)
        extractor = JavaScriptExtractor()
        imports = extractor._module_import_bindings(tree.root_node, source)
        self.class_bases[path] = extractor.class_bases(tree.root_node, source, imports=imports)

        def text(node):
            return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace") if node is not None else ""

        def add(name, local, module=None):
            exports.setdefault(name, []).append((local, module))

        for stmt in tree.root_node.named_children:
            if stmt.type == "expression_statement":
                # CommonJS: module.exports = { a, b: c }
                assignment = stmt.named_children[0] if stmt.named_children else None
                if assignment is not None and assignment.type == "assignment_expression":
                    left, right = assignment.child_by_field_name("left"), assignment.child_by_field_name("right")
                    if text(left) == "module.exports" and right is not None and right.type == "object":
                        for prop in right.named_children:
                            if prop.type == "shorthand_property_identifier":
                                add(text(prop), text(prop))
                            elif prop.type == "pair":
                                value = prop.child_by_field_name("value")
                                if value is not None and value.type == "identifier":
                                    add(text(prop.child_by_field_name("key")), text(value))
                continue
            if stmt.type != "export_statement":
                continue
            module_node = stmt.child_by_field_name("source")
            module = text(module_node).strip("'\"") if module_node is not None else None
            tokens = {n.type for n in stmt.children}
            if "default" in tokens or "=" in tokens:
                name = "default" if "default" in tokens else "export="
                declaration = stmt.child_by_field_name("declaration") or stmt.child_by_field_name("value")
                if declaration is None:
                    declaration = next((n for n in stmt.named_children if n.type == "identifier"), None)
                local = declaration.child_by_field_name("name") if declaration is not None else None
                if local is None and declaration is not None and declaration.type == "identifier":
                    local = declaration
                if local is None and declaration is not None and declaration.type == "new_expression":
                    ctor = declaration.child_by_field_name("constructor")
                    if ctor is not None and ctor.type == "identifier":
                        local = ctor
                        self.instances.add((path, name))
                if local is not None:
                    add(name, text(local))
                continue
            clause = next((n for n in stmt.named_children if n.type == "export_clause"), None)
            if clause is not None:
                for spec in clause.named_children:
                    local = spec.child_by_field_name("name")
                    alias = spec.child_by_field_name("alias") or local
                    if local is not None:
                        add(text(alias), text(local), module)
                        # import type { A as B } from "m"; export type { B as C }
                        # Retain this route only for an explicitly exported name.
                        if module is None and text(local) in imports:
                            self.forwarded_types[path, text(local)] = imports[text(local)]
            elif "*" in tokens and module:
                stars.append(module)
            else:
                declaration = stmt.child_by_field_name("declaration")
                if declaration is not None:
                    local = declaration.child_by_field_name("name")
                    if local is not None:
                        add(text(local), text(local))
                    for child in declaration.named_children:
                        if child.type == "variable_declarator":
                            local = child.child_by_field_name("name")
                            if local is not None and local.type == "identifier":
                                add(text(local), text(local))
        return exports, stars

    def class_base(self, path, owner):
        self._summary(path)
        return self.class_bases.get(path, {}).get(owner)

    def is_instance_export(self, path, name):
        """True when ``name`` is exported as ``new Class()`` (not the class itself)."""
        self._summary(path)
        return (path, name) in self.instances

    def resolve(self, path, name, visited=frozenset(), *, type_only=False, namespace=None):
        # None distinguishes unresolved/ambiguous module evidence from a
        # known module which simply does not export this name. Barrels must
        # propagate the former rather than silently select another branch.
        if path is None:
            return None
        # A component script can explicitly export a type. Its internal
        # values are not automatically the runtime API of the component.
        if path.lower().endswith((".vue", ".svelte")) and namespace != "type":
            return []
        if path in visited:
            return []
        if "." in name:
            root, suffix = name.split(".", 1)
            owners = self.resolve(path, root, visited) or []
            if len(owners) != 1 or owners[0].get("kind") != "namespace":
                return None
            owner = owners[0]
            qualified = owner["qualified_name"] + "." + suffix
            return [s for s in self.by_file.get(owner["file_path"], []) if s.get("qualified_name") == qualified]
        visited = visited | {path}
        exports, stars = self._summary(path)
        found = []
        if name in exports:
            # Repeated declarations may describe one value (TS overloads or
            # a type/value pair). Distinct re-export identities stay ambiguous;
            # actual duplicate owners are retained below for owner selection.
            identities = set(exports[name])
            if len(identities) != 1:
                return None
            local, module = next(iter(identities))
            if module:
                return self.resolve(
                    self.module_path(path, module), local, visited, type_only=type_only, namespace=namespace
                )
            symbols = [s for s in self.by_file.get(path, []) if s.get("qualified_name") == local]
            if type_only:
                # Receiver owners must be able to declare members.
                return [s for s in symbols if s.get("kind") in {"class", "interface"}]
            if namespace == "type":
                forwarded = self.forwarded_types.get((path, local))
                if forwarded and not symbols:
                    origin, imported = forwarded
                    if imported != "*":
                        return self.resolve(self.module_path(path, origin), imported, visited, namespace=namespace)
                return [s for s in symbols if s.get("kind") in {"class", "interface", "type_alias", "enum"}]
            values = [s for s in symbols if s.get("kind") not in {"type_alias", "interface"}]
            if namespace == "value":
                return values
            return values or symbols
        if name in {"default", "export="}:
            return []  # export * never forwards a default/export assignment
        for module in stars:
            branch = self.resolve(
                self.module_path(path, module), name, visited, type_only=type_only, namespace=namespace
            )
            if branch is None:
                return None
            found.extend(branch)
        return list({s["id"]: s for s in found}.values())
