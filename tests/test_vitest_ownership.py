"""A runner owns authored entries and helpers with a proven runtime import path."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    path: str
    entries: tuple[str, ...]
    setup_files: tuple[str, ...] = ()
    global_setup: tuple[str, ...] = ()
    scope_known: bool = True

    def matches_entry(self, file):
        return self.scope_known and file in self.entries

    def potential_entry(self, file):
        return file in self.entries

    def rewrite(self, specifier):
        return "lib/" + specifier[2:] if specifier.startswith("@/") else None


def _write(root, sources):
    for name, source in sources.items():
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source, encoding="utf-8")


def _scope(root, configs):
    from roam.languages.vitest_ownership import VitestOwnership

    return VitestOwnership(root, (p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()), configs)


def test_full_scan_shares_entry_parse_without_changing_source_records(tmp_path, monkeypatch):
    from roam.languages import js_imports, vitest_ownership

    source = "import {it} from 'vitest'; import {value} from './local'; it('x',()=>value);\n"
    (tmp_path / "unit.test.ts").write_bytes(source.replace("\n", "\r\n").encode())
    config = Config("vite.config.ts", ("unit.test.ts",))
    scope = vitest_ownership.VitestOwnership(tmp_path, ["unit.test.ts"], [config], full_scan=True)
    parse_modules = js_imports.js_module_specifiers
    expected_uses = {}
    expected = parse_modules(source, "typescript", module_uses=expected_uses)
    calls = []

    def scan(*args, **kwargs):
        calls.append(args[0])
        return parse_modules(*args, **kwargs)

    def unexpected_reparse(*args):
        raise AssertionError("entry registration should use the module scanner's tree")

    monkeypatch.setattr(js_imports, "js_module_specifiers", scan)
    monkeypatch.setattr(vitest_ownership, "_syntax", unexpected_reparse)
    assert scope.owners_for("unit.test.ts") == (config,)
    uses = {}
    actual = scope.scan_modules("unit.test.ts", source, "typescript", spellings={}, module_uses=uses)
    assert actual == expected and uses == expected_uses
    assert calls == [source]
    # A different snapshot (e.g. BOM-preserving verifier input) must not reuse
    # the module positions that were computed from the normalized runner input.
    bom = "\ufeff" + source
    assert scope.scan_modules("unit.test.ts", bom, "typescript", spellings={}, module_uses={}) == parse_modules(
        bom, "typescript"
    )
    assert calls == [source, bom]


def test_playwright_probes_only_imports_used_for_registration(tmp_path, monkeypatch):
    _write(
        tmp_path,
        {
            "package.json": '{"devDependencies":{"@playwright/test":"1"}}',
            "browser.spec.ts": "import {value} from './ordinary'; import * as suite from './fixture'; suite.test('x',()=>value());",
            "ordinary.ts": "export const value = () => true;",
            "fixture.ts": "export {test} from '@playwright/test';",
        },
    )
    scope = _scope(tmp_path, [])
    original = scope._target
    probes = []

    def target(file, spec, config):
        probes.append(spec)
        return original(file, spec, config)

    monkeypatch.setattr(scope, "_target", target)
    assert scope.playwright_status("browser.spec.ts") == "confirmed"
    assert probes == ["./fixture"]


def test_playwright_namespace_uses_the_called_fixture_export(tmp_path):
    _write(
        tmp_path,
        {
            "package.json": '{"devDependencies":{"@playwright/test":"1"}}',
            "fixture.ts": "export {test as check} from '@playwright/test'; export function test() {}",
            "renamed.spec.ts": "import * as fx from './fixture'; fx.check.only('real',()=>{});",
            "ordinary.spec.ts": "import * as fx from './fixture'; fx.test();",
            "direct.spec.ts": "import * as pw from '@playwright/test'; pw.test.only('real',()=>{});",
            "assertion.spec.ts": "import * as pw from '@playwright/test'; pw.expect(1);",
            "unsupported.spec.ts": "import * as fx from './fixture'; fx.check.extend({});",
        },
    )
    scope = _scope(tmp_path, [])
    entries = ["renamed", "ordinary", "direct", "assertion", "unsupported"]
    assert {name: scope.playwright_status(f"{name}.spec.ts") for name in entries} == {
        "renamed": "confirmed",
        "ordinary": None,
        "direct": "confirmed",
        "assertion": None,
        "unsupported": None,
    }


def test_shared_vite_probe_keeps_physical_and_indexed_targets_distinct(tmp_path, monkeypatch):
    from roam.languages import vitest_ownership

    _write(tmp_path, {"lib/local.ts": "export const value=1;", "lib/asset.svg": "<svg/>"})
    scope = vitest_ownership.VitestOwnership(tmp_path, ["lib/local.ts"])
    config = Config("vite.config.ts", ())
    resolve = vitest_ownership.vite_alias_target
    probes = []

    def find(root, path, *, asset=False):
        probes.append((path, asset))
        return resolve(root, path, asset=asset)

    monkeypatch.setattr(vitest_ownership, "vite_alias_target", find)
    assert scope.alias_target("lib/local") == scope._target("entry.ts", "@/local", config) == "lib/local.ts"
    assert scope.alias_target("lib/local", asset=True) is None
    assert scope._target("entry.ts", "@/asset.svg", config) is None
    assert scope.alias_target("lib/asset.svg") == "lib/asset.svg"
    assert probes == [("lib/local", False), ("lib/local", True), ("lib/asset.svg", False)]


def test_cached_source_paths_keep_external_helpers_out_of_runner_graph(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    from roam.languages.vitest_ownership import VitestOwnership

    root = tmp_path / "project"
    external = tmp_path / "outside"
    _write(root, {"lib/leaf.ts": "export const n = 1;"})
    outside_source = "import '../lib/leaf';"
    _write(external, {"setup.ts": outside_source})
    for link, target in [(root / "inside", root / "lib"), (root / "external", external)]:
        if os.name == "nt":
            from _winapi import CreateJunction

            CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)

    paths = ["lib/leaf.ts", "inside/leaf.ts", "external/setup.ts", "missing.ts"]
    config = Config("vite.config.ts", (), setup_files=("external/setup.ts",))
    scope = VitestOwnership(root, paths, [config], full_scan=True)
    filtered = VitestOwnership(root, paths, [config])
    canonical = (root / "lib/leaf.ts").resolve()
    resolve = Path.resolve
    resolutions = []

    def observe(path, *args, **kwargs):
        resolutions.append(path)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", observe)
    assert scope.canonical_source("inside/leaf.ts") == canonical
    assert scope._read("inside/leaf.ts") == "export const n = 1;"
    assert resolutions == [root / "inside/leaf.ts"]
    assert scope.canonical_source("external/setup.ts") is None
    assert scope._read("external/setup.ts") == ""
    assert scope.canonical_source("missing.ts") is None
    assert scope._read("missing.ts") == ""
    assert resolutions == [root / p for p in ("inside/leaf.ts", "external/setup.ts", "missing.ts")]
    # A full verifier may already have scanned a file via a directory link.
    # Its external imports must not grant ownership to local helpers.
    scope.scan_modules("external/setup.ts", outside_source, "typescript", spellings=None, module_uses=None)
    assert scope.owners_for("lib/leaf.ts") == filtered.owners_for("lib/leaf.ts") == ()


def test_direct_authorship_and_runtime_helper_ancestry(tmp_path):
    config = Config(
        "vite.config.ts", ("suite.test.ts", "browser.test.ts", "example.test.ts", "shadow.test.ts", "builder.test.ts")
    )
    _write(
        tmp_path,
        {
            "suite.test.ts": (
                "import {it as check} from 'vitest';\n"
                "import {run} from './support';\n"
                "import type {Shape} from './type';\n"
                "import {type Other} from './inline';\n"
                "import {Token} from './erased';\n"
                "type T = typeof import('./query');\n"
                "type U = Token; require('@/bad');\n"
                "async function obtain(loader) {return await loader<typeof import('./type')>();}\n"
                "check.each([1])('register', () => run());\n"
            ),
            "browser.test.ts": "import {test} from '@playwright/test'; import {vi} from 'vitest'; test('x', () => vi.fn());",
            "example.test.ts": """const example = "import {it} from 'vitest'; it('x', () => {})";""",
            "builder.test.ts": "import {test} from 'vitest'; test.each([[1]]);",
            "shadow.test.ts": "import {it} from 'vitest'; function describe(it) { it('shadow', () => {}); }",
            "support/index.ts": "export {run} from '../impl.js'; export {Interface} from '../decl';",
            "impl.ts": "export function run() { return 1; }",
            "decl.ts": "export interface Interface { field: string }",
            **{f"{n}.ts": "export class Token {}" for n in ("type", "inline", "erased", "bad", "query")},
        },
    )
    scope = _scope(tmp_path, [config])
    for name in ("suite.test.ts", "support/index.ts", "impl.ts"):
        assert scope.owners_for(name) == (config,), name
    for name in (
        "browser.test.ts",
        "example.test.ts",
        "shadow.test.ts",
        "builder.test.ts",
        "type.ts",
        "inline.ts",
        "erased.ts",
        "bad.ts",
        "query.ts",
        "decl.ts",
    ):
        assert not scope.owners_for(name), name


def test_multiple_roots_and_native_extension_order(tmp_path):
    a = Config("a/vitest.config.ts", ("a.test.ts",))
    b = Config("b/vitest.config.ts", ("b.test.ts",))
    _write(
        tmp_path,
        {
            "a.test.ts": "import * as V from 'vitest'; import './shared'; import './ambiguous'; import '@/owned'; require('@/ignored'); V.describe('A', () => {});",
            "b.test.ts": "import {it} from 'vitest'; import './shared'; it('B', () => {});",
            "shared.ts": "export const x=1;",
            "ambiguous.ts": "export const ts=1;",
            "ambiguous.js": "export const js=1;",
            "lib/owned.ts": "export const owned=1;",
            "lib/ignored.ts": "export const ignored=1;",
        },
    )
    scope = _scope(tmp_path, [a, b])
    assert scope.owners_for("a.test.ts") == (a,)
    assert scope.owners_for("b.test.ts") == (b,)
    assert scope.owners_for("shared.ts") == (a, b)
    assert scope.owners_for("ambiguous.js") == (a,) and not scope.owners_for("ambiguous.ts")
    assert scope.owners_for("lib/owned.ts") == (a,)
    assert not scope.owners_for("lib/ignored.ts")


def test_unknown_selector_can_veto_and_new_scan_sees_edits(tmp_path):
    known = Config("vite.config.js", ("unit.test.js",))
    unknown = Config("vitest.other.js", ("unit.test.js",), scope_known=False)
    _write(
        tmp_path,
        {
            "unit.test.js": "import {test} from 'vitest'; import './before.js'; test('unit', () => {});",
            "before.js": "export const old=1;",
            "after.js": "export const later=1;",
        },
    )
    scope = _scope(tmp_path, [known, unknown])
    assert scope.owners_for("unit.test.js") == (known, unknown)
    assert scope.owners_for("before.js") == (known, unknown)
    assert not _scope(tmp_path, [unknown]).owners_for("unit.test.js")
    (tmp_path / "unit.test.js").write_text("import {test} from 'vitest'; import './after.js'; test('unit',()=>{});")
    scope = _scope(tmp_path, [known])
    assert scope.owners_for("after.js") == (known,)
    assert not scope.owners_for("before.js")


def test_known_setup_files_and_module_cycle(tmp_path):
    config = Config("vite.config.ts", (), setup_files=("bootstrap.ts",), global_setup=("global.ts",))
    _write(
        tmp_path,
        {
            "bootstrap.ts": "import './bootstrap-helper';",
            "bootstrap-helper.ts": "import './bootstrap';",
            "global.ts": "import './global-helper';",
            "global-helper.ts": "export const x = 1;",
            "unrelated.ts": "export const unrelated = 1;",
        },
    )
    scope = _scope(tmp_path, [config])
    for name in ("bootstrap.ts", "bootstrap-helper.ts", "global.ts", "global-helper.ts"):
        assert scope.owners_for(name) == (config,), name
    assert not scope.owners_for("unrelated.ts")


def test_playwright_fixture_and_direct_authorship_compete_only_for_runtime_helpers(tmp_path):
    config = Config("vite.config.ts", ("unit.test.ts", "browser.spec.ts", "noise.test.ts"))
    _write(
        tmp_path,
        {
            "package.json": '{"devDependencies":{"@playwright/test":"1","vitest":"4"}}',
            "unit.test.ts": "import {it} from 'vitest'; import './both'; import './only'; it('x',()=>{});",
            "browser.spec.ts": "import {scenario as check} from './fixture'; import './both'; import type {Only} from './only'; check('real',()=>{});",
            "fixture.ts": "import {test as base} from '@playwright/test'; export const scenario = base.extend({});",
            "second.spec.ts": "import {test} from './forward'; import './pw-only'; test('second',()=>{});",
            "forward.ts": "export {test} from '@playwright/test';",
            "noise.test.ts": "import {test} from '@playwright/test'; import './only'; function unused(test) { test('local',()=>{}); }",
            "both.ts": "import './leaf';",
            "leaf.ts": "export const v=1;",
            "pw-only.ts": "export const browser=true;",
            "only.ts": "export interface Only { v: number }",
        },
    )
    scope = _scope(tmp_path, [config])
    assert scope.owners_for("both.ts") == (config,) and scope.conflicting_runner("both.ts")
    assert scope.owners_for("leaf.ts") == (config,) and scope.conflicting_runner("leaf.ts")
    assert scope.owners_for("only.ts") == (config,) and not scope.conflicting_runner("only.ts")
    assert not scope.owners_for("browser.spec.ts") and scope.conflicting_runner("browser.spec.ts")
    assert not scope.owners_for("pw-only.ts") and scope.conflicting_runner("pw-only.ts")


def test_playwright_custom_selection_loop_shadows_and_nearest_package(tmp_path):
    config = Config("vite.config.js", ("unit.test.ts",))
    _write(
        tmp_path,
        {
            "package.json": '{"devDependencies":{"@playwright/test":"1"},"scripts":{"e2e":"playwright test"}}',
            "playwright.config.cjs": "module.exports={testDir:'./e2e',testMatch:'**/*.pw.ts',testIgnore:'**/ignored.pw.ts'};",
            "unit.test.ts": "import {it} from 'vitest'; import './shared'; it('x',()=>{});",
            "e2e/live.pw.ts": "import {test} from '@playwright/test'; import '../shared'; for (const n of [1]) { test('x',()=>n); }",
            "e2e/ignored.pw.ts": "import {test} from '@playwright/test'; import '../ignored'; test('x',()=>{});",
            "e2e/sub/package.json": '{"name":"independent"}',
            "e2e/sub/other.pw.ts": "import {test} from '@playwright/test'; import '../../nested'; test('x',()=>{});",
            "e2e/shadow.pw.ts": "import {test} from '@playwright/test'; import '../shadow'; for (const test of funcs) {test('x',()=>{});}",
            "misplaced.pw.ts": "import {test} from '@playwright/test'; import './misplaced'; test('x',()=>{});",
            "e2e/wrong.spec.ts": "import {test} from '@playwright/test'; import '../wrong'; test('x',()=>{});",
            **{
                name + ".ts": "export const n = 1;"
                for name in ("shared", "ignored", "nested", "misplaced", "shadow", "wrong")
            },
        },
    )
    scope = _scope(tmp_path, [config])
    assert scope.playwright_status("shared.ts") == "confirmed"
    for file in ("ignored.ts", "nested.ts", "misplaced.ts", "shadow.ts", "wrong.ts"):
        assert scope.playwright_status(file) is None, file
    (tmp_path / "playwright.config.cjs").write_text("module.exports={testMatch: process.env.MATCH};")
    assert _scope(tmp_path, [config]).playwright_status("shared.ts") == "possible"


def test_playwright_tsconfig_path_overrides_cannot_claim_decoy(tmp_path):
    config = Config("vite.config.js", ("unit.test.ts",))
    _write(
        tmp_path,
        {
            "package.json": '{"devDependencies":{"@playwright/test":"1"}}',
            "tsconfig.json": '{"compilerOptions":{"paths":{"@helpers/*":["helpers/*"]}}}',
            "tsconfig.browser.json": '{"compilerOptions":{"paths":{"@helpers/*":["browser/*"]}}}',
            "e2e/browser.spec.ts": "import {test} from '@playwright/test'; import {both} from '@helpers/both'; test('x',()=>both);",
            "unit.test.ts": "import {it} from 'vitest'; import {both} from './helpers/both'; it('x',()=>both);",
            "helpers/both.ts": "export const both = 1;",
            "browser/both.ts": "export const both = 2;",
        },
    )
    scope = _scope(tmp_path, [config])
    assert (
        scope.owners_for("helpers/both.ts") == (config,) and scope.playwright_status("helpers/both.ts") == "confirmed"
    )
    assert scope.playwright_status("browser/both.ts") is None
    (tmp_path / "playwright.config.cjs").write_text("module.exports={tsconfig:'./tsconfig.browser.json'};")
    scope = _scope(tmp_path, [config])
    assert scope.playwright_status("helpers/both.ts") is None
    assert scope.playwright_status("browser/both.ts") == "confirmed"
