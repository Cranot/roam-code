"""Module-use evidence is distinct from the original scanner's syntax forms."""

from __future__ import annotations

from roam.languages.js_imports import js_module_specifiers


def uses(source, language="typescript", **kwargs):
    details = {}
    old = js_module_specifiers(source, language)
    rows = js_module_specifiers(source, language, module_uses=details, **kwargs)
    assert rows == old
    return {name: details[(line, name, form)] for line, name, form in rows}


def test_declaration_files_preserve_explicit_types_and_have_no_emitted_imports():
    source = """import './augment'; export * from './api'; import type {T} from './type';
export {type U} from './inline'; type K = typeof import('./lookup');
"""
    baseline = uses(source)
    assert baseline["./augment"] == "side_effect_import"
    assert uses(source, declaration_file=True) == {
        "./augment": "declaration_only",
        "./api": "declaration_only",
        "./type": "explicit_type_only",
        "./inline": "inline_type_only",
        "./lookup": "type_query",
    }


def test_module_use_distinguishes_erased_queries_from_expression_imports():
    source = """
import {vi} from 'vitest';
type Shape = typeof import('./annotation');
type Field = import('./member').Field;
vi.mock('./same', async (get) => ({...await get<typeof import('./same')>()}));
const lazy = () => import('./lazy');
const eagerExpression = typeof import('./expression');
const required = require('./commonjs');
"""
    assert uses(source) == {
        "vitest": "value_import",
        "./annotation": "type_query",
        "./member": "type_query",
        "./same": "type_query",
        "./lazy": "dynamic_import",
        "./expression": "dynamic_import",
        "./commonjs": "commonjs_require",
    }


def test_typescript_local_bindings_and_side_effects():
    source = """
import { make as build } from './used';
import { unused } from './unused';
import { boxed } from './shadow';
import { Format } from './format';
import { D } from './default';
import { type NumberF } from './inline';
import type { Option } from './explicit';
import './startup';
export type { T } from './contracts';
export * from './exports';
export const run = () => build();
export default D;
type F = typeof Format;
function foo(boxed: unknown) { return boxed }
// unused() appears only in a comment
"""
    assert uses(source) == {
        "./used": "value_import",
        "./unused": "elision_dependent",
        "./shadow": "elision_dependent",
        "./format": "elision_dependent",
        "./default": "value_import",
        "./inline": "inline_type_only",
        "./explicit": "explicit_type_only",
        "./startup": "side_effect_import",
        "./contracts": "explicit_type_only",
        "./exports": "value_reexport",
    }


def test_module_use_keeps_unknown_template_and_recovery_evidence_bounded():
    assert uses(
        '<script setup lang="ts">import Widget from "./widget";</script><template><Widget/></template>', "vue"
    ) == {"./widget": "unknown"}
    assert uses("import { unused } from './js';", "javascript") == {"./js": "value_import"}
    assert uses("import m = require('./legacy'); m();") == {"./legacy": "commonjs_require"}


def test_module_use_proves_only_identifiable_values():
    source = """
import {vi as testDoubles} from 'vitest';
import {live} from './live';
import {name} from './shadowed';
import {pub} from './forward';
import {nope} from './alias';
import {other} from './source';
function f(name: string) { return () => name }
function g(live: string) { return live }
const independent = [live] as const;
export {pub, type other as nope};
testDoubles.mock(import('./runner-target'));
custom.mock(import('./value'));
"""
    result = uses(source)
    assert result["./live"] == "value_import"
    assert result["./shadowed"] == "elision_dependent"
    assert result["./forward"] == "unknown"
    assert result["./source"] == result["./alias"] == "elision_dependent"
    assert result["./runner-target"] == "unknown"
    assert result["./value"] == "dynamic_import"
    assert uses("function f(require) {return require('./local')}; require('./global')", "javascript") == {
        "./local": "unknown",
        "./global": "commonjs_require",
    }


def test_import_uses_preserve_same_key_collisions_and_generic_call_with_argument():
    assert uses("type T = typeof import('./x'); const x = import('./x');") == {"./x": "unknown"}
    assert uses("import {a} from './both'; import {b} from './both'; b()") == {"./both": "unknown"}
    assert uses("const actual = await vi.importActual<typeof import('./x')>('./x')") == {"./x": "type_query"}
    assert uses("import {$} from './unused-dollar'; const act=loader<typeof import('./x')>('thing')") == {
        "./unused-dollar": "elision_dependent",
        "./x": "type_query",
    }


def test_module_keywords_and_binding_spellings_require_their_exact_ast_roles():
    source = """
import {run} from './prefix'; import {runner} from './longer';
import {$, café, 重 as 計} from './unicode'; import {shadow} from './bound';
const story = "require('./quoted') and export from './text'";
const fake = {require: loader}; fake.require('./member');
function calc({real: [shadow = 0]}) { return shadow }
export const result = () => runner() + café + $ + 計;
export {helper} from './bridge'; const next = import('./dynamic');
"""
    assert uses(source) == {
        "./prefix": "elision_dependent",
        "./longer": "value_import",
        "./unicode": "value_import",
        "./bound": "elision_dependent",
        "./bridge": "unknown",
        "./dynamic": "dynamic_import",
    }


def test_scanner_observer_reuses_the_parsed_tree_and_omits_component_regions():
    seen = []
    uses("import {x} from './x'; x();", observe_tree=lambda tree, root: seen.append((tree.root_node, root)))
    assert len(seen) == 1 and seen[0][0] == seen[0][1]
    uses("<script>import './x'</script>", "vue", observe_tree=lambda *args: seen.append(args))
    assert len(seen) == 1
