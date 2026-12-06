"""Runner alias resolution through the verifier used by CLI and changed-file checks."""

from __future__ import annotations

import json

from tests.conftest import invoke_cli
from tests.test_verify_imports import _invoke


def _imports(root, path):
    result = _invoke(["verify-imports", "--path", path], root, json_mode=True)
    assert result.exit_code == 0, result.output
    return {row["name"]: row for row in json.loads(result.stdout)["imports"] if row["name"].startswith("@/")}


def test_vitest_alias_provenance_semantics_helpers_and_playwright(project_factory):
    root = project_factory(
        {
            "package.json": json.dumps(
                {
                    "scripts": {"test": "vitest run", "e2e": "playwright test"},
                    "devDependencies": {"vitest": "4", "vite": "7", "@playwright/test": "1"},
                }
            ),
            "vite.config.ts": (
                "import { defineConfig } from 'vite';\nimport { fileURLToPath } from 'node:url';\n"
                "export default defineConfig({resolve:{alias:{'@':fileURLToPath(new URL('./lib',import.meta.url))}}});"
            ),
            "unit/work.test.ts": (
                "import {it} from 'vitest';\nimport {sum} from '@/sum';\n"
                "import {unused} from '@/unused';\ntype Result = typeof import('@/types');\n"
                "import {bridge} from '../support/bridge';\nit('loads', () => sum(bridge()));\n"
                "const load = () => import('@/async');\nconst cjs = require('@/cjs');"
            ),
            "support/bridge.ts": "export {helper as bridge} from './helper';",
            "support/helper.ts": "import {sum} from '@/sum'; export const helper = () => sum(2);",
            "browser/work.spec.ts": "import {test} from '@playwright/test'; import {sum} from '@/sum'; test('x', () => sum(1));",
            "support/unowned.ts": "export {sum} from '@/sum';",
            "lib/sum.ts": "export const sum = (n: number) => n + 1;",
            "lib/unused.ts": "export const unused = 1;",
            "lib/types.ts": "export type T = number;",
            "lib/async.ts": "export const task = 1;",
            "lib/cjs.ts": "export const cjs = 1;",
        }
    )
    entry = _imports(root, "unit/work.test.ts")
    for specifier, use in {
        "@/sum": "value_import",
        "@/unused": "elision_dependent",
        "@/types": "type_query",
        "@/async": "dynamic_import",
    }.items():
        row = entry[specifier]
        assert row["runner_resolution"] == "resolved"
        assert row["status"] == ("unverifiable" if use == "type_query" else "resolved")
        assert row["runner_config"] == "vite.config.ts"
        assert row["target_path"] == "lib/" + specifier[2:] + ".ts"
        assert row["import_use"] == use
    assert entry["@/cjs"]["status"] == "unresolved"
    assert entry["@/cjs"]["import_use"] == "commonjs_require"
    assert entry["@/types"]["reason"] == "type_project_unverified"
    helper = _imports(root, "support/helper.ts")["@/sum"]
    assert (helper["status"], helper["runner_config"], helper["target_path"]) == (
        "resolved",
        "vite.config.ts",
        "lib/sum.ts",
    )
    for path in ("browser/work.spec.ts", "support/unowned.ts"):
        row = _imports(root, path)["@/sum"]
        assert row["status"] == "unresolved" and "runner_config" not in row


def test_runner_alias_does_not_invent_extensionless_vue_or_declaration_target(project_factory):
    root = project_factory(
        {
            "package.json": '{"scripts":{"test":"vitest run"},"devDependencies":{"vitest":"4"}}',
            "vitest.config.ts": "import { defineConfig } from 'vitest/config';\nimport {fileURLToPath} from 'node:url';\n"
            "export default defineConfig({resolve:{alias:{'@':fileURLToPath(new URL('./src',import.meta.url))}}});",
            "widget.test.ts": "import {it} from 'vitest';\nimport '@/component';\nimport '@/types';\nimport '@/dual';\n"
            "import '@/missing';\nit('ok', () => {});",
            "src/component.vue": "<script>export default {}</script>",
            "src/types.d.ts": "export declare const value: number;",
            "src/dual.js": "export const file = 'js';",
            "src/dual.ts": "export const file = 'ts';",
            "wrong/missing.ts": "export const file = 'missing';",
        }
    )
    rows = _imports(root, "widget.test.ts")
    assert {k: v["status"] for k, v in rows.items()} == {
        "@/component": "unresolved",
        "@/types": "unresolved",
        "@/dual": "resolved",
        "@/missing": "unresolved",
    }
    assert rows["@/dual"]["target_path"] == "src/dual.js"


def _config(target, include=None):
    collection = f"test:{{include:[{json.dumps(include)}]}}," if include else ""
    return (
        "import {defineConfig} from 'vitest/config';\nimport {fileURLToPath} from 'node:url';\n"
        f"export default defineConfig({{{collection}resolve:{{alias:{{'@':fileURLToPath(new URL('./{target}',import.meta.url))}}}}}});"
    )


def test_vitest_cannot_satisfy_compiler_type_queries_or_import_equals(project_factory):
    root = project_factory(
        {
            "package.json": '{"scripts":{"test":"vitest run"},"devDependencies":{"vitest":"4"}}',
            "vitest.config.ts": _config("lib"),
            "tsconfig.json": '{"files":["sample.test.ts"],"compilerOptions":{"paths":{"@/typed":["./types/typed.d.ts"]}}}',
            "sample.test.ts": "import {it} from 'vitest';\nimport cjs = require('@/legacy');\n"
            "type X = typeof import('@/missing-type');\ntype Y = typeof import('@/typed');\nit('works',()=>cjs.work());",
            "lib/legacy.ts": "export const work = () => 1;",
            "lib/missing-type.ts": "export const value = 2;",
            "lib/typed.ts": "export const value = 3;",
            "types/typed.d.ts": "export declare const value: number;",
        }
    )
    rows = _imports(root, "sample.test.ts")
    assert rows["@/legacy"]["status"] == "unresolved" and "runner_config" not in rows["@/legacy"]
    missing = rows["@/missing-type"]
    assert (missing["status"], missing["runner_resolution"], missing["target_path"]) == (
        "unresolved",
        "resolved",
        "lib/missing-type.ts",
    )
    typed = rows["@/typed"]
    assert (typed["status"], typed["resolution_basis"], typed["target_path"]) == (
        "resolved",
        "typescript_project",
        "lib/typed.ts",
    )


def test_ambiguous_helper_is_incomplete_in_json_sarif_and_verify(project_factory, cli_runner):
    root = project_factory(
        {
            "package.json": json.dumps(
                {
                    "scripts": {"test": "vitest run", "other": "vitest run --config other.config.ts"},
                    "devDependencies": {"vitest": "4"},
                }
            ),
            "vitest.config.ts": _config("lib-a", "tests/*.test.ts"),
            "other.config.ts": _config("lib-b", "cases/*.case.ts"),
            "tests/one.test.ts": "import {it} from 'vitest'; import '../support/helper'; it('a',()=>{});",
            "cases/two.case.ts": "import {it} from 'vitest'; import '../support/helper'; it('b',()=>{});",
            "support/helper.ts": "import '@/subject';",
            "lib-a/subject.ts": "export const value = 1;",
            "lib-b/subject.ts": "export const value = 2;",
        }
    )
    path = "support/helper.ts"
    args = ["verify-imports", "--path", path]
    data = json.loads(invoke_cli(cli_runner, ["--json", *args], cwd=root).stdout)
    (row,) = data["imports"]
    assert row["status"] == "unverifiable" and "target_path" not in row
    assert row["runner_configs"] == ["other.config.ts", "vitest.config.ts"]
    assert data["summary"]["partial_success"] is True
    assert data["summary"]["incomplete_reasons"] == ["ambiguous_runner_config"]
    sarif = json.loads(invoke_cli(cli_runner, ["--sarif", *args], cwd=root).stdout)
    (finding,) = sarif["runs"][0]["results"]
    assert "multiple runner configurations" in finding["message"]["text"]
    verify = invoke_cli(cli_runner, ["--json", "verify", "--checks", "imports", path], cwd=root)
    assert verify.exit_code == 5, verify.output
    check = json.loads(verify.stdout)["categories"]["imports"]
    assert check["unverifiable_files"] == [path] and not check["violations"]


def test_changed_file_verifier_refreshes_runner_config_for_reached_helper(project_factory, cli_runner):
    root = project_factory(
        {
            "package.json": '{"scripts":{"test":"vitest run"},"devDependencies":{"vitest":"4"}}',
            "vitest.config.ts": _config("lib"),
            "sample.test.ts": "import {it} from 'vitest'; import './support/helper'; it('works',()=>{});",
            "support/helper.ts": "import '@/local';",
            "lib/local.ts": "export const value = 1;",
        }
    )
    args = ["--json", "verify", "--checks", "imports", "support/helper.ts"]
    result = invoke_cli(cli_runner, args, cwd=root)
    assert result.exit_code == 0, result.output
    assert not json.loads(result.stdout)["categories"]["imports"]["violations"]
    (root / "vitest.config.ts").write_text(_config("other"), encoding="utf-8")
    result = invoke_cli(cli_runner, args, cwd=root)
    violations = json.loads(result.stdout)["categories"]["imports"]["violations"]
    assert any("@/local" in item["message"] for item in violations)


def test_playwright_fixture_and_vitest_reach_same_helper(project_factory):
    root = project_factory(
        {
            "package.json": json.dumps(
                {
                    "scripts": {"test": "vitest run", "e2e": "playwright test"},
                    "devDependencies": {"vitest": "4", "@playwright/test": "1"},
                }
            ),
            "vitest.config.ts": _config("lib"),
            "unit.test.ts": "import {it} from 'vitest'; import './support/helper'; it('unit',()=>{});",
            "browser/fixture.ts": "import {test as base} from '@playwright/test'; export const test = base.extend({});",
            "browser/real.spec.ts": "import {test} from './fixture'; import '../support/helper'; test('browser',async()=>{});",
            "support/helper.ts": "import '@/subject';",
            "lib/subject.ts": "export const value = 2;",
        }
    )
    row = _imports(root, "support/helper.ts")["@/subject"]
    assert row["status"] == "unverifiable" and "target_path" not in row
    assert set(row["competing_runners"]) == {"vitest", "playwright"}
