"""Member calls whose owner the code shows keep their edge (issue 136 repair).

Each shape below was measured losing its true edge when member calls stopped
resolving by name alone. The owner is evidenced in every case: a typed
constructor field, an ``extends`` clause, an ``instanceof`` check, a type
annotation, an exported construction, a barrel re-export, a tsconfig path and
a CommonJS destructuring.
"""

import pytest

from tests.test_javascript_reference_ownership import edges
from tests.test_js_edge_resolution import calls

FILES = {
    "tsconfig.json": (
        '{"compilerOptions":{"baseUrl":".","paths":{"@lib/*":["src/lib/*"],"@pkg":["./src/pkg/index.ts"]}}}\n'
    ),
    "src/pkg/feature.ts": "export interface Opt {}\nexport function featureFn() { return 1 }\n",
    "src/pkg/index.ts": "export * from './feature'\n",
    "src/alias_bare.ts": "import { featureFn } from '@pkg'\nexport function useAliasBare() {\n  return featureFn()\n}\n",
    "src/lib/factory.ts": "export class Factory {\n  static make() { return 1 }\n}\n",
    "src/alias_member.ts": (
        "import { Factory } from '@lib/factory'\nexport function useFactory() {\n  return Factory.make()\n}\n"
    ),
    "src/lib/deco.ts": "export function Deco() {\n  return (target: any) => target\n}\n",
    "src/decorated.ts": "import { Deco } from '@lib/deco'\n@Deco()\nexport class Decorated {}\n",
    "src/Comp.vue": (
        "<script setup lang=\"ts\">\nimport { featureFn } from './pkg/feature'\nconst value = featureFn()\n</script>\n"
    ),
    "src/feature.test.ts": (
        "import type { Opt } from './pkg/feature'\n"
        "import { featureFn } from './pkg/feature'\n"
        "it('runs', () => {\n  const o: Opt = {}\n  featureFn()\n})\n"
    ),
    "src/svc/app.service.ts": "export class AppService {\n  run() { return 1 }\n}\n",
    "src/di.ts": (
        "import { AppService } from './svc/app.service'\n"
        "export class Controller {\n"
        "  constructor(private readonly svc: AppService) {}\n"
        "  handle() {\n    return this.svc.run()\n  }\n}\n"
    ),
    "src/base.ts": "export class Base {\n  inherited() { return 1 }\n}\n",
    "src/derived.ts": (
        "import { Base } from './base'\n"
        "export class Derived extends Base {\n  go() {\n    return this.inherited()\n  }\n}\n"
    ),
    "src/lib/tools.ts": "export function pathTool() { return 1 }\n",
    "src/paths.ts": "import { pathTool } from '@lib/tools'\nexport function usePaths() {\n  return pathTool()\n}\n",
    "src/a.ts": "export function barrelFn() { return 1 }\n",
    "src/index.ts": "export * from './a'\n",
    "src/barrel.ts": "import { barrelFn } from './index'\nexport function useBarrel() {\n  return barrelFn()\n}\n",
    "src/inst.ts": "class Service {\n  serve() { return 1 }\n}\nexport default new Service()\n",
    "src/useinst.ts": "import svc from './inst'\nexport function useInst() {\n  return svc.serve()\n}\n",
    "src/util.js": "function helper() { return 1 }\nmodule.exports = { helper }\n",
    "src/cjs.js": "const { helper } = require('./util')\nfunction useCjs() {\n  return helper()\n}\nmodule.exports = { useCjs }\n",
    "src/errs.ts": "export class MyError extends Error {\n  code() { return 1 }\n}\n",
    "src/narrow.ts": (
        "import { MyError } from './errs'\n"
        "export function handle(e: unknown) {\n  if (e instanceof MyError) {\n    return e.code()\n  }\n}\n"
    ),
    "src/union.ts": (
        "import { AppService } from './svc/app.service'\n"
        "import { Base } from './base'\n"
        "export function both(x: AppService | Base) {\n"
        "  return x instanceof AppService ? x.run() : x.inherited()\n}\n"
    ),
    # Same member names with no evidenced owner: these must stay unresolved.
    "src/unrelated.ts": (
        "export function guess(x: any, y) {\n  x.run()\n  y.inherited()\n  return x.serve() + y.code()\n}\n"
    ),
}

SHAPES = {
    "injected constructor field": ("src/di.ts", "src/svc/app.service.ts", "AppService.run"),
    "inherited method": ("src/derived.ts", "src/base.ts", "Base.inherited"),
    "instanceof narrowing": ("src/narrow.ts", "src/errs.ts", "MyError.code"),
    "union parameter, first member": ("src/union.ts", "src/svc/app.service.ts", "AppService.run"),
    "union parameter, second member": ("src/union.ts", "src/base.ts", "Base.inherited"),
    "default-exported instance": ("src/useinst.ts", "src/inst.ts", "Service.serve"),
    "barrel re-export": ("src/barrel.ts", "src/a.ts", "barrelFn"),
    "tsconfig path": ("src/paths.ts", "src/lib/tools.ts", "pathTool"),
    "CommonJS destructuring": ("src/cjs.js", "src/util.js", "helper"),
    "exact path alias to a barrel": ("src/alias_bare.ts", "src/pkg/feature.ts", "featureFn"),
    "member through a path alias": ("src/alias_member.ts", "src/lib/factory.ts", "Factory.make"),
    "decorator through a path alias": ("src/decorated.ts", "src/lib/deco.ts", "Deco"),
    "call in a .vue script": ("src/Comp.vue", "src/pkg/feature.ts", "featureFn"),
    "type and value import of one module": ("src/feature.test.ts", "src/pkg/feature.ts", "featureFn"),
}


@pytest.fixture(scope="module")
def shape_calls(tmp_path_factory):
    from tests.conftest import git_init, index_in_process

    root = tmp_path_factory.mktemp("owner-shapes")
    for path, text in FILES.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    git_init(root)
    output, code = index_in_process(root)
    assert code == 0, output
    return calls(root)


@pytest.mark.parametrize("shape", list(SHAPES))
def test_evidenced_owner_keeps_its_edge(shape_calls, shape):
    source, target_file, target = SHAPES[shape]
    found = {(e[0], e[2], e[3]) for e in shape_calls}
    assert (source, target_file, target) in found, sorted(e for e in shape_calls if e[0] == source)


def test_unevidenced_receivers_stay_unresolved(shape_calls):
    assert not [e for e in shape_calls if e[0] == "src/unrelated.ts"], shape_calls


@pytest.mark.parametrize("prefix", ["", "apps/shop/"])
def test_vue_and_typescript_tests_share_source_alias(project_factory, prefix):
    """Keep distinct callers, including module-scope assertions in anonymous Vitest callbacks."""
    project = project_factory(
        {
            prefix + "src/lib/labels.ts": "export function emptyLabel(count: number) { return String(count) }",
            prefix + "src/ui/Screen.vue": (
                '<script setup lang="ts">\n'
                "import { emptyLabel } from '@/lib/labels'\n"
                "function showOne() { warn(emptyLabel(1)) }\n"
                "function showAll() {\n"
                "  warn(emptyLabel(2))\n"
                "  warn(`${emptyLabel(3)}!`)\n"
                "}\n"
                "</script>\n"
            ),
            prefix + "tests/ui/labels.test.ts": (
                "import { describe, expect, it } from 'vitest'\n"
                "import { emptyLabel } from '@/lib/labels'\n"
                "describe('labels', () => {\n"
                "  it('renders', () => {\n"
                "    expect(emptyLabel(1)).toBe('1')\n"
                "    expect(emptyLabel(2)).toBe('2')\n"
                "  })\n"
                "})\n"
            ),
            "apps/other/src/lib/labels.ts": "export function emptyLabel(count: number) { return '' }",
        }
    )
    screen = prefix + "src/ui/Screen.vue"
    test = prefix + "tests/ui/labels.test.ts"
    label = prefix + "src/lib/labels.ts"
    assert {edge for edge in calls(project) if edge[3] == "emptyLabel"} == {
        (screen, "showOne", label, "emptyLabel"),
        (screen, "showAll", label, "emptyLabel"),
        (test, test + "::<module>", label, "emptyLabel"),
    }


@pytest.mark.parametrize("configured", [False, True])
def test_source_alias_does_not_guess_between_project_roots(project_factory, configured):
    files = {
        "src/lib/labels.ts": "export function emptyLabel() { return 'outer' }",
        "web/src/lib/labels.ts": "export function emptyLabel() { return 'inner' }",
        "web/src/Screen.vue": (
            '<script setup lang="ts">\n'
            "import { emptyLabel as label } from '@/lib/labels'\n"
            "function show() { return label() }\n"
            "</script>\n"
        ),
    }
    if configured:
        files["web/tsconfig.json"] = '{"compilerOptions":{"paths":{"@/*":["src/*"]}}}'
    project = project_factory(files)
    links = {(row[5], row[3]) for row in edges(project) if row[4] == "emptyLabel"}
    expected = {("web/src/lib/labels.ts", kind) for kind in ("call", "import")} if configured else set()
    assert links == expected


@pytest.mark.parametrize("spec", ["type { Option }", "{ type Option }"])
def test_source_alias_keeps_explicit_component_type_exports(project_factory, spec):
    project = project_factory(
        {
            "src/Widget.vue": '<script lang="ts">\nexport interface Option { id: string }\n</script>',
            "src/Screen.vue": (
                '<script setup lang="ts">\n'
                f"import {spec} from '@/Widget.vue'\n"
                "function show(p: Option) { return p.id }\n"
                "</script>\n"
            ),
        }
    )
    assert {row[3] for row in edges(project) if row[4:] == ("Option", "src/Widget.vue")} == {"import", "type_ref"}


def test_source_alias_incremental_outer_collision(project_factory):
    from tests.conftest import index_in_process

    project = project_factory(
        {
            "web/src/labels.ts": "export function emptyLabel() { return 'inner' }",
            "web/src/Screen.vue": (
                '<script setup lang="ts">\n'
                "import { emptyLabel } from '@/labels'\n"
                "function show() { return emptyLabel() }\n"
                "</script>\n"
            ),
            "web/tests/labels.test.ts": "import { emptyLabel } from '@/labels'\nit('works', () => emptyLabel())\n",
            "web/src/unaffected.ts": "export function unaffected() { return 1 }",
            "api/src/other.ts": "export function other() { return 0 }",
        }
    )

    def links():
        return {(row[0], row[3], row[5]) for row in edges(project) if row[4] == "emptyLabel"}

    before = links()
    assert len(before) == 3
    outer = project / "src/labels.ts"
    outer.parent.mkdir()
    outer.write_text("export function emptyLabel() { return 'outer' }")
    output, code = index_in_process(project)
    assert code == 0, output
    assert "1 added, 2 modified, 0 removed" in output, output
    assert links() == set()
    outer.unlink()
    output, code = index_in_process(project)
    assert code == 0, output
    assert "0 added, 2 modified, 1 removed" in output, output
    assert links() == before
