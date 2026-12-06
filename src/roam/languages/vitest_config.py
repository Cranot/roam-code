"""Statically recognized Vitest test-mode configurations and their file scopes."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path, PurePosixPath

from roam._glob_match import _expand_braces, _regex_preserving_doublestar_segments
from roam.observability import log_swallowed
from roam.output.test_commands import _VITEST_DEFAULT_EXCLUDES, _config_patterns, _script_commands, _script_invocations
from roam.parser_pack import DownloadError, LanguageNotFoundError, get_parser

_JS_EXT = {".js", ".cjs", ".mjs", ".ts", ".cts", ".mts"}
_DEFAULT_ENTRY = re.compile(r"(?:^|/)[^/]*\.(?:test|spec)\.[cm]?[jt]sx?$")
_ERRORS = (OSError, UnicodeError, ValueError, RuntimeError, DownloadError, LanguageNotFoundError, LookupError)


class _Unknown(ValueError):
    """The config contains an expression outside the supported static subset."""


def _text(node):
    return node.text.decode("utf-8") if node is not None else ""


def _children(node):
    return [n for n in node.named_children if n.type != "comment"]


def _walk(node):
    yield node
    for child in node.named_children:
        yield from _walk(child)


def _literal(node):
    if node is None or node.type != "string" or any(c.type not in {"string_fragment"} for c in node.named_children):
        raise _Unknown
    return _text(node)[1:-1]


def _unwrap(node):
    while node is not None and node.type == "parenthesized_expression":
        node = _children(node)[0]
    return node


def _parse(path):
    tree = get_parser("typescript").parse(path.read_bytes())
    if tree is None or tree.root_node.has_error:
        raise _Unknown
    return tree.root_node


def _local(project, name):
    lexical = project / name
    source = lexical.resolve()
    if source != lexical or not source.is_relative_to(project):
        raise _Unknown
    return source


def _imports(program):
    imports = {}
    for statement in program.named_children:
        if statement.type == "import_statement" and not any(c.type == "type" for c in statement.children):
            source = _literal(statement.child_by_field_name("source"))
            for spec in _walk(statement):
                if spec.type == "namespace_import":
                    imports[_text(_children(spec)[0])] = (source, "*")
                if spec.type == "identifier" and spec.parent.type == "import_clause":
                    imports[_text(spec)] = (source, "default")
                if spec.type == "import_specifier" and not any(c.type == "type" for c in spec.children):
                    name = spec.child_by_field_name("name")
                    imports[_text(spec.child_by_field_name("alias") or name)] = (source, _text(name))
    return imports


@lru_cache(maxsize=1024)
def _glob(pattern):
    # Vitest's * stays inside one path segment, including in nonrecursive globs.
    if not pattern or len(pattern) > 512 or re.search(r"[\[\]!()\\]|[+@*?]\(|\{[^}]*\{", pattern):
        raise _Unknown
    if pattern.count("{") != pattern.count("}") or pattern.count("{") > 3 or pattern.count(",") > 15:
        raise _Unknown
    return re.compile("|".join("(?:" + _regex_preserving_doublestar_segments(p) + ")" for p in _expand_braces(pattern)))


def _inside(file, root):
    return root == "." or file == root or file.startswith(root + "/")


@dataclass
class VitestConfig:
    path: str
    package_root: str
    root: str
    aliases: dict[str, str] | None = None
    includes: tuple[str, ...] | None = None
    excludes: tuple[str, ...] = _VITEST_DEFAULT_EXCLUDES
    setup_files: tuple[str, ...] = ()
    global_setup: tuple[str, ...] = ()
    scope_known: bool = False
    nested_packages: tuple[str, ...] = ()
    documented_entries: frozenset[str] | None = field(default=None, repr=False)

    def potential_entry(self, file: str) -> bool:
        if self.scope_known:
            return self.matches_entry(file)
        return _inside(file, self.package_root) and not any(_inside(file, nest) for nest in self.nested_packages)

    def matches_entry(self, file: str) -> bool:
        if not self.scope_known or not _inside(file, self.root) or any(_inside(file, n) for n in self.nested_packages):
            return False
        if self.documented_entries is not None and file not in self.documented_entries:
            return False
        rel = PurePosixPath(file).relative_to(self.root).as_posix()
        if any(_glob(p).fullmatch(rel) for p in self.excludes):
            return False
        if self.includes is None:
            return bool(_DEFAULT_ENTRY.search(rel))
        return any(_glob(p).fullmatch(rel) for p in self.includes)

    def rewrite(self, specifier: str) -> str | None:
        for prefix, root in (self.aliases or {}).items():
            if specifier == prefix:
                return root
            if specifier.startswith(prefix + "/"):
                tail = specifier[len(prefix) + 1 :]
                if not tail or any(part in {"", ".", ".."} for part in tail.split("/")) or "\\" in tail:
                    return None
                return (PurePosixPath(root) / tail).as_posix()
        return None


class _ConfigReader:
    """Project the recognized export in Vitest's serve/test environment."""

    def __init__(self, path, project, package):
        self.path, self.project, self.package = path, project, package
        self.program = _parse(path)
        self.imports = _imports(self.program)
        self.constants = {}
        self.conditions = {}
        protected = {
            "__dirname",
            "URL",
            *(k for k, (source, _) in self.imports.items() if source in {"url", "node:url", "path", "node:path"}),
        }
        for n in _walk(self.program):
            if n.type in {"assignment_expression", "augmented_assignment_expression", "update_expression"}:
                lhs = n.child_by_field_name("left") or n.child_by_field_name("argument")
                if lhs is not None and any(_text(c) in protected for c in _walk(lhs) if c.type == "identifier"):
                    raise _Unknown
        self._declare(self.program)

    def _declare(self, block):
        for statement in block.named_children:
            if statement.type == "lexical_declaration" and statement.children[0].type == "const":
                for decl in statement.named_children:
                    name, value = decl.child_by_field_name("name"), decl.child_by_field_name("value")
                    if name is not None and name.type == "identifier":
                        key = _text(name)
                        if key in self.constants or key in self.imports:
                            raise _Unknown
                        self.constants[key] = value

    def _condition(self, expr):
        expr = _unwrap(expr)
        if expr.type != "binary_expression":
            raise _Unknown
        lhs, rhs = expr.child_by_field_name("left"), expr.child_by_field_name("right")
        op = _text(expr.child_by_field_name("operator"))
        if op in {"||", "&&"}:
            left = self._condition(lhs)
            return (left or self._condition(rhs)) if op == "||" else (left and self._condition(rhs))
        if op in {"===", "!=="} and _text(lhs) in self.conditions:
            result = self.conditions[_text(lhs)] == _literal(rhs)
            return result if op == "===" else not result
        raise _Unknown

    def _value(self, node, seen=()):
        node = _unwrap(node)
        if node is None:
            raise _Unknown
        if node.type in {"identifier", "shorthand_property_identifier"}:
            key = _text(node)
            if key not in self.constants or key in seen or len(seen) > 16:
                raise _Unknown
            # A mutable object passed to arbitrary code is no longer a static declaration.
            if self.constants[key].type in {"object", "array", "ternary_expression"}:
                for use in _walk(self.program):
                    if use.type == "shorthand_property_identifier" and _text(use) == key:
                        escaped = use.parent
                        while escaped is not None and escaped.type in {"object", "pair", "array", "spread_element"}:
                            escaped = escaped.parent
                        if escaped is not None and escaped.type in {
                            "arguments",
                            "assignment_expression",
                            "new_expression",
                        }:
                            raise _Unknown
                    if use.type != "identifier" or _text(use) != key:
                        continue
                    if use.parent.type == "member_expression" and use.parent.parent.type == "spread_element":
                        continue
                    if use.parent.type not in {"variable_declarator", "spread_element", "return_statement", "pair"}:
                        raise _Unknown
                    if use.parent.type == "pair" and use.parent.child_by_field_name("value") == use:
                        # Foo({opts: config}) and assignments to another retained
                        # object both give unexamined code a mutable reference.
                        raise _Unknown
                    if use.parent.type == "variable_declarator" and use.parent.child_by_field_name("name") != use:
                        raise _Unknown
            return self._value(self.constants[key], (*seen, key))
        if node.type == "ternary_expression":
            branch = "consequence" if self._condition(node.child_by_field_name("condition")) else "alternative"
            return self._value(node.child_by_field_name(branch), seen)
        return node

    def _object(self, node, depth=0):
        if depth > 16:
            raise _Unknown
        node = self._value(node)
        if node.type != "object":
            raise _Unknown
        properties = {}
        for member in _children(node):
            if member.type == "spread_element":
                properties.update(self._object(_children(member)[0], depth + 1))
            elif member.type == "pair":
                key = member.child_by_field_name("key")
                if key.type not in {"string", "property_identifier"}:
                    raise _Unknown
                properties[_literal(key) if key.type == "string" else _text(key)] = member.child_by_field_name("value")
            elif member.type == "shorthand_property_identifier":
                properties[_text(member)] = member
            else:
                raise _Unknown
        return properties

    def _returned(self, node):
        if node.type == "return_statement":
            return _children(node)[0]
        if node.type == "if_statement":
            # Ignore a statement with no possible config return. Bindings used for
            # config objects are checked separately for mutation or escape.
            if not any(n.type in {"return_statement", "throw_statement"} for n in _walk(node)):
                return None
            arm = "consequence" if self._condition(node.child_by_field_name("condition")) else "alternative"
            branch = node.child_by_field_name(arm)
            return self._returned(branch) if branch is not None else None
        if node.type in {"statement_block", "else_clause"}:
            for child in _children(node):
                result = self._returned(child)
                if result is not None:
                    return result
        elif node.type not in {"lexical_declaration", "expression_statement", "comment", "function_declaration"}:
            raise _Unknown
        return None

    def settings(self):
        exports = [
            n
            for n in self.program.named_children
            if n.type == "export_statement" and any(c.type == "default" for c in n.children)
        ]
        if len(exports) != 1:
            raise _Unknown
        expr = self._value(exports[0].child_by_field_name("value"))
        if expr.type == "call_expression":
            fn = expr.child_by_field_name("function")
            if self.imports.get(_text(fn)) not in {("vite", "defineConfig"), ("vitest/config", "defineConfig")}:
                raise _Unknown
            args = _children(expr.child_by_field_name("arguments"))
            if len(args) != 1:
                raise _Unknown
            expr = self._value(args[0])
        if expr.type in {"arrow_function", "function_expression"}:
            parameters = expr.child_by_field_name("parameters")
            if parameters is not None:
                if any(
                    _text(n) in {*self.imports, "URL", "__dirname"}
                    for n in _walk(parameters)
                    if not n.named_child_count
                ):
                    raise _Unknown
                patterns = [n for n in _walk(parameters) if n.type == "object_pattern"]
                if len(patterns) == 1:
                    for p in _children(patterns[0]):
                        if p.type == "shorthand_property_identifier_pattern" and _text(p) in {"command", "mode"}:
                            self.conditions[_text(p)] = {"command": "serve", "mode": "test"}[_text(p)]
            body = expr.child_by_field_name("body")
            for n in _walk(body):
                if n.type in {"assignment_expression", "augmented_assignment_expression", "update_expression"}:
                    lhs = n.child_by_field_name("left") or n.child_by_field_name("argument")
                    if lhs is not None and any(_text(c) in self.conditions for c in _walk(lhs)):
                        raise _Unknown
                if n.type in {"function_declaration", "variable_declarator", "class_declaration"}:
                    if _text(n.child_by_field_name("name")) in {*self.conditions, *self.imports, "URL"}:
                        raise _Unknown
            if body.type == "statement_block":
                self._declare(body)
                expr = self._returned(body)
            else:
                expr = body
        return self._object(expr)

    def _node_path_method(self, fn):
        if fn is None:
            return None
        if fn.type == "member_expression":
            binding = self.imports.get(_text(fn.child_by_field_name("object")))
            if binding in {("node:path", "*"), ("path", "*"), ("node:path", "default"), ("path", "default")}:
                return _text(fn.child_by_field_name("property"))
        binding = self.imports.get(_text(fn))
        return binding[1] if binding and binding[0] in {"node:path", "path"} else None

    def _path(self, node, base, *, allow_relative):
        value = self._value(node)
        if value.type == "string":
            name = _literal(value)
            if not allow_relative and not Path(name).is_absolute():
                raise _Unknown
            path = base / name
        elif (
            value.type == "call_expression"
            and self._node_path_method(value.child_by_field_name("function")) == "resolve"
        ):
            args = _children(value.child_by_field_name("arguments"))
            if (
                not args
                or _text(args[0]) != "__dirname"
                or "__dirname" in self.imports
                or any(
                    _text(n.child_by_field_name("name") or n.child_by_field_name("pattern")) == "__dirname"
                    for n in _walk(self.program)
                    if n.type
                    in {
                        "variable_declarator",
                        "function_declaration",
                        "class_declaration",
                        "required_parameter",
                        "optional_parameter",
                    }
                )
            ):
                raise _Unknown
            components = [_literal(a) for a in args[1:]]
            if any(not c or re.search(r"[?#%:\\\\]|^/", c) for c in components):
                raise _Unknown
            path = self.path.parent.joinpath(*components)
        else:
            fn = value.child_by_field_name("function")
            if value.type != "call_expression" or self.imports.get(_text(fn)) not in {
                ("url", "fileURLToPath"),
                ("node:url", "fileURLToPath"),
            }:
                raise _Unknown
            args = _children(value.child_by_field_name("arguments"))
            if len(args) != 1 or args[0].type != "new_expression":
                raise _Unknown
            expr = args[0]
            ctor = _text(expr.child_by_field_name("constructor"))
            if self.imports.get(ctor) not in {("node:url", "URL"), ("url", "URL")} and (
                ctor != "URL"
                or ctor in self.constants
                or ctor in self.imports
                or any(
                    n.type in {"variable_declarator", "class_declaration", "function_declaration"}
                    and _text(n.child_by_field_name("name")) == ctor
                    for n in _walk(self.program)
                )
            ):
                raise _Unknown
            args = _children(expr.child_by_field_name("arguments"))
            if len(args) != 2 or _text(args[1]) != "import.meta.url":
                raise _Unknown
            name = _literal(args[0])
            if re.search(r"[?#%:\\\\]|^/", name):
                raise _Unknown
            path = self.path.parent / name
        # A symlink or traversal must never turn a config alias into an external path.
        return path.resolve().relative_to(self.project).as_posix()

    def _has_resolution_hook(self):
        for node in _walk(self.program):
            if node.type not in {"method_definition", "pair"}:
                continue
            name = _text(node.child_by_field_name("name") or node.child_by_field_name("key")).strip("'\"")
            if name in {"config", "resolveId"}:
                return True
            if name == "configResolved":
                # Reading path components via Node's own path utilities does
                # not mutate the resolved config. Other hooks remain unknown.
                body = node.child_by_field_name("body")
                params = node.child_by_field_name("parameters")
                if body is None or params is None or len(_children(params)) != 1:
                    return True
                arg = _children(params)[0]
                argname = _text(arg.child_by_field_name("pattern") or arg)
                for use in _walk(body):
                    if use.type != "identifier" or _text(use) != argname:
                        continue
                    expr = use
                    while expr.parent.type == "member_expression" and expr.parent.child_by_field_name("object") == expr:
                        expr = expr.parent
                    if (
                        expr == use
                        or expr.parent.type != "arguments"
                        or self._node_path_method(expr.parent.parent.child_by_field_name("function"))
                        not in {"join", "resolve", "relative", "dirname", "basename"}
                    ):
                        return True
        return False

    def _aliases(self, settings):
        rules = {}
        if "alias" not in settings:
            return "object", rules
        spec = self._value(settings["alias"])
        if spec.type == "array":
            aliases = []
            for item in _children(spec):
                pair = self._object(item)
                if set(pair) != {"find", "replacement"}:
                    raise _Unknown
                aliases.append((_literal(pair["find"]), pair["replacement"]))
        else:
            aliases = self._object(spec).items()
        for key, value in aliases:
            if not key or key.endswith("/") or key.isdecimal():
                raise _Unknown
            rules.setdefault(key, self._path(value, self.package, allow_relative=False))
        return spec.type, rules

    def apply(self, scope, *, require_root=False):
        settings = self.settings()
        test = self._object(settings["test"]) if "test" in settings else {}
        if require_root and "root" not in settings and "root" not in test:
            raise _Unknown
        if {"projects", "workspace", "dir", "includeSource", "typecheck", "project", "browser"}.intersection(test):
            raise _Unknown
        runner_root = (
            self._path(settings["root"], self.package, allow_relative=True)
            if "root" in settings
            else scope.package_root
        )
        scope.root = self._path(test["root"], self.package, allow_relative=True) if "root" in test else runner_root
        if not _inside(scope.root, scope.package_root):
            raise _Unknown
        defaults = {k.encode() for k, v in self.imports.items() if v == ("vitest/config", "configDefaults")}
        for key in ("include", "exclude"):
            if key in test:
                array = self._value(test[key])
                if array.type != "array" or any(
                    n.type == "string" and any(c.type != "string_fragment" for c in n.named_children)
                    for n in _children(array)
                ):
                    raise _Unknown
                values = tuple(_config_patterns(array, defaults if key == "exclude" else ()))
                for pattern in values:
                    _glob(pattern)
                setattr(scope, key + "s", values)
        for key, attr in (("setupFiles", "setup_files"), ("globalSetup", "global_setup")):
            if key in test:
                node = self._value(test[key])
                parts = _children(node) if node.type == "array" else [node]
                setattr(
                    scope, attr, tuple(self._path(v, self.project / scope.root, allow_relative=True) for v in parts)
                )
        scope.scope_known = True
        resolve = self._object(settings["resolve"]) if "resolve" in settings else {}
        if (
            {"extensions", "preserveSymlinks", "tsconfigPaths"}.intersection(resolve)
            or "environments" in settings
            or self._has_resolution_hook()
        ):
            return
        base_kind, base = self._aliases(resolve)
        test_kind, overlay = self._aliases(test)
        if base_kind == test_kind == "object":
            scope.aliases = {**base, **overlay}
        else:
            # Vite mergeAlias prepends the test entries when either side is
            # an array. Two objects overwrite values in original key order.
            scope.aliases = {**overlay, **{k: v for k, v in base.items() if k not in overlay}}


def _invocation(words):
    """Return the config selector and whether this invocation is in the supported test mode."""
    for binary, args in words:
        if binary == "node" and args[:1] in (["node_modules/vitest/vitest.mjs"], ["./node_modules/vitest/vitest.mjs"]):
            binary, args = "vitest", args[1:]
        if binary != "vitest":
            continue
        args = list(args)
        if args[:1] in (["run"], ["watch"]):
            args.pop(0)
        config, supported = "", True
        while args:
            flag = args.pop(0)
            option, equals, value = flag.partition("=")
            if option not in {"-c", "--config", "--mode", "-m"} or (not equals and not args):
                break
            value = value if equals else args.pop(0)
            if not re.fullmatch(r"[A-Za-z0-9._/-]+", value):
                break
            if option in {"--mode", "-m"}:
                supported = supported and value == "test"
            else:
                config = value
        else:
            yield config, supported


def _documented(readme, requested):
    """Accept an exact invocation inside a shell example, never substring prose."""
    fence = None
    commands = []
    for line in readme.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if fence is None:
            match = re.fullmatch(r"(~~~+|\x60{3,})(?:bash|sh|shell|zsh|powershell|pwsh|cmd|console)?", line)
            if match:
                fence = match[1]
                commands = []
        elif line == fence:
            if len(commands) == 1:
                args = commands[0].split()
                binary = args.pop(0)
                if binary == "npx" and args:
                    binary = args.pop(0)
                if any(
                    PurePosixPath(p) == requested for p, supported in _invocation([(binary, args)]) if p and supported
                ):
                    return True
            fence = None
        elif line and not line.startswith("#"):
            commands.append(line)
    return False


def _sibling_launcher(script, name):
    """Recognize a literal Vitest subprocess forwarded by a local wrapper.

    The --config operand must be joined to the launcher's own module directory.
    No arbitrary configuration names mentioned in comments or strings count.
    """
    program = _parse(script)
    imports = _imports(program)
    functions = {}
    directories = set()
    for st in program.named_children:
        if st.type == "lexical_declaration" and st.children[0].type == "const":
            for d in st.named_children:
                val = d.child_by_field_name("value")
                if val is None or val.type != "call_expression":
                    continue
                fn = imports.get(_text(val.child_by_field_name("function")))
                args = _children(val.child_by_field_name("arguments"))
                if (
                    fn not in {("node:path", "dirname"), ("path", "dirname")}
                    or len(args) != 1
                    or args[0].type != "call_expression"
                ):
                    continue
                inner = args[0]
                if (
                    imports.get(_text(inner.child_by_field_name("function")))
                    in {("node:url", "fileURLToPath"), ("url", "fileURLToPath")}
                    and _text(inner.child_by_field_name("arguments")) == "(import.meta.url)"
                ):
                    directories.add(_text(d.child_by_field_name("name")))
        if st.type != "function_declaration":
            continue
        params = _children(st.child_by_field_name("parameters"))
        names = [_text(p.child_by_field_name("pattern") or p) for p in params]
        direct_calls = []
        for statement in _children(st.child_by_field_name("body")):
            if statement.type == "expression_statement":
                direct_calls.extend(_children(statement))
            elif statement.type == "lexical_declaration":
                direct_calls.extend(
                    d.child_by_field_name("value") for d in statement.named_children if d.type == "variable_declarator"
                )
        for n in direct_calls:
            if n is None:
                continue
            if n.type != "call_expression" or imports.get(_text(n.child_by_field_name("function"))) not in {
                ("node:child_process", "spawnSync"),
                ("child_process", "spawnSync"),
                ("node:child_process", "spawn"),
                ("child_process", "spawn"),
            }:
                continue
            args = _children(n.child_by_field_name("arguments"))
            if len(args) >= 2 and _text(args[0]) in names and _text(args[1]) in names:
                functions[_text(st.child_by_field_name("name"))] = (
                    names.index(_text(args[0])),
                    names.index(_text(args[1])),
                )
    for st in program.named_children:
        if st.type != "expression_statement" or _children(st)[0].type != "call_expression":
            continue
        expr = _children(st)[0]
        positions = functions.get(_text(expr.child_by_field_name("function")))
        args = _children(expr.child_by_field_name("arguments"))
        if not positions or len(args) <= max(positions):
            continue
        binary, argv = (args[i] for i in positions)
        if binary.type != "string" or _literal(binary) != "npx" or argv.type != "array":
            continue
        argv = _children(argv)
        if (
            len(argv) != 4
            or any(n.type != "string" for n in argv[:3])
            or [_literal(n) for n in argv[:3]] != ["vitest", "run", "--config"]
        ):
            continue
        join = argv[-1]
        if join.type != "call_expression" or imports.get(_text(join.child_by_field_name("function"))) not in {
            ("node:path", "join"),
            ("path", "join"),
        }:
            continue
        parts = _children(join.child_by_field_name("arguments"))
        if (
            len(parts) == 2
            and _text(parts[0]) in directories
            and parts[1].type == "string"
            and _literal(parts[1]) == name
        ):
            return True
    return False


def _has_vitest_import(path):
    try:
        return any(
            st.type == "import_statement"
            and _literal(st.child_by_field_name("source")) == "vitest"
            and not _text(st).startswith("import type ")
            for st in _parse(path).named_children
        )
    except _ERRORS:
        return False


def discover_vitest_configs(root: Path, files) -> tuple[VitestConfig, ...]:
    """Read package-owned Vitest runs from supplied project-relative file names."""
    project = Path(root).resolve()
    paths = {PurePosixPath(str(p).replace("\\", "/")) for p in files}
    paths = {p for p in paths if not p.is_absolute() and ".." not in p.parts}
    packages = {p.parent for p in paths if p.name == "package.json"}
    scopes = []
    for package in sorted(packages):
        nested = tuple(p.as_posix() for p in packages if p != package and p.is_relative_to(package))
        owned = {p for p in paths if p.is_relative_to(package) and not any(_inside(p.as_posix(), n) for n in nested)}
        try:
            manifest = _local(project, package / "package.json")
            obj = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(obj, dict) or not isinstance(obj.get("scripts", {}), dict):
                continue
            invocations = set()
            for command in obj.get("scripts", {}).values():
                if isinstance(command, str):
                    try:
                        segments = list(_script_commands(command))
                        if (
                            len(segments) == 1
                            and segments[0]
                            and segments[0][0] in {"vitest", "node", "npx", "npm", "pnpm", "yarn", "bun", "bunx"}
                        ):
                            invocations.update(_invocation(_script_invocations(command)))
                    except ValueError as exc:
                        log_swallowed("vitest_config.package_script", exc)
        except _ERRORS:
            continue
        active = {package / spec: "package" for spec, supported in invocations if spec and package / spec in owned}
        blocked = {package / spec for spec, supported in invocations if spec and not supported}
        default_modes = {supported for spec, supported in invocations if not spec}
        if default_modes:
            for stem in ("vitest.config", "vite.config"):
                defaults = [p for p in owned if p.parent == package and p.stem == stem and p.suffix in _JS_EXT]
                if defaults:
                    if len(defaults) == 1:
                        active[defaults[0]] = "package"
                        if False in default_modes:
                            blocked.add(defaults[0])
                    break
        # A nonconventional config needs both a recognizable config export and
        # a package-scoped invocation, plus authored tests for documentary evidence.
        candidates = sorted(p for p in owned if p.suffix in _JS_EXT and p.stem.endswith(".config") and p not in active)
        readmes = [p for p in owned if p.name.lower() == "readme.md"]
        for candidate in candidates:
            if candidate.parent == package and candidate.stem in {"vitest.config", "vite.config"}:
                continue
            try:
                if b"vitest/config" not in _local(project, candidate).read_bytes():
                    continue
                for doc in readmes:
                    if candidate.is_relative_to(doc.parent) and _documented(
                        _local(project, doc), candidate.relative_to(package)
                    ):
                        active[candidate] = "documented"
                        break
                if candidate not in active:
                    for script in owned:
                        if script.parent != candidate.parent or script.suffix not in _JS_EXT or script == candidate:
                            continue
                        source = _local(project, script)
                        raw = source.read_bytes()
                        if (
                            b"--config" in raw
                            and candidate.name.encode() in raw
                            and _sibling_launcher(source, candidate.name)
                        ):
                            active[candidate] = "launcher"
                            break
            except _ERRORS:
                continue
        for config, evidence in sorted(active.items()):
            scope = VitestConfig(
                path=config.as_posix(), package_root=package.as_posix(), root=package.as_posix(), nested_packages=nested
            )
            if config in blocked:
                scopes.append(scope)
                continue
            try:
                _ConfigReader(_local(project, config), project, project / package).apply(
                    scope, require_root=evidence == "launcher"
                )
                if evidence in {"documented", "launcher"}:
                    scope.documented_entries = frozenset(
                        p.as_posix()
                        for p in owned
                        if scope.includes is not None
                        and scope.matches_entry(p.as_posix())
                        and _has_vitest_import(_local(project, p))
                    )
            except _ERRORS:
                scope.aliases = None
            scopes.append(scope)
    return tuple(scopes)
