"""Static Vitest configuration and entry boundaries."""

from __future__ import annotations

import json

import pytest


def _put(root, files):
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return list(files)


HEADER = """import {defineConfig} from 'vitest/config';
import {fileURLToPath, URL} from 'node:url';
"""
PACKAGE = json.dumps({"scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "4.1.4"}})
MAPPING = "resolve:{alias:{'@':fileURLToPath(new URL('./src', import.meta.url))}}"


def test_actual_consumer_preserves_runner_owned_alias(project_factory):
    from click.testing import CliRunner

    from tests.conftest import invoke_cli, parse_json_output

    root = project_factory(
        {
            "package.json": PACKAGE,
            "vitest.config.ts": HEADER + "export default defineConfig({" + MAPPING + "})",
            "src/example.ts": "export const example = 1",
            "tests/example.test.ts": "import {it} from 'vitest';\nimport {example} from '@/example';\nit('one',()=>example);",
        }
    )
    output = parse_json_output(invoke_cli(CliRunner(), ["verify-imports"], cwd=root, json_mode=True))
    matches = [r for r in output["imports"] if r["file"] == "tests/example.test.ts" and r["name"] == "@/example"]
    assert [r["status"] for r in matches] == ["resolved"]


def test_test_mode_shared_config_and_native_glob_boundaries(tmp_path):
    from roam.languages.vitest_config import discover_vitest_configs

    files = _put(
        tmp_path,
        {
            "package.json": PACKAGE,
            "vite.config.ts": HEADER
            + """export default defineConfig(async ({command, mode}) => {
          if (mode === 'profile') return {resolve: readOtherConfig()};
          const base = {"""
            + MAPPING
            + """};
          const more = command === 'serve' ? {} : {build:{other:true}};
          return {...base,...more,test:{exclude:['e2e/**'],globalSetup:['./tests/setup.ts']}};
        })""",
            "src/example.ts": "",
            "tests/setup.ts": "",
            "nested/package.json": "{}",
        },
    )
    (cfg,) = discover_vitest_configs(tmp_path, files)
    assert cfg.scope_known and cfg.path == "vite.config.ts" and cfg.root == "."
    assert cfg.rewrite("@/example") == "src/example" and cfg.rewrite("@other/file") is None
    assert cfg.global_setup == ("tests/setup.ts",)
    assert cfg.matches_entry("tests/example.test.ts") and not cfg.matches_entry("tests/helper.ts")
    assert not cfg.matches_entry("e2e/example.spec.ts") and not cfg.matches_entry("nested/x.test.ts")


def test_explicit_config_fenced_invocation_and_test_root(tmp_path):
    from roam.languages.vitest_config import discover_vitest_configs

    files = _put(
        tmp_path,
        {
            "package.json": PACKAGE,
            "scripts/audit/isolated.config.mjs": HEADER
            + """const root=fileURLToPath(new URL('../../',import.meta.url));
            export default defineConfig({root,resolve:{alias:{'~':fileURLToPath(new URL('../../lib', import.meta.url))}},
               test:{include:['scripts/audit/*.case.ts'],exclude:['**/skipped.case.ts']}});""",
            "scripts/README.md": "```sh\nnode node_modules/vitest/vitest.mjs run --config scripts/audit/isolated.config.mjs\n```\n",
            "scripts/audit/money.case.ts": "import {it} from 'vitest'; it('one',()=>1)",
            "scripts/audit/other.case.ts": "import {test} from '@playwright/test'; test('one',()=>1)",
            "scripts/audit/sub/x.case.ts": "import {it} from 'vitest'",
            "scripts/audit/skipped.case.ts": "import {it} from 'vitest'",
        },
    )
    (cfg,) = discover_vitest_configs(tmp_path, files)
    assert cfg.matches_entry("scripts/audit/money.case.ts") and cfg.rewrite("~/v") == "lib/v"
    for f in ("scripts/audit/other.case.ts", "scripts/audit/sub/x.case.ts", "scripts/audit/skipped.case.ts"):
        assert not cfg.matches_entry(f)


@pytest.mark.parametrize(
    "changes",
    [
        "resolve:{alias:{'@':'./src'}}",
        MAPPING + ",test:{alias:importAliases()}",
        MAPPING.replace("alias:{", "extensions:['.special'],alias:{"),
        MAPPING + ", ...runtimeConfig()",
        "resolve:{alias:[{find:'@',replacement:fileURLToPath(new URL('./src',import.meta.url)),customResolver:lookup}]}",
    ],
)
def test_unsupported_alias_cannot_be_authoritative(tmp_path, changes):
    from roam.languages.vitest_config import discover_vitest_configs

    files = _put(
        tmp_path,
        {"package.json": PACKAGE, "vitest.config.ts": HEADER + "export default defineConfig({" + changes + "})"},
    )
    (cfg,) = discover_vitest_configs(tmp_path, files)
    assert cfg.rewrite("@/missing") is None and cfg.aliases is None


def test_nonstandard_config_in_prose_or_inactive_mode_is_not_activated(tmp_path):
    from roam.languages.vitest_config import discover_vitest_configs

    files = _put(
        tmp_path,
        {
            "package.json": json.dumps(
                {"scripts": {"test": "vitest run --mode custom --config scripts/audit.config.ts"}}
            ),
            "scripts/audit.config.ts": HEADER + "export default defineConfig({" + MAPPING + "})",
            "scripts/README.md": "A hypothetical vitest run --config scripts/audit.config.ts could work.",
        },
    )
    assert not any(c.rewrite("@/test") for c in discover_vitest_configs(tmp_path, files))


def test_ordered_aliases_match_first_segment_bounded_rule(tmp_path):
    from roam.languages.vitest_config import discover_vitest_configs

    files = _put(
        tmp_path,
        {
            "package.json": PACKAGE,
            "vitest.config.ts": HEADER
            + """export default defineConfig({resolve:{alias:[
          {find:'@/special',replacement:fileURLToPath(new URL('./special',import.meta.url))},
          {find:'@',replacement:fileURLToPath(new URL('./src',import.meta.url))},
          {find:'@',replacement:fileURLToPath(new URL('./wrong',import.meta.url))},
        ]},test:{include:['cases/*.{test,spec}.ts']}})""",
        },
    )
    (scope,) = discover_vitest_configs(tmp_path, files)
    assert scope.rewrite("@/special/child") == "special/child"
    assert scope.rewrite("@/specialty") == "src/specialty"
    assert scope.rewrite("@/../../elsewhere") is None
    assert scope.matches_entry("cases/a.test.ts") and not scope.matches_entry("cases/nested/a.test.ts")


@pytest.mark.parametrize(
    "body",
    [
        "const v={" + MAPPING + "}; v.resolve.alias['@']=other; return v",
        "const v={" + MAPPING + "}; mutate(v); return v",
        "if (readMode()) return {resolve:other}; return {" + MAPPING + "}",
        "mode='elsewhere'; if (mode==='test') return {" + MAPPING + "}; return {resolve:other}",
        "return {" + MAPPING + ",test:{include:readPatterns()}}",
    ],
)
def test_escaped_objects_or_unknown_branch_cannot_rewrite(tmp_path, body):
    from roam.languages.vitest_config import discover_vitest_configs

    files = _put(
        tmp_path,
        {"package.json": PACKAGE, "vite.config.ts": HEADER + "export default defineConfig(({mode})=>{" + body + "})"},
    )
    (scope,) = discover_vitest_configs(tmp_path, files)
    assert scope.rewrite("@/x") is None and not scope.matches_entry("a.test.ts")
    assert scope.potential_entry("a.test.ts")


def test_explicit_launch_enforces_same_package_and_working_directory(tmp_path):
    from roam.languages.vitest_config import discover_vitest_configs

    files = _put(
        tmp_path,
        {
            "package.json": json.dumps({"scripts": {"test": "cd other && vitest run"}}),
            "vite.config.ts": HEADER + "export default defineConfig({" + MAPPING + "})",
            "nested/package.json": "{}",
            "nested/money.config.ts": HEADER + "export default defineConfig({" + MAPPING + "})",
            "README.md": "~~~sh\nnpx vitest run --config nested/money.config.ts\n~~~\n",
        },
    )
    assert discover_vitest_configs(tmp_path, files) == ()


def test_normal_and_custom_invocations_of_same_config_cannot_approve_all_modes(tmp_path):
    from roam.languages.vitest_config import discover_vitest_configs

    files = _put(
        tmp_path,
        {
            "package.json": json.dumps({"scripts": {"test": "vitest run", "staging": "vitest run --mode=staging"}}),
            "vitest.config.ts": HEADER + "export default defineConfig({" + MAPPING + "})",
        },
    )
    (scope,) = discover_vitest_configs(tmp_path, files)
    assert scope.potential_entry("a.test.ts") and scope.rewrite("@/example") is None


def test_unavailable_parser_or_type_only_factory_is_unassessed(tmp_path, monkeypatch):
    from roam.languages import vitest_config

    files = _put(
        tmp_path,
        {
            "package.json": PACKAGE,
            "vitest.config.ts": HEADER.replace("import {defineConfig}", "import type {defineConfig}")
            + "export default defineConfig({"
            + MAPPING
            + "})",
        },
    )
    (scope,) = vitest_config.discover_vitest_configs(tmp_path, files)
    assert not scope.scope_known and scope.aliases is None

    def unavailable(grammar):
        raise RuntimeError("sealed parser cache is missing required grammar: typescript")

    monkeypatch.setattr(vitest_config, "get_parser", unavailable)
    (scope,) = vitest_config.discover_vitest_configs(tmp_path, files)
    assert not scope.scope_known and scope.potential_entry("a.test.ts") and scope.aliases is None


@pytest.mark.parametrize(
    "config",
    [
        "export default defineConfig(({fileURLToPath})=>({" + MAPPING + "}))",
        "export default defineConfig(({mode})=>{if(mode==='test')throw Error('bad');return {" + MAPPING + "}})",
        "export default defineConfig({"
        + MAPPING
        + ",plugins:[{name:'changes-aliases',config(){return {resolve:elsewhere}}}]})",
        "const alias={'@':fileURLToPath(new URL('./src',import.meta.url))}; mutate({alias});export default defineConfig({resolve:{alias}})",
    ],
)
def test_visible_runtime_override_or_shadowed_path_binding_cannot_approve(tmp_path, config):
    from roam.languages.vitest_config import discover_vitest_configs

    files = _put(tmp_path, {"package.json": PACKAGE, "vitest.config.ts": HEADER + config})
    (scope,) = discover_vitest_configs(tmp_path, files)
    assert scope.rewrite("@/test") is None


@pytest.mark.parametrize("base_kind", ["object", "array"])
@pytest.mark.parametrize("test_kind", ["object", "array"])
def test_vite_native_merge_order_for_test_alias(tmp_path, base_kind, test_kind):
    from roam.languages.vitest_config import discover_vitest_configs

    def alias(kind, rules):
        pairs = [(repr(k), f"resolve(__dirname, './{v}')") for k, v in rules]
        if kind == "object":
            return "{" + ",".join(f"{key}:{value}" for key, value in pairs) + "}"
        return "[" + ",".join(f"{{find:{key},replacement:{value}}}" for key, value in pairs) + "]"

    base = alias(base_kind, [("@", "old"), ("~", "old")])
    overlay = alias(test_kind, [("@/specific", "specific"), ("~", "new")])
    config = (
        "import {resolve} from 'node:path'; export default {resolve:{alias:" + base + "},test:{alias:" + overlay + "}}"
    )
    files = _put(tmp_path, {"package.json": PACKAGE, "vitest.config.ts": config})
    (scope,) = discover_vitest_configs(tmp_path, files)
    expected = "old/specific/one" if base_kind == test_kind == "object" else "specific/one"
    assert scope.rewrite("@/specific/one") == expected
    assert scope.rewrite("~/one") == "new/one"


@pytest.mark.parametrize(
    ("binding", "call", "expected"),
    [
        ("import p from 'node:path'", "p.resolve(__dirname,'src')", "src/x"),
        ("import * as p from 'path'", "p.resolve(__dirname,'./lib','client')", "lib/client/x"),
        ("import {resolve as r} from 'node:path'", "r(__dirname,'src')", "src/x"),
        ("import p from './unrelated'", "p.resolve(__dirname,'src')", None),
        ("import p from 'node:path'", "p.resolve('./src')", None),
        ("import p from 'node:path'; const __dirname='other'", "p.resolve(__dirname,'src')", None),
        ("import p from 'node:path'", "p.resolve(__dirname,guess())", None),
    ],
)
def test_path_resolve_requires_node_binding_and_config_directory(tmp_path, binding, call, expected):
    from roam.languages.vitest_config import discover_vitest_configs

    files = _put(
        tmp_path,
        {"package.json": PACKAGE, "vitest.config.ts": binding + "; export default {test:{alias:{'@':" + call + "}}}"},
    )
    (scope,) = discover_vitest_configs(tmp_path, files)
    assert scope.rewrite("@/x") == expected


def test_outside_alias_abstains(tmp_path):
    from roam.languages.vitest_config import discover_vitest_configs

    root = tmp_path / "package"
    files = _put(
        root,
        {
            "package.json": PACKAGE,
            "vitest.config.ts": HEADER
            + "export default defineConfig({resolve:{alias:{'@':fileURLToPath(new URL('../outside',import.meta.url))}}})",
        },
    )
    (scope,) = discover_vitest_configs(root, files)
    assert scope.rewrite("@/file") is None


def test_config_in_linked_directory_abstains(tmp_path):
    import os

    from roam.languages.vitest_config import discover_vitest_configs

    root = tmp_path / "package"
    files = _put(
        root,
        {
            "package.json": json.dumps({"scripts": {"test": "vitest run --config linked/run.ts"}}),
            "configs/run.ts": HEADER + "export default defineConfig({" + MAPPING + "})",
        },
    )
    target, link = root / "configs", root / "linked"
    if os.name == "nt":
        from _winapi import CreateJunction

        CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    (scope,) = discover_vitest_configs(root, [*files, "linked/run.ts"])
    assert not scope.scope_known and scope.rewrite("@/file") is None
