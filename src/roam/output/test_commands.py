"""Build affected-test commands using runner evidence for each test file."""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import posixpath
import re
import shlex
import tomllib
from configparser import ConfigParser
from configparser import Error as IniError
from pathlib import Path, PurePosixPath

from roam._glob_match import matches_glob
from roam.index.parser import detect_language
from roam.languages.registry import JS_FAMILY_LANGUAGES
from roam.parser_pack import DownloadError, LanguageNotFoundError, get_parser

_JS_COMMANDS = {
    "vitest": "npx vitest run",
    "jest": "npx jest --runTestsByPath",
    "mocha": "npx mocha",
    "playwright": "npx playwright test",
}
_MANIFESTS = {
    # Explicit pytest settings are already resolved by the scope check.
    # This second pass handles projects that only declare a dependency.
    "python": ("pyproject.toml",),
    "go": ("go.mod",),
    "rust": ("Cargo.toml",),
    "ruby": ("Gemfile",),
}
_WINDOWS = os.name == "nt"
_PYTEST_DEPENDENCY = re.compile(r"pytest(?=\s|[\[<>=!~;@]|$)", re.IGNORECASE)

# Vitest has reduced its defaults over time. Include the older exclusions
# because static detection does not load the project's Vitest version.
_VITEST_DEFAULT_EXCLUDES = (
    "**/node_modules/**",
    "**/dist/**",
    "**/cypress/**",
    "**/.{idea,git,cache,output,temp}/**",
    "**/{karma,rollup,webpack,vite,vitest,jest,ava,babel,nyc,cypress,tsup,build,eslint,prettier}.config.*",
)
_JEST_DEFAULT_TEST_STEMS = {
    "**/__tests__/**/*": r"(?:[^/]+/)*__tests__/(?:[^/]+/)*[^/]*",
    "**/?(*.)+(spec|test)": r"(?:[^/]+/)*(?:[^/]*\.)?(?:spec|test)+",
}
# 2 entries: the extension forms of Jest's default `testMatch` (js/jsx/ts/tsx, and the
# mjs/cjs/mts/cts variants), added for review finding 4 of the first-use branch.
_JEST_DEFAULT_TEST_EXTENSIONS = {"[jt]s?(x)": r"[jt]sx?", "?([mc])[jt]s?(x)": r"[mc]?[jt]sx?"}


# Keep quoted/escaped separators inside shell words so an argument cannot
# masquerade as a command. Shell scripts are examined as text, never run.
_SHELL_TOKEN = re.compile(
    r"""[ \t\r]+|\#[^\n]*|(?P<separator>&&|\|\||[;|&\n])|"""
    r"""(?P<word>(?:[^\s;|&()'"\\`]|\\[\s\S]|"(?:[^"\\]|\\[\s\S])*"|'[^']*')+)"""
)


def _script_commands(script):
    """Yield shell words grouped by unquoted command separators."""
    command = []
    pos = 0
    for match in _SHELL_TOKEN.finditer(script):
        if match.start() != pos:
            raise ValueError("unsupported shell syntax in package.json")
        pos = match.end()
        if match["word"]:
            command.extend(shlex.split(match["word"]))
        elif match["separator"]:
            yield command
            command = []
    if pos != len(script):
        raise ValueError("unsupported shell syntax in package.json")
    yield command


def _script_invocations(script):
    """Yield executables and arguments, discarding common package-manager wrappers."""
    for command in _script_commands(script):
        while command and (re.match(r"[a-zA-Z_][a-zA-Z0-9_]*=", command[0]) or command[0] in {"env", "cross-env"}):
            command.pop(0)
        if command and command[0] in {"npx", "pnpm", "npm", "yarn", "bun", "bunx"}:
            launcher = command.pop(0)
            if command[:1] == ["run"] and launcher in {"npm", "pnpm", "yarn", "bun"}:
                yield "run", command[1:]
                continue
            if launcher == "npm" and command[:1] != ["exec"]:
                continue
            if command and command[0] in {"exec", "dlx", "x"}:
                command.pop(0)
            while command and command[0].startswith("-"):
                command.pop(0)
        if command:
            yield PurePosixPath(command[0]).name, command[1:]


def _script_runner(invocations):
    runners = {
        runner
        for runner, args in (invocations or ())
        if runner in _JS_COMMANDS
        and (runner != "playwright" or args[:1] == ["test"])
        and not {"--help", "--version"}.intersection(args)
    }
    return next(iter(runners)) if len(runners) == 1 else False


def _string_literal(node):
    try:
        return ast.literal_eval(node.text.decode("utf-8"))
    except SyntaxError as exc:
        raise ValueError("unsupported JavaScript string literal") from exc


def _vitest_default_bindings(root):
    bindings = set()
    for statement in root.named_children:
        if statement.type != "import_statement":
            continue
        source = statement.child_by_field_name("source")
        if source is None or _string_literal(source) != "vitest/config":
            continue
        clause = next((child for child in statement.named_children if child.type == "import_clause"), None)
        if clause is None:
            continue
        imports = next((child for child in clause.named_children if child.type == "named_imports"), None)
        if imports is not None:
            for specifier in imports.named_children:
                name = specifier.child_by_field_name("name")
                if name is not None and name.text == b"configDefaults":
                    alias = specifier.child_by_field_name("alias")
                    bindings.add((alias or name).text)
    return bindings


def _config_patterns(value, default_bindings):
    patterns = []
    for item in value.named_children if value.type == "array" else [value]:
        if item.type == "string":
            patterns.append(_string_literal(item))
            continue
        if item.type == "comment" and value.type == "array":
            continue
        if item.type == "spread_element" and default_bindings:
            member = item.named_children[0]
            owner = member.child_by_field_name("object")
            prop = member.child_by_field_name("property")
            if owner is not None and owner.text in default_bindings and prop is not None and prop.text == b"exclude":
                patterns.extend(_VITEST_DEFAULT_EXCLUDES)
                continue
        raise ValueError("non-static test configuration value")
    return patterns


def _js_config_scope(path, runner):
    """Read static include and exclude settings without executing the config."""
    source = path.read_bytes()
    try:
        tree = get_parser("typescript").parse(source)
    except (DownloadError, LanguageNotFoundError, LookupError) as exc:
        raise ValueError(f"cannot load test configuration parser: {path.name}") from exc
    if tree is None or tree.root_node.has_error:
        raise ValueError(f"cannot parse test configuration: {path.name}")
    settings = {
        "playwright": {"testDir", "testMatch", "testIgnore"},
        "jest": {"roots", "testMatch", "testRegex", "testPathIgnorePatterns"},
        "vitest": {"include", "exclude"},
    }[runner]
    defaults = _vitest_default_bindings(tree.root_node) if runner == "vitest" else set()
    scope = {}
    pending = [tree.root_node]
    while pending:
        node = pending.pop()
        if node.type == "pair":
            key = node.child_by_field_name("key").text.decode("utf-8").strip("'\"")
            parent = node.parent.parent
            vitest_test_settings = (
                parent.type == "pair" and parent.child_by_field_name("key").text.decode("utf-8").strip("'\"") == "test"
            )
            if key in settings and (runner != "vitest" or vitest_test_settings):
                if key in scope:
                    raise ValueError(f"duplicate {key} in {path.name}")
                value = node.child_by_field_name("value")
                scope[key] = _config_patterns(value, defaults if key == "exclude" else ())
        pending.extend(node.named_children)
    return scope


def _read_js_evidence(base):
    try:
        package = json.loads((base / "package.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        package = {}
    if not isinstance(package, dict):
        raise ValueError("package.json must be an object")
    scripts = package.get("scripts", {})
    dependencies = package.get("devDependencies", {})
    if not isinstance(scripts, dict) or not isinstance(dependencies, dict):
        raise ValueError("invalid package.json runner metadata")
    test_scripts = {}
    for name, script in scripts.items():
        if name in {"test", "e2e"} or name.startswith("test:"):
            if not isinstance(script, str):
                raise ValueError("test scripts must be strings")
            try:
                test_scripts[name] = list(_script_invocations(script))
            except ValueError:
                # An unsupported auxiliary script only affects files in its scope.
                test_scripts[name] = None
    scopes = {}
    for runner in ("playwright", "jest", "vitest", "vite"):
        for ext in ("ts", "js", "mts", "mjs", "cts", "cjs"):
            config = base / f"{runner}.config.{ext}"
            try:
                config.stat()
            except FileNotFoundError:
                continue
            kind = "vitest" if runner == "vite" else runner
            if kind not in scopes:
                try:
                    scope = _js_config_scope(config, kind)
                except (OSError, RuntimeError, ValueError, AttributeError):
                    # An unreadable or dynamic config only blocks its own runner.
                    scope = None
                if runner != "vite" or scope is None or scope:
                    scopes[kind] = scope
            break
    fallback = {name for name in _JS_COMMANDS if isinstance(dependencies.get(name), str)}
    if isinstance(dependencies.get("@playwright/test"), str):
        fallback.add("playwright")
    return test_scripts, scopes, fallback


def _match_test_glob(file, pattern):
    pattern = pattern.removeprefix("<rootDir>/").removeprefix("./")
    if PurePosixPath(pattern).is_absolute() or pattern.startswith("!"):
        return False
    # Jest 29 and 30 use micromatch extglobs in their default testMatch.
    stem, _, extension = pattern.rpartition(".")
    if stem in _JEST_DEFAULT_TEST_STEMS and extension in _JEST_DEFAULT_TEST_EXTENSIONS:
        return (
            re.fullmatch(rf"{_JEST_DEFAULT_TEST_STEMS[stem]}\.{_JEST_DEFAULT_TEST_EXTENSIONS[extension]}", file)
            is not None
        )
    return matches_glob(file, pattern)


def _config_allows(file, scope):
    roots = scope.get("testDir", scope.get("roots"))
    if roots is not None and not any(
        (root := PurePosixPath(item.removeprefix("<rootDir>/"))) == PurePosixPath(".")
        or root in PurePosixPath(file).parents
        for item in roots
    ):
        return False
    includes = scope.get("testMatch", scope.get("include"))
    if includes is not None and not any(_match_test_glob(file, pattern) for pattern in includes):
        return False
    if any(_match_test_glob(file, pattern) for pattern in scope.get("testIgnore", scope.get("exclude", []))):
        return False
    if any(re.search(pattern, file) for pattern in scope.get("testPathIgnorePatterns", [])):
        return False
    if scope.get("testRegex"):
        return any(re.search(pattern, file) for pattern in scope["testRegex"])
    return True


def _script_patterns(invocations):
    patterns = []
    for _, args in invocations or ():
        words = iter(args)
        for arg in words:
            if arg in {"-c", "--config", "--reporter", "--project", "--root", "--dir", "--grep", "--testNamePattern"}:
                next(words, None)
            elif not arg.startswith("-") and (
                "/" in arg or any(char in arg for char in "*?{") or detect_language(arg) in JS_FAMILY_LANGUAGES
            ):
                patterns.append(arg)
    return patterns


def _script_scope(file, name, invocations):
    # A positional path or glob is stronger evidence than a script-name convention.
    if patterns := _script_patterns(invocations):
        return any(
            _match_test_glob(file, pattern) or PurePosixPath(pattern) in PurePosixPath(file).parents
            for pattern in patterns
        )
    labels = set(re.split(r"[:_-]", name)) - {"test"}
    return bool(labels.intersection(re.split(r"[/._-]", file)))


def _only_runner(runners):
    if len(runners) == 1:
        return next(iter(runners))
    return False if runners else None


def _js_runner(evidence, file):
    scripts, scopes, fallback = evidence
    explicit = [invocations for name, invocations in scripts.items() if _script_scope(file, name, invocations)]
    configured = {
        runner
        for runner, scope in scopes.items()
        if scope
        and scope.keys() & {"testDir", "testMatch", "roots", "testRegex", "include"}
        and _config_allows(file, scope)
    }
    if explicit:
        runner = _only_runner({_script_runner(invocations) for invocations in explicit})
    elif configured and not _node_test_script(scripts):
        # A matching include glob cannot explain a custom launcher's checks.
        runner = _only_runner(configured)
    elif "test" in scripts or scripts.keys() == {"test:unit"}:
        default_name = "test" if "test" in scripts else "test:unit"
        default = scripts[default_name]
        if default and len(default) == 1:
            executable, args = default[0]
            if executable in {"nr", "run"} and len(args) == 1 and args[0] != "test":
                default = scripts.get(args[0], default)
        runner = (
            False
            if _script_patterns(default) and not _script_scope(file, default_name, default)
            else _script_runner(default)
        )
    elif "test:unit" in scripts:
        # With multiple test scripts, a label or scope must identify the runner.
        runner = False
    elif scripts:
        runner = (
            _only_runner(
                {_script_runner(invocations) for invocations in scripts.values() if not _script_patterns(invocations)}
            )
            or False
        )
    else:
        runner = _only_runner(fallback | scopes.keys())
    if runner in scopes:
        scope = scopes[runner]
        if scope is None or not _config_allows(file, scope):
            return False
    return runner


def _python_runner(content):
    project = tomllib.loads(content)
    tools = project.get("tool", {})
    poetry = tools.get("poetry", {})
    poetry_groups = [poetry.get("dependencies", {}), poetry.get("dev-dependencies", {})]
    poetry_groups.extend(group.get("dependencies", {}) for group in poetry.get("group", {}).values())
    if any(dep.casefold() == "pytest" for group in poetry_groups for dep in group):
        return "pytest"
    metadata = project.get("project", {})
    groups = [
        metadata.get("dependencies", []),
        *metadata.get("optional-dependencies", {}).values(),
        *project.get("dependency-groups", {}).values(),
        *(env.get("dependencies", []) for env in tools.get("hatch", {}).get("envs", {}).values()),
    ]
    if any(
        isinstance(dep, str) and _PYTEST_DEPENDENCY.match(dep.strip())
        for group in groups
        if isinstance(group, list)
        for dep in group
    ):
        return "pytest"
    return None


def _configured_runner(base, language):
    """Return the runner or raise when local evidence cannot be interpreted."""
    bundled = False
    for name in _MANIFESTS.get(language, ()):
        try:
            content = (base / name).read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        if name == "pyproject.toml":
            if runner := _python_runner(content):
                return runner
            continue
        if name == "Cargo.toml":
            cargo = tomllib.loads(content)
            if not isinstance(cargo.get("package"), dict) and not isinstance(cargo.get("workspace"), dict):
                raise ValueError("Cargo manifest has no package or workspace")
            return "cargo"
        if name == "go.mod":
            if not re.search(r"^[ \t]*module[ \t]+(?!//)\S", content, re.MULTILINE):
                raise ValueError("go.mod has no module directive")
            return "go"
        if name == "Gemfile":
            bundled = True
            if re.search(r"""^\s*gem\s*\(?\s*["']rspec(?:-core|-rails)?["']""", content, re.MULTILINE):
                return "rspec"
            if not re.search(r"^\s*gemspec(?:[\s(]|$)", content, re.MULTILINE):
                return None
            break

    if language == "ruby":
        for spec in sorted(base.glob("*.gemspec")):
            if re.search(
                r"""^\s*\w+\.add_(?:(?:development|runtime)_)?dependency\s*\(?\s*["']rspec(?:-core|-rails)?["']""",
                spec.read_text(encoding="utf-8"),
                re.MULTILINE,
            ):
                return "rspec" if bundled else "rspec-standalone"
    if language == "python":
        try:
            with (base / "conftest.py").open("rb"):
                conftest = True
        except FileNotFoundError:
            conftest = False
        requirements = [
            path
            for pattern in ("requirements*.txt", "requirements*.in", "requirements/*.txt", "requirements/*.in")
            for path in base.glob(pattern)
        ]
        for req in sorted(requirements):
            if any(_PYTEST_DEPENDENCY.match(line.strip()) for line in req.read_text(encoding="utf-8").splitlines()):
                return "pytest"
        if conftest:
            return "pytest-conftest"
    return None


def _pytest_collection_matches(config, relative, source):
    def patterns(key):
        value = config.get(key, [])
        return value.split() if isinstance(value, str) else value

    if any(
        matches_glob(relative.name, pattern) or matches_glob(relative.as_posix(), pattern)
        for pattern in patterns("python_files")
    ):
        return True
    for key, definition in (("python_functions", "def"), ("python_classes", "class")):
        names = re.findall(rf"\b{definition}\s+(\w+)", source)
        if any(name.startswith(pattern) or matches_glob(name, pattern) for name in names for pattern in patterns(key)):
            return True
    return False


def _pytest_discovery_scope(base):
    """Read the nearest explicit pytest scope, including an empty local override."""
    for name in ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"):
        try:
            text = (base / name).read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        native = name.endswith(".toml")
        if native:
            config = tomllib.loads(text)
            if name == "pyproject.toml":
                options = config.get("tool", {}).get("pytest", {})
                if not options:
                    continue
                if "ini_options" in options:
                    if len(options) > 1 and options["ini_options"]:
                        raise ValueError("Mixed native and INI pytest settings")
                    if len(options) == 1:
                        options = options["ini_options"]
                        native = False
            else:
                options = config.get("pytest", {})
        else:
            config = ConfigParser(interpolation=None)
            config.read_string(text)
            section = "tool:pytest" if name == "setup.cfg" else "pytest"
            if not config.has_section(section):
                if name.endswith("pytest.ini"):
                    return (), ()
                continue
            options = config[section]

        def patterns(key):
            value = options.get(key, [])
            if isinstance(value, str) and not native:
                value = shlex.split(value)
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"Invalid pytest {key} paths")
            return tuple(PurePosixPath(entry.replace("\\", "/")).as_posix() for entry in value if entry)

        return patterns("testpaths"), patterns("norecursedirs")
    return None


def _pytest_target_matches(path, pattern):
    """Match a file or one of its parent directories against a testpaths glob.

    pytest expands these with recursive glob. A single star stays inside
    one directory, while a double star may consume zero or more segments.
    """
    if not any(ch in pattern for ch in "*?["):
        return pattern == "." or path == PurePosixPath(pattern) or PurePosixPath(pattern) in path.parents
    parts = path.parts
    positions = {0}
    for segment in PurePosixPath(pattern).parts:
        if segment == "**":
            for i, part in enumerate(parts):
                if i in positions and not part.startswith("."):
                    positions.add(i + 1)
        else:
            positions = {
                i + 1
                for i in positions
                if i < len(parts)
                and (segment.startswith(".") or not parts[i].startswith("."))
                and fnmatch.fnmatch(parts[i], segment)
            }
        if not positions:
            return False
    return True


def _pytest_directory_scope(root, parent, cache):
    """Decide once per directory, deferring targets that may name individual files."""
    for directory in (parent, *parent.parents):
        base = root / directory
        if base not in cache:
            cache[base] = _pytest_discovery_scope(base)
        scope = cache[base]
        if scope is None:
            continue
        targets, ignored = scope
        relative = parent.relative_to(directory)
        # Unlike testpaths, pytest applies norecursedirs as fnmatch
        # against a basename or the suffix of an absolute directory path.
        parents = [p for p in (relative, *relative.parents) if p.name]
        for pattern in ignored:
            if "/" in pattern:
                glob = pattern if os.path.isabs(pattern) else "*/" + pattern
                if any(fnmatch.fnmatch((base / p).as_posix(), glob) for p in parents):
                    return False
            elif any(fnmatch.fnmatch(p.name, pattern) for p in parents):
                return False
        if not targets or any(_pytest_target_matches(relative, pattern) for pattern in targets):
            return True
        return relative, targets
    return True


def _pytest_in_scope(root, file, cache):
    # Explicit file arguments bypass directory discovery. Keep excluded
    # paths as graph evidence without sending data fixtures to pytest.
    key = (root, file.parent)
    if key not in cache:
        cache[key] = _pytest_directory_scope(root, file.parent, cache)
    decision = cache[key]
    if isinstance(decision, bool):
        return decision
    relative, targets = decision
    return any(_pytest_target_matches(relative / file.name, pattern) for pattern in targets)


def pytest_file_eligible(root: Path, path: str, *, scope_cache=None) -> bool:
    """Keep automatic pytest commands within project scope and off type-only inputs.

    An explicitly named module can contain runnable tests even if its filename
    doesn't match normal discovery. Preserve dual-use files and explicit configuration.
    """
    file = PurePosixPath(path)
    try:
        if not _pytest_in_scope(root, file, {} if scope_cache is None else scope_cache):
            return False
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError, IniError):
        return False
    if file.name.startswith("test_") or file.name.endswith("_test.py"):
        return True
    try:
        source = (root / file).read_text(encoding="utf-8")
        # A typing assertion alone is not a pytest item. Err on the side of
        # retaining a mixed-purpose module, including imported tests and plugins.
        if not re.search(r"\b(?:assert_type|reveal_type)\s*\(", source) or re.search(
            r"\b(?:def\s+test\w*|test_\w+|Test[A-Z]\w*|pytest\w*|unittest|doctest|load_tests|__test__)\b", source
        ):
            return True
        typing_input = False
        for directory in file.parents:
            relative = file.relative_to(directory)
            base = root / directory
            configs = []
            if (base / "pyproject.toml").is_file():
                tools = tomllib.loads((base / "pyproject.toml").read_text(encoding="utf-8")).get("tool", {})
                for checker, key in (("mypy", "files"), ("pyright", "include")):
                    scope = tools.get(checker, {}).get(key, [])
                    if isinstance(scope, str):
                        scope = [item.strip() for item in scope.split(",")]
                    typing_input |= any(
                        PurePosixPath(item) in relative.parents or matches_glob(relative.as_posix(), item)
                        for item in scope
                    )
                pytest_config = tools.get("pytest", {})
                configs.append(pytest_config.get("ini_options", pytest_config))
            for name in ("pytest.toml", ".pytest.toml"):
                if (base / name).is_file():
                    config = tomllib.loads((base / name).read_text(encoding="utf-8")).get("pytest", {})
                    configs.append(config)
            for name, section in (
                ("pytest.ini", "pytest"),
                (".pytest.ini", "pytest"),
                ("tox.ini", "pytest"),
                ("setup.cfg", "tool:pytest"),
            ):
                if (base / name).is_file():
                    config = ConfigParser(interpolation=None)
                    config.read_string((base / name).read_text(encoding="utf-8"))
                    if config.has_section(section):
                        configs.append(config[section])
            if any(_pytest_collection_matches(config, relative, source) for config in configs):
                return True
        return not typing_input
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError, IniError):
        return True  # Preserve existing runner evidence when a file or config cannot be read.


def _node_tree(source):
    try:
        tree = get_parser("javascript").parse(source.encode("utf-8"))
    except (DownloadError, LanguageNotFoundError, LookupError) as exc:
        raise ValueError("JavaScript parser unavailable") from exc
    if tree is None or tree.root_node.has_error:
        raise ValueError("Invalid JavaScript")
    return tree.root_node


def _node_imports(tree, module):
    for stmt in tree.named_children:
        if stmt.type != "import_statement":
            continue
        name = stmt.child_by_field_name("source")
        if name is not None and name.text[1:-1] == module:
            yield stmt


def node_file_inputs(source, path):
    """Literal filesystem reads relative to the importing Node module."""
    if "readFileSync" not in source or "import.meta.url" not in source:
        return set()
    tree = _node_tree(source)
    if not any(
        re.match(rb"import\s+fs\s+from\b", s.text) for mod in (b"node:fs", b"fs") for s in _node_imports(tree, mod)
    ):
        return set()
    inputs = set()
    pending = [tree]
    while pending:
        node = pending.pop()
        pending.extend(node.named_children)
        if node.type != "call_expression":
            continue
        fn = node.child_by_field_name("function")
        args = node.child_by_field_name("arguments")
        if not fn or fn.text != b"fs.readFileSync" or not args or not args.named_children:
            continue
        url = args.named_children[0]
        if url.type != "new_expression":
            continue
        constructor = url.child_by_field_name("constructor")
        parts = url.child_by_field_name("arguments")
        if not constructor or constructor.text != b"URL" or not parts or len(parts.named_children) != 2:
            continue
        name, base = parts.named_children
        if name.type != "string" or base.text != b"import.meta.url":
            continue
        relative = name.text[1:-1].decode("utf-8")
        if relative.startswith(("./", "../")) and not any(c in relative for c in "\\%?#"):
            inputs.add(posixpath.normpath(posixpath.join(posixpath.dirname(path), relative)))
    return inputs


def _uses_node_test(path):
    """Use explicit Node imports only for plain JS with no competing runner evidence."""
    try:
        source = path.read_text(encoding="utf-8-sig")
        return "node:test" in source and any(
            any(child.type == "import_clause" for child in stmt.named_children)
            for stmt in _node_imports(_node_tree(source), b"node:test")
        )
    except (ValueError, OSError):
        return False


def _node_test_script(scripts):
    """Point to a local test entry for review. It may ignore file arguments."""
    default = scripts.get("test")
    if not default or len(default) != 1:
        return None
    executable, args = default[0]
    if executable != "node" or len(args) != 1:
        return None
    name = args[0]
    if not re.fullmatch(r"(?:\./)?[\w.-]+(?:/[\w.-]+)*\.[cm]?js", name) or name.startswith("-"):
        return None
    return name


def _node_test_entry(root, directory, scripts):
    name = _node_test_script(scripts)
    if not name:
        return None
    path = directory / name
    file = root / path
    if not path.as_posix().isprintable() or ".." in path.parts or not file.is_file():
        return None
    package = (root / directory).resolve()
    if not package.is_relative_to(root.resolve()) or not file.resolve().is_relative_to(package):
        return None
    return path.as_posix()


def node_runner_review(root: Path, manifest: str, entry: str, limit: int) -> dict:
    """Point to literal local ESM dependencies for review without loading the launcher."""
    row = {"manifest": manifest, "entry": entry}
    if not limit:
        return {**row, "local_imports_status": "not_scanned"}
    try:
        package = (root / manifest).parent.resolve()
        launcher = root / entry
        if not package.is_relative_to(root.resolve()) or not launcher.resolve().is_relative_to(package):
            raise ValueError("Launcher outside package")
        with launcher.open("rb") as stream:
            body = stream.read(512 * 1024 + 1)
        if len(body) > 512 * 1024:
            raise ValueError("Launcher scan limit")
        tree = _node_tree(body.decode("utf-8-sig"))
        seen = {}
        unresolved = 0
        for stmt in tree.named_children:
            if stmt.type != "import_statement":
                continue
            spec = stmt.child_by_field_name("source")
            if spec is None:
                continue
            literal = spec.text[1:-1].decode("utf-8")
            if not literal.startswith(("./", "../")):
                continue
            path = posixpath.normpath(posixpath.join(posixpath.dirname(entry), literal))
            if (
                not re.fullmatch(r"[\w./ -]+\.[cm]?js", literal)
                or ".." in PurePosixPath(path).parts
                or not (root / path).resolve().is_relative_to(package)
                or not (root / path).is_file()
            ):
                unresolved += 1
                continue
            seen.setdefault(path, stmt.start_point.row + 1)
        if seen:
            row["local_imports"] = [{"path": p, "line": line} for p, line in list(seen.items())[:limit]]
        if unresolved:
            row["local_imports_unresolved"] = unresolved
        if len(seen) > limit:
            row["local_imports_omitted"] = len(seen) - limit
    except (OSError, ValueError, RuntimeError):
        row["local_imports_status"] = "unavailable"
    return row


# A portable target for rendered shell lines, including any directory
# change and quoting. A single argument cannot be split across invocations.
_PYTEST_COMMAND_BYTES = 8000


def _pytest_command_batches(directory, paths, args):
    """Emit ordered pytest sessions without truncating the candidate list."""
    prefix, suffix = "pytest", ""
    if directory != PurePosixPath("."):
        prefix, suffix = f"(cd {shlex.quote('./' + directory.as_posix())} && pytest", ")"
    overhead = len((prefix + suffix).encode("utf-8", "surrogatepass"))
    start = 0
    size = overhead
    for i, arg in enumerate(args):
        width = 1 + len(arg.encode("utf-8", "surrogatepass"))
        if i > start and size + width > _PYTEST_COMMAND_BYTES:
            yield prefix + " " + " ".join(args[start:i]) + suffix, paths[start:i]
            start = i
            size = overhead
        size += width
    if start < len(args):
        yield prefix + " " + " ".join(args[start:]) + suffix, paths[start:]


def affected_test_commands(
    root: Path,
    test_files: list[str],
    *,
    runner_reviews: dict[str, str] | None = None,
) -> tuple[list[dict], list[str]]:
    """Return ordered commands with their test files, plus paths with unknown runners.

    Large pytest selections span multiple sessions. Check each command's
    exit status and results before treating the selection as complete.
    """
    cache = {}
    pytest_scopes = {}
    groups = {}
    unknown = []
    for path in test_files:
        runner = None
        conftest = False
        file = PurePosixPath(path)
        if not file.name or file.is_absolute() or ".." in file.parts:
            unknown.append(path)
            continue
        language = detect_language(path)
        if language in JS_FAMILY_LANGUAGES:
            language = "js"
        if language == "python" and not pytest_file_eligible(root, path, scope_cache=pytest_scopes):
            unknown.append(path)
            continue
        for directory in file.parents:
            key = (directory, language)
            if key not in cache:
                try:
                    base = root / directory
                    if language == "js":
                        cache[key] = _read_js_evidence(base)
                    elif language == "python" and pytest_scopes.get(base) is not None:
                        # Discovery and invocation must agree on the same
                        # config, including a nested or hidden pytest manifest.
                        cache[key] = "pytest"
                    else:
                        cache[key] = _configured_runner(base, language)
                except (OSError, ValueError, AttributeError, IniError):
                    cache[key] = False  # Unusable local evidence precludes an ancestor fallback.
            runner = cache[key]
            if language == "js" and runner is not False:
                try:
                    runner = _js_runner(runner, file.relative_to(directory).as_posix())
                    if runner is False and runner_reviews is not None:
                        manifest = (directory / "package.json").as_posix()
                        if manifest not in runner_reviews:
                            entry = _node_test_entry(root, directory, cache[key][0])
                            if entry:
                                runner_reviews[manifest] = entry
                except (OSError, ValueError, re.error, RuntimeError):
                    runner = False
            if runner is False:
                break
            if runner == "pytest-conftest":
                conftest = True
                runner = None
                continue
            if runner:
                groups.setdefault((directory, runner), []).append(path)
                break
        if runner is None and language == "js" and file.suffix in {".js", ".mjs"} and _uses_node_test(root / file):
            groups.setdefault((PurePosixPath("."), "node:test"), []).append(path)
        elif runner is None and conftest:
            groups.setdefault((PurePosixPath("."), "pytest"), []).append(path)
        elif not runner:
            unknown.append(path)

    commands = []
    for (directory, runner), paths in groups.items():
        if directory == PurePosixPath("."):
            relative = [PurePosixPath(path).as_posix() for path in paths]
        else:
            relative = [PurePosixPath(path).relative_to(directory).as_posix() for path in paths]
        args = [shlex.quote(f"./{path}" if path.startswith("-") else path) for path in relative]
        if runner == "pytest":
            for command, batch in _pytest_command_batches(directory, paths, args):
                commands.append({"runner": runner, "command": command, "shell": "posix", "files": batch})
            continue
        if runner == "node:test":
            command = " ".join(["node", "--test", *args])
        elif runner == "go":
            parents = (PurePosixPath(path).parent.as_posix() for path in relative)
            packages = dict.fromkeys("." if parent == "." else f"./{parent}" for parent in parents)
            command = "go test " + " ".join(map(shlex.quote, packages))
        elif runner == "cargo":
            command = "cargo test"
        elif runner in {"rspec", "rspec-standalone"}:
            command = " ".join(["bundle exec rspec" if runner == "rspec" else "rspec", *args])
            runner = "rspec"
        elif runner == "playwright":
            command = (
                _JS_COMMANDS[runner]
                + " "
                + " ".join(
                    shlex.quote((r"(^|/)" + re.escape(path)[1:] if path.startswith("-") else re.escape(path)) + "$")
                    for path in relative
                )
            )
        else:
            command = " ".join([_JS_COMMANDS.get(runner, runner), *args])
        if directory != PurePosixPath("."):
            command = f"(cd {shlex.quote('./' + directory.as_posix())} && {command})"
        commands.append({"runner": runner, "command": command, "shell": "posix", "files": paths})
    return commands, unknown


def test_run_fields(root: Path, test_files: list[str]) -> dict:
    """Return the JSON fields every command that suggests test runs shares.

    ``pytest_command`` holds only commands for files detected as pytest, as in
    ``roam affected-tests``; other runners are in ``test_commands``.
    """
    commands, unknown = affected_test_commands(root, test_files)
    return {
        "test_commands": commands,
        "pytest_command": "\n".join(entry["command"] for entry in commands if entry["runner"] == "pytest"),
        "unknown_runner_files": unknown,
    }


def test_run_lines(fields: dict, *, command_only: bool = False) -> list[str]:
    """Return the text lines that tell a reader how to run the tests."""
    commands = [entry["command"] for entry in fields.get("test_commands", [])]
    if not _WINDOWS or not commands:
        return commands
    if command_only:
        return ["# Run in a POSIX shell", *commands]
    return [f"{command} (POSIX shell)" for command in commands]


def unknown_runner_message(paths: list[str]) -> str:
    """Render paths safely for command-mode comments and text output."""
    escaped = (path.replace("\n", "\\n").replace("\r", "\\r") for path in paths)
    return "Unknown test runner for: " + ", ".join(escaped)
