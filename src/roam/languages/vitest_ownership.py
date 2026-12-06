"""Determine Vitest ownership from test registration and local runtime import paths."""

from __future__ import annotations

import hashlib
import posixpath
from collections import deque
from functools import cached_property
from pathlib import Path

from roam.languages.js_imports import JsImportSyntaxUnavailable, _literal_value
from roam.languages.js_module_use import _pattern_names, module_use_tree
from roam.languages.js_resolution import source_path_candidates, vite_alias_target
from roam.parser_pack import DownloadError, LanguageNotFoundError, get_parser

# The module scanner reads 8 JS/TS suffixes and the script regions of 2 component formats.
_LANGUAGES = {
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".vue": "vue",
    ".svelte": "svelte",
}
_REGISTRARS = {b"test", b"it", b"describe", b"suite", b"bench"}
_MODIFIERS = {b"only", b"skip", b"todo", b"fails", b"concurrent", b"sequential", b"each", b"for", b"skipIf", b"runIf"}
_VALUE_USES = {"value_import", "dynamic_import", "side_effect_import", "value_reexport"}


def _registration_call(node, names, namespaces, *, playwright):
    """Recognize a module-level it(), viTest.describe(), or test.each(...)(...)."""
    while node.type in ("parenthesized_expression", "await_expression"):
        node = next((child for child in node.named_children if child.type != "comment"), None)
        if node is None:
            return False
    if node.type != "call_expression":
        return False
    callee = node.child_by_field_name("function")
    members = []
    invoked_builders = 0
    while callee is not None:
        if callee.type == "call_expression":
            invoked_builders += 1
            callee = callee.child_by_field_name("function")
        elif callee.type == "member_expression":
            field = callee.child_by_field_name("property")
            if field is None:
                return False
            members.append(field.text)
            callee = callee.child_by_field_name("object")
        else:
            break
    if callee is None or callee.type != "identifier":
        return False
    if callee.text in namespaces and members and members[-1] in ({b"test"} if playwright else _REGISTRARS):
        members.pop()
    elif callee.text not in names:
        return False
    modifiers = {b"describe", b"only", b"skip", b"fixme", b"fail", b"serial", b"parallel"} if playwright else _MODIFIERS
    if not playwright and sum(m in {b"each", b"for", b"skipIf", b"runIf"} for m in members) > invoked_builders:
        return False
    return all(member in modifiers for member in members)


def _registers(statement, names, namespaces, playwright):
    if statement.type == "expression_statement":
        return any(
            _registration_call(expr, names, namespaces, playwright=playwright)
            for expr in statement.named_children
            if expr.type != "comment"
        )
    if statement.type not in {
        "for_in_statement",
        "for_statement",
        "statement_block",
        "if_statement",
        "else_clause",
        "while_statement",
        "do_statement",
    }:
        return False
    # These blocks execute in module scope, but loop and block declarations
    # can introduce a different local binding under the same test/it spelling.
    shadows = {n.text for n in _pattern_names(statement.child_by_field_name("left"))}
    for child in statement.named_children:
        if child.type in {"lexical_declaration", "variable_declaration"}:
            for var in child.named_children:
                shadows.update(n.text for n in _pattern_names(var.child_by_field_name("name")))
        elif child.type in {"function_declaration", "class_declaration"}:
            shadows.update(n.text for n in _pattern_names(child.child_by_field_name("name")))
    return any(
        _registers(child, names - shadows, namespaces - shadows, playwright) for child in statement.named_children
    )


def _bindings(statement):
    """Yield (imported name, local spelling) for ordinary ESM bindings."""
    clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
    if clause is None:
        return
    for bindings in clause.named_children:
        if bindings.type == "namespace_import":
            for child in bindings.named_children:
                if child.type == "identifier":
                    yield b"*", child.text
        elif bindings.type == "named_imports":
            for specifier in bindings.named_children:
                name = specifier.child_by_field_name("name")
                if name is not None and not any(c.type == "type" for c in specifier.children):
                    alias = specifier.child_by_field_name("alias")
                    yield name.text, alias.text if alias is not None else name.text


def _syntax(source, language):
    if language not in {"javascript", "typescript", "tsx"}:
        return ()
    try:
        raw = source.encode("utf-8")
        tree = get_parser(language).parse(raw)
        if tree.root_node.has_error:
            tree = module_use_tree(raw, language, tree)
        return tree.root_node.named_children
    except (DownloadError, LanguageNotFoundError, RuntimeError, LookupError, ValueError):
        return ()


_PLAYWRIGHT = {b"playwright/test", b"@playwright/test"}


def _authored_entry(source, language, *, fixture=None):
    playwright = fixture is not None
    if not playwright and "vitest" not in source:
        return False
    statements = _syntax(source, language)
    names, namespaces = set(), set()
    for stmt in statements:
        if stmt.type != "import_statement" or any(c.type == "type" for c in stmt.children):
            continue
        spec = stmt.child_by_field_name("source")
        if spec is None:
            continue
        module = spec.text[1:-1]
        if playwright and module in _PLAYWRIGHT:
            registrars = {b"test"}
        elif not playwright and module == b"vitest":
            registrars = _REGISTRARS
        elif playwright:
            bindings = list(_bindings(stmt))
            if not bindings:
                continue
            registrars = fixture(module.decode("utf-8"))
        else:
            continue
        for name, local in _bindings(stmt):
            if name in registrars:
                names.add(local)
            elif name == b"*" and registrars:
                namespaces.add(local)
    if not (names or namespaces):
        return False
    return any(_registers(statement, names, namespaces, playwright) for statement in statements)


def _fixture_test_exports(source, language):
    """Direct Playwright test reexports and test.extend() fixture definitions."""
    if "playwright" not in source:
        return set()
    statements = _syntax(source, language)
    bases = set()
    for stmt in statements:
        spec = stmt.child_by_field_name("source")
        if stmt.type == "import_statement" and spec is not None and spec.text[1:-1] in _PLAYWRIGHT:
            if not any(c.type == "type" for c in stmt.children):
                bases.update(local for name, local in _bindings(stmt) if name == b"test")
    exports = set()
    for stmt in statements:
        if stmt.type != "export_statement" or any(c.type == "type" for c in stmt.children):
            continue
        source_node = stmt.child_by_field_name("source")
        names = bases if source_node is None else {b"test"} if source_node.text[1:-1] in _PLAYWRIGHT else set()
        for child in stmt.named_children:
            if child.type == "export_clause":
                for binding in child.named_children:
                    local = binding.child_by_field_name("name")
                    if (
                        local is not None
                        and local.text in names
                        and not any(c.type == "type" for c in binding.children)
                    ):
                        alias = binding.child_by_field_name("alias")
                        exports.add(alias.text if alias is not None else local.text)
            if child.type != "lexical_declaration":
                continue
            for var in child.named_children:
                name = var.child_by_field_name("name")
                value = var.child_by_field_name("value")
                if name is None or value is None or value.type != "call_expression":
                    continue
                method = value.child_by_field_name("function")
                if method is not None and method.type == "member_expression":
                    obj = method.child_by_field_name("object")
                    prop = method.child_by_field_name("property")
                    if obj is not None and obj.text in bases and prop is not None and prop.text == b"extend":
                        exports.add(name.text)
    return exports


def _named_exports(source, language):
    """Local value declarations and named forwarding clauses, kept distinct from TS types."""
    declarations, forwarded = set(), {}
    if language not in {"typescript", "tsx", "javascript"}:
        return declarations, forwarded
    try:
        tree = get_parser(language).parse(source.encode("utf-8"))
    except (DownloadError, LanguageNotFoundError, RuntimeError, LookupError, ValueError):
        return declarations, forwarded
    for stmt in tree.root_node.named_children:
        if stmt.type != "export_statement" or any(c.type == "type" for c in stmt.children):
            continue
        decl = stmt.child_by_field_name("declaration")
        if decl is not None:
            if decl.type in {"function_declaration", "generator_function_declaration", "class_declaration"}:
                name = decl.child_by_field_name("name")
                if name is not None:
                    declarations.add(name.text)
            elif decl.type in {"lexical_declaration", "variable_declaration"}:
                for var in decl.named_children:
                    name = var.child_by_field_name("name")
                    if name is not None and name.type == "identifier":
                        declarations.add(name.text)
        spec = stmt.child_by_field_name("source")
        clause = next((c for c in stmt.named_children if c.type == "export_clause"), None)
        if spec is not None and clause is not None:
            key = stmt.start_point.row + 1, _literal_value(spec.text[1:-1].decode("utf-8"))
            forwarded.setdefault(key, set()).update(
                name.text
                for binding in clause.named_children
                if not any(c.type == "type" for c in binding.children)
                if (name := binding.child_by_field_name("name")) is not None
            )
    return declarations, forwarded


class VitestOwnership:
    """Lazy, per-scan ownership from the complete index, including on filtered verifications."""

    def __init__(self, root, indexed_paths, configs=None):
        self.root = Path(root).resolve()
        self.files = frozenset(indexed_paths)
        self._configs = None if configs is None else tuple(configs)
        self._registrations = {}
        self._reachable = {}
        self._syntax_cache = {}
        self._exports = {}
        self._fixture_exports = {}
        self._resolved = {}

    @cached_property
    def configs(self):
        if self._configs is not None:
            return self._configs
        from roam.languages.vitest_config import discover_vitest_configs

        return tuple(discover_vitest_configs(self.root, self.files))

    @cached_property
    def _languages(self):
        return {
            f: _LANGUAGES[ext]
            for f in self.files
            if (ext := posixpath.splitext(f)[1].lower()) in _LANGUAGES and not f.endswith((".d.ts", ".d.mts", ".d.cts"))
        }

    def _read(self, file):
        try:
            full = (self.root / file).resolve()
            return full.read_text(encoding="utf-8-sig", errors="replace") if full.is_relative_to(self.root) else ""
        except (OSError, RuntimeError, ValueError):
            return ""

    def scan_modules(self, file, source, language, *, spellings, module_uses, declaration_file=False):
        """Share scanner evidence with traversals, retaining partial results and original spellings."""
        from roam.languages.js_imports import js_module_specifiers

        signature = (hashlib.blake2b(source.encode("utf-8"), digest_size=16).digest(), language, declaration_file)
        cached = self._syntax_cache.get(file)
        if cached is None or cached[0] != signature:
            original, uses, error = {}, {}, None
            try:
                options = {"declaration_file": True} if declaration_file else {}
                records = js_module_specifiers(source, language, spellings=original, module_uses=uses, **options)
            except JsImportSyntaxUnavailable as exc:
                records, error = exc.records, str(exc)
            cached = self._syntax_cache[file] = (signature, records, original, uses, error)
        _, records, original, uses, error = cached
        if spellings is not None:
            spellings.update(original)
        if module_uses is not None:
            module_uses.update(uses)
        if error is not None:
            raise JsImportSyntaxUnavailable(error, records)
        return records

    def _target(self, file, specifier, config):
        if "?" in specifier or "#" in specifier or "\x00" in specifier:
            return None
        if specifier.startswith(("./", "../")):
            stem = posixpath.normpath(posixpath.join(posixpath.dirname(file), specifier))
        elif config is not None:
            stem = config.rewrite(specifier)
        else:
            key = ("playwright-tsconfig", file, specifier)
            if key not in self._resolved:
                options = self._playwright_scopes.compiler_targets(file, specifier)
                self._resolved[key] = next(
                    (target for mapped in options if (target := self._target("", "./" + mapped, None)) is not None),
                    None,
                )
            return self._resolved[key]
        if stem is None or stem.startswith("../"):
            return None
        key = (config is not None, stem)
        if key not in self._resolved:
            if config is not None:
                target = vite_alias_target(self.root, stem)
            elif stem in self.files:
                target = stem
            else:
                candidates = [p for p in source_path_candidates(stem) if p in self._languages]
                target = candidates[0] if len(candidates) == 1 else None
            self._resolved[key] = target if target in self._languages else None
        return self._resolved[key]

    def _direct(self, file, config, possible=False):
        playwright = config is None
        if playwright:
            if self._playwright_scopes.selection(file) != ("possible" if possible else "confirmed"):
                return False
        elif file in (*config.setup_files, *config.global_setup):
            return True
        elif not (config.matches_entry(file) if config.scope_known else config.potential_entry(file)):
            return False
        key = (file, playwright)
        if key not in self._registrations:

            def fixture(spec):
                target = self._target(file, spec, None)
                if target is None:
                    return ()
                if target not in self._fixture_exports:
                    self._fixture_exports[target] = _fixture_test_exports(self._read(target), self._languages[target])
                return self._fixture_exports[target]

            self._registrations[key] = _authored_entry(
                self._read(file), self._languages[file], fixture=fixture if playwright else None
            )
        return self._registrations[key]

    def _neighbors(self, file, config):
        cached = self._syntax_cache.get(file)
        if cached is None:
            try:
                self.scan_modules(file, self._read(file), self._languages[file], spellings=None, module_uses=None)
            except JsImportSyntaxUnavailable:
                pass  # The cache retains verified regions of partially supported files.
            cached = self._syntax_cache[file]
        _, modules, _, uses, _ = cached
        for row in modules:
            use = uses.get(row)
            if use not in _VALUE_USES and (row[2] != "export" or use != "unknown"):
                continue
            target = self._target(file, row[1], config)
            if target is None:
                continue
            if use in _VALUE_USES:
                yield target
                continue
            if file not in self._exports:
                self._exports[file] = _named_exports(self._read(file), self._languages[file])
            names = self._exports[file][1].get(row[:2], set())
            if names and target not in self._exports:
                self._exports[target] = _named_exports(self._read(target), self._languages[target])
            if names and names & self._exports[target][0]:
                yield target

    def _owns(self, file, config, possible=False):
        key = (config.path if config is not None else None, possible)
        if key not in self._reachable:
            if self._direct(file, config, possible):
                return True
            seen = {p for p in self._languages if self._direct(p, config, possible)}
            self._reachable[key] = (seen, deque(seen))
        seen, pending = self._reachable[key]
        # Pause a breadth-first traversal once this target is reached. A later
        # query resumes the same queue and never repeats an earlier expansion.
        while file not in seen and pending:
            for target in self._neighbors(pending.popleft(), config):
                if target not in seen:
                    seen.add(target)
                    pending.append(target)
        return file in seen

    def owners_for(self, file):
        """Return verified Vitest owners and competing configs with uncertain selectors."""
        if file not in self._languages:
            return ()
        owners = tuple(c for c in self.configs if self._owns(file, c))
        return owners if any(c.scope_known for c in owners) else ()

    @cached_property
    def _playwright_scopes(self):
        from roam.languages.playwright_scope import PlaywrightScopes

        return PlaywrightScopes(self.root, self.files)

    def playwright_status(self, file):
        """Return confirmed or possible competing ownership under known or dynamic selectors."""
        scopes = self._playwright_scopes
        if not scopes.active or file not in self._languages:
            return None
        if self._owns(file, None):
            return "confirmed"
        if scopes.has_unknown and self._owns(file, None, possible=True):
            return "possible"
        return None

    def conflicting_runner(self, file):
        return self.playwright_status(file) is not None
