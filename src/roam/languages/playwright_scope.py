"""Static Playwright entry selection for competing runner ownership."""

from __future__ import annotations

import json
import posixpath
import re
from pathlib import Path

from roam.languages.vitest_config import _glob
from roam.output.test_commands import _config_patterns, _script_invocations
from roam.parser_pack import DownloadError, LanguageNotFoundError, get_parser

_DEFAULT = re.compile(r"(?:^|/)[^/]*\.(?:test|spec)\.[cm]?[jt]sx?$", re.IGNORECASE)


def _literal_object(path):
    root = get_parser("typescript").parse(path.read_bytes()).root_node
    if root.has_error:
        raise ValueError("unparsed config")
    values, factories = [], set()
    for stmt in root.named_children:
        if stmt.type == "import_statement" and not any(child.type == "type" for child in stmt.children):
            module = stmt.child_by_field_name("source")
            if module is not None and module.text[1:-1] in (b"@playwright/test", b"playwright/test"):
                pending = list(stmt.named_children)
                while pending:
                    child = pending.pop()
                    name = child.child_by_field_name("name")
                    if child.type == "import_specifier" and name is not None and name.text == b"defineConfig":
                        factories.add((child.child_by_field_name("alias") or name).text)
                    pending.extend(child.named_children)
        if stmt.type == "export_statement" and any(n.type == "default" for n in stmt.children):
            values.append(stmt.child_by_field_name("value"))
        elif stmt.type == "expression_statement" and stmt.named_children:
            expr = stmt.named_children[0]
            left = expr.child_by_field_name("left")
            if expr.type == "assignment_expression" and left is not None and left.text == b"module.exports":
                values.append(expr.child_by_field_name("right"))
    if len(values) != 1 or values[0] is None:
        raise ValueError("ambiguous config export")
    value = values[0]
    if value.type == "call_expression":
        args, callee = value.child_by_field_name("arguments"), value.child_by_field_name("function")
        if callee is None or callee.text not in factories or args is None or len(args.named_children) != 1:
            raise ValueError("unsupported config factory")
        value = args.named_children[0]
    if value.type != "object":
        raise ValueError("dynamic Playwright settings")
    return value


def _selectors(project, package, config):
    if config is None:
        return package, None, (), None
    path = (project / config).resolve()
    if not path.is_relative_to(project):
        raise ValueError("external Playwright settings")
    settings = {}
    for pair in _literal_object(path).named_children:
        if pair.type == "comment":
            continue
        key = pair.child_by_field_name("key")
        if pair.type != "pair" or key is None or key.type not in ("property_identifier", "string"):
            raise ValueError("dynamic Playwright settings")
        name = key.text.decode().strip("'\"")
        if name == "projects":
            raise ValueError("project-specific Playwright scopes")
        if name in {"testDir", "testMatch", "testIgnore", "tsconfig"}:
            if name in settings:
                raise ValueError("duplicate Playwright settings")
            settings[name] = _config_patterns(pair.child_by_field_name("value"), ())
    dirs = settings.get("testDir", ["."])
    if len(dirs) != 1:
        raise ValueError("dynamic Playwright testDir")
    base = (path.parent / dirs[0]).resolve().relative_to(project).as_posix()

    def patterns(key):
        return tuple(_glob("**/" + pattern.lower().removeprefix("**/")) for pattern in settings.get(key, ()))

    override = settings.get("tsconfig")
    if override is not None and len(override) != 1:
        raise ValueError("dynamic Playwright tsconfig")
    compiler = (path.parent / override[0]).resolve().relative_to(project).as_posix() if override else None
    return base, patterns("testMatch") if "testMatch" in settings else None, patterns("testIgnore"), compiler


def _config_names(project, package, data):
    paths = []
    scripts = data.get("scripts", {})
    if not isinstance(scripts, dict):
        raise ValueError("invalid package scripts")
    for script in scripts.values():
        if not isinstance(script, str) or "playwright" not in script:
            continue
        for runner, args in _script_invocations(script):
            if runner != "playwright" or args[:1] != ["test"] or {"--help", "--version"}.intersection(args):
                continue
            config = None
            for i, arg in enumerate(args):
                if arg in ("-c", "--config"):
                    if i + 1 >= len(args):
                        raise ValueError("missing Playwright config")
                    config = args[i + 1]
                elif arg.startswith("--config="):
                    config = arg.split("=", 1)[1]
                elif arg.startswith(("--project", "--grep")):
                    raise ValueError("dynamic Playwright scope")
            if config and ("$" in config or Path(config).is_absolute()):
                raise ValueError("dynamic Playwright config")
            paths.append(posixpath.normpath(posixpath.join(package, config)) if config else None)
    if not paths or None in paths:
        default = [
            posixpath.normpath(posixpath.join(package, "playwright.config." + ext))
            for ext in ("ts", "js", "mts", "cts", "mjs", "cjs")
            if (project / package / ("playwright.config." + ext)).is_file()
        ]
        if len(default) > 1:
            raise ValueError("multiple Playwright configs")
        paths = [p for p in paths if p is not None] + (default or [None])
    return dict.fromkeys(paths)


class PlaywrightScopes:
    """Distinguish confirmed selection, an unknown selector, and another package's runner."""

    def __init__(self, project, indexed_paths):
        self.root = project
        self._compiler_rules = {}
        self._nearest = {}
        self._compiler_files = {
            p
            for p in indexed_paths
            if p.endswith(".json") and posixpath.basename(p).startswith(("tsconfig", "jsconfig"))
        }
        self.packages = {}
        self.active = False
        for manifest in indexed_paths:
            if posixpath.basename(manifest) != "package.json":
                continue
            package = posixpath.dirname(manifest) or "."
            self.packages[package] = []
            try:
                path = (project / manifest).resolve()
                if not path.is_relative_to(project):
                    continue
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    continue
                if not any(
                    k in deps
                    for group in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
                    if isinstance(deps := data.get(group), dict)
                    for k in ("@playwright/test", "playwright")
                ):
                    continue
                self.active = True
                for config in _config_names(project, package, data):
                    self.packages[package].append(_selectors(project, package, config))
            except (OSError, ValueError, RuntimeError, LookupError, DownloadError, LanguageNotFoundError):
                self.packages[package].append(None)
        self.has_unknown = any(
            None in selectors or len({s[3] for s in selectors if s}) > 1 for selectors in self.packages.values()
        )

    def _package(self, file):
        directory = posixpath.dirname(file) or "."
        while directory not in self.packages and directory != ".":
            directory = posixpath.dirname(directory) or "."
        return directory

    def selection(self, file):
        selectors = self.packages.get(self._package(file), ())
        uncertain = False
        ambiguous = len({s[3] for s in selectors if s}) > 1
        for selector in selectors:
            if selector is None:
                uncertain = True
                continue
            base, includes, excludes, _ = selector
            if base != "." and not file.startswith(base + "/"):
                continue
            lower = file.lower()
            if any(pattern.fullmatch(lower) for pattern in excludes):
                continue
            if _DEFAULT.search(lower) if includes is None else any(pattern.fullmatch(lower) for pattern in includes):
                return "possible" if ambiguous else "confirmed"
        return "possible" if uncertain else None

    def _nearest_compiler(self, file):
        directory = posixpath.dirname(file)
        if directory not in self._nearest:
            found = next(
                (
                    p
                    for name in ("tsconfig.json", "jsconfig.json")
                    if (self.root / (p := posixpath.join(directory, name))).is_file()
                ),
                None,
            )
            self._nearest[directory] = found or (self._nearest_compiler(directory) if directory else None)
        return self._nearest[directory]

    def compiler_targets(self, file, specifier):
        """Only explicit Playwright loader tsconfigs can map a bare import to local code."""
        from roam.commands.cmd_verify_imports import _rewrite_js_alias

        selectors = self.packages.get(self._package(file), ())
        configs = dict.fromkeys(s[3] if s and s[3] else self._nearest_compiler(file) for s in selectors)
        if None in selectors:
            # A dynamic override can choose another indexed tsconfig; such
            # entries are already marked possible, never confirmed.
            configs.update(dict.fromkeys(self._compiler_files))
        for config in configs:
            for aliases, allow_js in self._rules(config):
                if file.endswith((".ts", ".tsx")) or allow_js:
                    yield from _rewrite_js_alias(specifier, aliases)

    def _rules(self, config, seen=frozenset()):
        from roam.commands.cmd_verify_imports import _strip_jsonc

        if not config or config in seen:
            return ()
        if config in self._compiler_rules:
            return self._compiler_rules[config]
        try:
            path = (self.root / config).resolve()
            if not path.is_relative_to(self.root):
                return ()
            data = json.loads(_strip_jsonc(path.read_text(encoding="utf-8-sig")))
            if not isinstance(data, dict):
                return ()
            options = data.get("compilerOptions", {})
            if not isinstance(options, dict):
                return ()
            here = posixpath.dirname(config)
            base = options.get("baseUrl", ".")
            allow_js = options.get("allowJs", path.name == "jsconfig.json") is True
            aliases = {}
            for key, vals in (options.get("paths") or {}).items():
                if isinstance(vals, list) and all(isinstance(v, str) for v in vals):
                    aliases[key] = [posixpath.normpath(posixpath.join(here, base, v)) for v in vals]
            if "baseUrl" in options:
                aliases.setdefault("*", [posixpath.normpath(posixpath.join(here, base, "*"))])
            rules = [(aliases, allow_js)]
            related = []
            if "paths" not in options and isinstance(parent := data.get("extends"), str) and parent.startswith("."):
                related.append(parent)
            for ref in data.get("references", ()):
                if isinstance(ref, dict) and isinstance(ref.get("path"), str):
                    related.append(ref["path"])
            for relative in related:
                child = (path.parent / relative).resolve()
                if child.is_dir():
                    child = child / "tsconfig.json"
                elif not child.suffix:
                    child = child.with_suffix(".json")
                if child.is_relative_to(self.root):
                    rules.extend(self._rules(child.relative_to(self.root).as_posix(), seen | {config}))
        except (OSError, ValueError, TypeError, AttributeError):
            return ()
        self._compiler_rules[config] = rules
        return rules
