"""JS/TS edges require a supported receiver or a non-local binding (issue 136)."""

import sqlite3

import pytest

from tests.conftest import index_in_process

REPRO = {
    "server/knob.ts": "export interface Knob {\n readonly min: number\n readonly max: number\n}\n",
    "client/clamp.ts": "export function clamp(v: number, lo: number, hi: number): number {\n return Math.max(lo, Math.min(hi, v))\n}\n",
    "server/plate.ts": "export interface Plate {\n readonly value: number\n}\n",
    "client/show.ts": "export function show(value: number): string {\n return String(value)\n}\n",
}


def edges(project):
    with sqlite3.connect(project / ".roam/index.db") as conn:
        return conn.execute(
            "SELECT sf.path, s.name, e.line, e.kind, t.name, tf.path "
            "FROM edges e JOIN symbols s ON s.id=e.source_id "
            "JOIN symbols t ON t.id=e.target_id JOIN files sf ON sf.id=s.file_id "
            "JOIN files tf ON tf.id=t.file_id ORDER BY sf.path,e.line,t.name"
        ).fetchall()


@pytest.mark.parametrize("target", ["max", "min", "value"])
def test_issue_136_no_phantom_edge(project_factory, target):
    project = project_factory(REPRO)
    assert not [e for e in edges(project) if e[4] == target], edges(project)


@pytest.mark.parametrize("language", ["typescript", "tsx", "vue"])
def test_inline_import_types_keep_positions_and_runtime_imports(language):
    from pathlib import Path

    from roam.commands.changed_files import parse_source_with_grammar
    from roam.index.parser import parse_file
    from roam.languages.registry import get_extractor

    text = """// αβ
type Rows = import(
  './a'
).Row[]
interface Model {
  item: import('./b').Box<import('./c').Row>
  ext: import('vue').Ref<Rows>
}
function run(v: ReturnType<typeof import('./d').build>) {
  return import('./lazy').then(load)
}
const selected = ref<import('./a').Row>(load())
const quoted = "import('./fake').Ghost[]"
// type Phantom = import('./fake').Foo[]
const other = obj.import('./fake').Ghost
type Nested = import('./b').Space.Row
"""
    if language == "vue":
        text = '<template>π</template><script setup lang="ts">' + text + "</script>"
    raw = text.replace("\n", "\r\n").encode()
    file = {"typescript": "f.ts", "tsx": "f.tsx", "vue": "f.vue"}[language]
    for tree, source, effective in [
        parse_file(Path(file), language, source=raw),
        parse_source_with_grammar(raw, language),
    ]:
        assert not tree.root_node.has_error
        assert len(raw) == len(source)
        assert b"import(\r\n  './a'" in source
        extractor = get_extractor(language)
        symbols = extractor.extract_symbols(tree, source, file)
        assert any(s["name"] == "Rows" and "import(" in s["signature"] for s in symbols)
        refs = extractor.extract_references(tree, source, file)
        typed = [r for r in refs if r["kind"] == "type_ref"]
        assert [(r["line"], r["binding_import_path"], r["binding_export"]) for r in typed if "binding_export" in r] == [
            (4, "./a", "Row"),
            (6, "./b", "Box"),
            (6, "./c", "Row"),
            (7, "vue", "Ref"),
            (9, "./d", "build"),
            (12, "./a", "Row"),
        ]
        assert [r["target_name"] for r in typed if "binding_export" not in r] == ["Rows"]
        calls = [r["target_name"] for r in refs if r["kind"] == "call"]
        assert calls == ["then", "ref", "load", "import"]
        assert [r["target_name"] for r in refs if r["kind"] == "module_import"].count("./lazy") == 1
        assert all(r["target_name"] not in {"$", "i", "Ghost", "Space", "Foo"} for r in refs)


def test_inline_import_types_require_type_context_and_complete_repair():
    from roam.commands.changed_files import parse_source_with_grammar
    from roam.languages.registry import get_extractor

    for raw in (
        b"const value = import('./api').answer; const other = typeof import('./api').answer",
        b"const value = a < import('./api').answer && b > (c)",
        b"const value = import('./api').then(run); const fake = /import('fake').Ghost/",
    ):
        tree, source, _ = parse_source_with_grammar(raw, "typescript")
        assert tree.root_node.text == raw
        refs = get_extractor("typescript").extract_references(tree, source, "f.ts")
        assert not [r for r in refs if r["kind"] == "type_ref"]
    bad = b"type Rows = import('./a').Row[]\nconst broken = ;\n"
    tree, _, _ = parse_source_with_grammar(bad, "typescript")
    assert tree.root_node.has_error
    assert tree.root_node.text == bad


def test_inline_import_types_resolve_by_module_and_export(project_factory, monkeypatch):
    import json

    from click.testing import CliRunner

    from roam.cli import cli

    project = project_factory(
        {
            "src/a.ts": "export interface Row { code: string }\nexport function build() { return 1 }\n",
            "src/b.ts": "export interface Row { title: string }\n",
            "src/other.ts": "export interface Ref { code: number }\nexport type Missing = string\n",
            "src/barrel.ts": "export type { Row as Renamed } from './b'\n",
            "src/usage.ts": (
                "export type First = import('@/a').Row[]\n"
                "export type Second = import('./b').Row\n"
                "export type Third = import('./barrel').Renamed\n"
                "export type External = import('vue').Ref<string>\n"
                "export type Wrong = import('./a').Missing\n"
                "export function render(v: ReturnType<typeof import('./a').build>) { return v }\n"
            ),
            "src/App.vue": (
                '<template>Δ</template>\n<script setup lang="ts">\n'
                "const rows = ref<import('./b').Row>(fetchRows())\n</script>\n"
            ),
        }
    )
    typed = [e for e in edges(project) if e[3] == "type_ref"]
    assert {(e[1], e[2], e[4], e[5]) for e in typed} == {
        ("First", 1, "Row", "src/a.ts"),
        ("Second", 2, "Row", "src/b.ts"),
        ("Third", 3, "Row", "src/b.ts"),
        ("render", 6, "build", "src/a.ts"),
        ("rows", 3, "Row", "src/b.ts"),
    }
    assert not [e for e in edges(project) if e[3:5] == ("call", "build")]
    monkeypatch.chdir(project)
    result = CliRunner().invoke(cli, ["--json", "uses", "build"])
    assert result.exit_code == 0, result.output
    assert [row["name"] for row in json.loads(result.stdout)["consumers"]["type_ref"]] == ["render"]


def test_generic_payloads_walk_named_tuples_and_callback_types():
    from tree_sitter_language_pack import get_parser

    from roam.languages.typescript_lang import TypeScriptExtractor

    source = b"""import type { Item as Row } from './models'
const emit = defineEmits<{
    change: [target: Row, other?: Row[]]
    (e: 'open', item: Row): void
    close(item: Row): Row
    key: keyof Row
    title: Row['title']
    complete: (arg: Row) => Row
    hidden: <Row>(value: Row) => Row
    masked<Row>(arg: Row): Row;
    <Row>(e: 'shadow', item: Row): Row
    Row: [Row: string]
}>()
"""
    tree = get_parser("typescript").parse(source)
    assert not tree.root_node.has_error
    refs = TypeScriptExtractor().extract_references(tree, source, "emit.ts")
    typed = [ref for ref in refs if ref["kind"] == "type_ref"]
    assert [r["line"] for r in typed] == [3, 3, 4, 5, 5, 6, 7, 8, 8]
    assert all(r["binding_import_path"] == "./models" and r["binding_export"] == "Item" for r in typed)


def test_type_import_and_typeof_keep_separate_targets_in_the_same_module(project_factory):
    project = project_factory(
        {
            "models.ts": (
                "export type Result = { value: number }\n"
                "export const Result = { value: 42 }\n"
                "export interface OnlyType { value: string }\n"
                "export const onlyValue = 7\n"
            ),
            "barrel.ts": "export * from './models'\n",
            "use.ts": (
                "import type { Result as Model } from './barrel'\n"
                "export type Shape = import('./barrel').Result\n"
                "export type Value = typeof import('./barrel').Result\n"
                "export const selected = ref<Model>()\n"
                "export type NoValue = typeof import('./models').OnlyType\n"
                "export type NoType = import('./models').onlyValue\n"
            ),
        }
    )
    with sqlite3.connect(project / ".roam/index.db") as conn:
        targets = conn.execute(
            "SELECT s.name, t.name, t.line_start FROM edges e JOIN symbols s ON s.id=e.source_id "
            "JOIN symbols t ON t.id=e.target_id WHERE e.kind = 'type_ref' ORDER BY e.line"
        ).fetchall()
    assert targets == [("Shape", "Result", 1), ("Value", "Result", 2), ("selected", "Result", 1)]


def test_import_then_type_reexport_preserves_both_aliases_and_cycles(project_factory):
    project = project_factory(
        {
            "src/models.ts": "export interface Item { tag: string }\n",
            "src/query.ts": "import type { Item as Local } from '@/models'\nexport type { Local as Row }\n",
            "src/service.ts": "import { type Row } from './query'\nexport { type Row }\n",
            "src/other.ts": "export interface Row { title: string }\nexport interface Loop {}\n",
            "src/cycle.ts": "import type { Loop } from './loop'\nexport type { Loop }\n",
            "src/loop.ts": "import type { Loop } from './cycle'\nexport type { Loop }\n",
            "src/use.ts": (
                "import type { Row as Selected } from './service'\n"
                "export const selection = ref<Selected | null>()\n"
                "export type Loaded = import('./query').Row[]\n"
                "export type Lost = import('./cycle').Loop\n"
            ),
        }
    )
    typed = [e for e in edges(project) if e[0] == "src/use.ts" and e[3] == "type_ref"]
    assert {(e[1], e[2], e[4], e[5]) for e in typed} == {
        ("selection", 2, "Item", "src/models.ts"),
        ("Loaded", 3, "Item", "src/models.ts"),
    }


@pytest.mark.parametrize("language", ["typescript", "tsx"])
def test_generic_loader_type_query_preserves_real_dynamic_call(language):
    from roam.commands.changed_files import parse_source_with_grammar
    from roam.languages.registry import get_extractor

    source = (
        b"mock('./api', async (original) => ({\n"
        b"  ...(await original<typeof import('./api')>()),\n"
        b"  use: () => import('./live'),\n"
        b"}))\n"
        b"async function build() {\n"
        b"  const actual = await original<typeof import('./copy')>()\n"
        b"  return { ...actual, value: read() }\n}\n"
    )
    tree, raw, _ = parse_source_with_grammar(source, language)
    assert not tree.root_node.has_error
    assert raw == source
    refs = get_extractor(language).extract_references(tree, raw, "driver.ts")
    assert [(r["target_name"], r["line"]) for r in refs if r["kind"] == "module_import"] == [("./live", 3)]
    assert any(r["target_name"] == "read" and r["line"] == 7 for r in refs)
    assert all(r["target_name"] not in {"$", "i"} for r in refs)
    broken, _, _ = parse_source_with_grammar(source + b"const broken = ;", language)
    assert broken.root_node.has_error


def test_inline_instantiated_typeof_uses_value_namespace():
    from roam.commands.changed_files import parse_source_with_grammar
    from roam.languages.typescript_lang import TypeScriptExtractor

    source = (
        b"type Builder = typeof import('./x').make<string>\n"
        b"type Shape = import('./x').make<string>\n"
        b"type Outer = typeof import('./x').make<import('./other').Item[]>\n"
    )
    tree, _, _ = parse_source_with_grammar(source, "typescript")
    assert not tree.root_node.has_error
    refs = TypeScriptExtractor().extract_references(tree, source, "usage.ts")
    assert [(r["target_name"], r["binding_namespace"]) for r in refs if r["kind"] == "type_ref"] == [
        ("make", "value"),
        ("make", "type"),
        ("make", "value"),
        ("Item", "type"),
    ]
    assert not [r for r in refs if r["kind"] == "call"]


def test_inline_type_import_keeps_the_enclosing_function(project_factory):
    project = project_factory(
        {
            "src/models.ts": "export interface Item { tag: string }\n",
            "src/usage.ts": (
                "export const options = 0\n"
                "export function build() {\n"
                "  const options = ref<import('./models').Item[]>()\n"
                "  return options\n"
                "}\n"
            ),
        }
    )
    typed = [e for e in edges(project) if e[3] == "type_ref"]
    assert typed == [("src/usage.ts", "build", 3, "type_ref", "Item", "src/models.ts")]


def test_generic_invocations_emit_bound_type_references_once():
    from tree_sitter_language_pack import get_parser

    from roam.languages.typescript_lang import TypeScriptExtractor

    source = b"""import type { Item as Row } from './models'
interface Local { title: string }
const state = ref<ReadonlyArray<Row> | null>(load())
const index = new Map<string, Local[]>()
const settings = defineProps<{ items?: Array<Row>, active: Local }>()
function wrap<Row>() {
  return build<Row>(read())
}
function local() {
  type Row = number
  return ref<Row>(0)
}
const missing = ref<Unbound>()
const compare = left < middle && middle > right
"""
    tree = get_parser("typescript").parse(source)
    assert not tree.root_node.has_error
    refs = TypeScriptExtractor().extract_references(tree, source, "app.ts")
    types = [r for r in refs if r["kind"] == "type_ref"]
    assert [(r["source_name"], r["target_name"], r["line"]) for r in types] == [
        ("state", "Row", 3),
        ("index", "Local", 4),
        ("settings", "Row", 5),
        ("settings", "Local", 5),
    ]
    assert types[0]["binding_import_path"] == "./models"
    assert types[0]["binding_export"] == "Item"
    assert [r["target_name"] for r in refs if r["kind"] == "call"] == [
        "ref",
        "load",
        "Map",
        "defineProps",
        "build",
        "read",
        "ref",
        "ref",
    ]


@pytest.mark.parametrize("language", ["javascript", "typescript"])
def test_immediately_invoked_factory_preserves_both_argument_lists(language):
    from tree_sitter_language_pack import get_parser

    from roam.languages.registry import get_extractor

    source = b"const result = build(load())(save())"
    tree = get_parser(language).parse(source)
    refs = get_extractor(language).extract_references(tree, source, "app.js")
    assert [ref["target_name"] for ref in refs if ref["kind"] == "call"] == ["build", "load", "save"]


@pytest.mark.parametrize("language", ["javascript", "typescript"])
def test_wrapped_callees_keep_real_calls_and_skip_dynamic_targets(language):
    from tree_sitter_language_pack import get_parser

    from roam.languages.registry import get_extractor

    source = b"""import { execute as run } from './runner'
async function task() {
  (/* explicit */ (run))(load());
  (factory(read()))(save());
  (await resolve())(send());
  handlers[select()](finish());
  (choose() ? left : right)(next());
}
function shadow(run) { (run)(check()) }
"""
    tree = get_parser(language).parse(source)
    assert not tree.root_node.has_error
    refs = get_extractor(language).extract_references(tree, source, "app.js")
    calls = [r for r in refs if r["kind"] == "call"]
    assert [(r["source_name"], r["target_name"]) for r in calls] == [
        ("task", name)
        for name in ("run", "load", "factory", "read", "save", "resolve", "send", "select", "finish", "choose", "next")
    ] + [("shadow", "check")]
    assert (calls[0]["binding_import_path"], calls[0]["binding_export"]) == ("./runner", "execute")


def test_nested_type_members_retain_imports_without_binding_labels_or_generics():
    from tree_sitter_language_pack import get_parser

    from roam.languages.typescript_lang import TypeScriptExtractor

    source = b"""import type { Item as Row } from './models'
export type Payload = {
  item: { rows: ReadonlyArray<Row> }
  complete: (result: Row) => Row
  receive(value: Row): Row;
  <T>(value: T): Row
  masked<Row>(value: Row): Row
  Row: [Row: string]
  event: [value: Row, extra?: Row[]]
}
function handle(input: { row: Row | null }): { get: () => Row } { throw Error() }
function ignore<Row>(input: { row: Row }) {}
"""
    tree = get_parser("typescript").parse(source)
    assert not tree.root_node.has_error
    refs = TypeScriptExtractor().extract_references(tree, source, "app.ts")
    typed = [r for r in refs if r["kind"] == "type_ref" and r["target_name"] == "Row"]
    assert [r["line"] for r in typed] == [3, 4, 4, 5, 5, 6, 9, 9, 11, 11]
    assert all(r["binding_import_path"] == "./models" and r["binding_export"] == "Item" for r in typed)
    assert all(r["source_name"] == "Payload" for r in typed[:8])


def test_awaited_generic_callees_keep_bindings_and_distinguish_awaited_results():
    from tree_sitter_language_pack import get_parser

    from roam.languages.typescript_lang import TypeScriptExtractor

    source = b"""import { fetchOne as load, type Item as Row } from './models'
import * as api from './client'
async function open<T = Row>() {
  await load<Row>(parse());
  await api.read<Row>();
  (await promised)<Row>();
  (async () => { await load<Row>() })()
}
async function masked(load: unknown) { await load<Row>() }
"""
    tree = get_parser("typescript").parse(source)
    assert not tree.root_node.has_error
    refs = TypeScriptExtractor().extract_references(tree, source, "app.ts")
    calls = [r for r in refs if r["kind"] == "call"]
    assert [(r["line"], r["target_name"]) for r in calls] == [
        (4, "load"),
        (4, "parse"),
        (5, "read"),
        (7, "load"),
    ]
    assert all(calls[i]["binding_export"] == "fetchOne" for i in (0, 3))
    assert [r["line"] for r in refs if r["kind"] == "type_ref"] == [3, 4, 5, 6, 7, 9]


def test_nested_type_members_do_not_leak_unbound_names_into_other_modules():
    from tree_sitter_language_pack import get_parser

    from roam.languages.typescript_lang import TypeScriptExtractor

    source = b"""interface Local { key: string }
type Envelope = { main: Local, extra: Missing, values: [item: Other] }
function sample<T = AlsoMissing>(input: { current: Local }) {}
"""
    tree = get_parser("typescript").parse(source)
    assert not tree.root_node.has_error
    refs = TypeScriptExtractor().extract_references(tree, source, "app.ts")
    assert [(r["line"], r["target_name"]) for r in refs if r["kind"] == "type_ref"] == [(2, "Local"), (3, "Local")]


def test_vue_nested_types_and_ts_wrapped_calls_reach_uses(project_factory, monkeypatch):
    import json

    from click.testing import CliRunner

    from roam.cli import cli

    project = project_factory(
        {
            "models.ts": "export interface Item { code: string }\nexport function execute() {}\n",
            "other.ts": "export interface Row { title: string }\nexport function run() {}\n",
            "App.vue": (
                '<template><div /></template>\n<script setup lang="ts">\n'
                "import type { Item as Row } from './models'\n"
                "function open(input: { rows: Row[] }) {}\n"
                "function masked<Row>(input: { row: Row }) {}\n"
                "</script>\n"
            ),
            "api.ts": (
                "import { type Item as Row, execute as run } from './models'\n"
                "export type Form = { current: Row | null }\n"
                "export function submit() { (run!)() }\n"
            ),
        }
    )
    observed = [e for e in edges(project) if e[3] in {"type_ref", "call"}]
    assert observed == [
        ("App.vue", "open", 4, "type_ref", "Item", "models.ts"),
        ("api.ts", "Form", 2, "type_ref", "Item", "models.ts"),
        ("api.ts", "submit", 3, "call", "execute", "models.ts"),
    ]
    monkeypatch.chdir(project)
    result = CliRunner().invoke(cli, ["--json", "uses", "models.ts:Item"])
    assert result.exit_code == 0, result.output
    assert {row["name"] for row in json.loads(result.stdout)["consumers"]["type_ref"]} == {"Form", "open"}


def test_generic_invocations_link_vue_and_ts_consumers(project_factory, monkeypatch):
    import json

    from click.testing import CliRunner

    from roam.cli import cli

    project = project_factory(
        {
            "models.ts": "export interface Item { code: string }\n",
            "other.ts": "export interface Row { title: string }\n",
            "App.vue": (
                '<template><main /></template>\n<script setup lang="ts">\n'
                "import type { Item as Row } from './models'\n"
                "const props = defineProps<{ items: Row[] }>()\n"
                "const selected = ref<Row | null>(null)\n"
                "</script>\n"
            ),
            "cache.ts": (
                "import type { Item as Row } from './models'\n"
                "const cache = new Map<string, Row>()\n"
                "const erased = ref<Unbound>()\n"
                "const factory = createStore<Row>({})()\n"
            ),
            "decoy.ts": "export interface Unbound { title: string }\n",
        }
    )
    refs = [e for e in edges(project) if e[3] == "type_ref"]
    assert {(e[0], e[1], e[2], e[4], e[5]) for e in refs} == {
        ("App.vue", "props", 4, "Item", "models.ts"),
        ("App.vue", "selected", 5, "Item", "models.ts"),
        ("cache.ts", "cache", 2, "Item", "models.ts"),
        ("cache.ts", "factory", 4, "Item", "models.ts"),
    }
    monkeypatch.chdir(project)
    result = CliRunner().invoke(cli, ["--json", "uses", "Item"])
    assert result.exit_code == 0, result.output
    consumers = json.loads(result.stdout)["consumers"]["type_ref"]
    assert sorted(row["name"] for row in consumers) == ["cache", "factory", "props", "selected"]


CONTROLS = [
    (
        {
            "dep.ts": "export function parse() {}\n",
            "app.ts": "import { parse } from './dep'\nexport function run() { parse() }\n",
        },
        "run",
        "parse",
        "dep.ts",
    ),
    ({"app.ts": "class Worker {\n work() {}\n run() { this.work() }\n}\n"}, "run", "work", "app.ts"),
    (
        {
            "app.ts": "class Worker { work() {} }\nexport function run() { const worker = new Worker(); worker.work() }\n"
        },
        "run",
        "work",
        "app.ts",
    ),
    (
        {
            "dep.ts": "export function parse() {}\n",
            "app.ts": "import * as util from './dep'\nexport function run() { util.parse() }\n",
        },
        "run",
        "parse",
        "dep.ts",
    ),
    (
        {
            "api.ts": "export const api = {\n get() { return 1 }\n}\n",
            "app.ts": "import { api } from './api'\nexport function run() { api.get() }\n",
        },
        "run",
        "get",
        "api.ts",
    ),
    ({"app.ts": "function parse() {}\nexport function run() { parse() }\n"}, "run", "parse", "app.ts"),
    (
        {
            "dep.ts": "export function parse() {}\n",
            "barrel.ts": "export { parse } from './dep'\n",
            "app.ts": "import { parse } from './barrel'\nexport function run() { parse() }\n",
        },
        "run",
        "parse",
        "dep.ts",
    ),
    (
        {
            "Widget.tsx": "export function Widget() { return <div/> }\n",
            "app.tsx": "import { Widget } from './Widget'\nexport function App() { return <Widget/> }\n",
        },
        "App",
        "Widget",
        "Widget.tsx",
    ),
]


@pytest.mark.parametrize(
    "files,caller,target,target_file",
    CONTROLS,
    ids=["imported-bare", "this", "instance", "namespace", "imported-object", "same-file", "reexport", "react"],
)
def test_supported_control(project_factory, files, caller, target, target_file):
    project = project_factory(files)
    assert any(e[1] == caller and e[3] == "call" and e[4:] == (target, target_file) for e in edges(project)), edges(
        project
    )

    caller_file = "app.tsx" if "app.tsx" in files else "app.ts"
    (project / caller_file).write_text(files[caller_file] + "// changed caller\n")
    output, code = index_in_process(project)
    assert code == 0, output
    assert any(e[1] == caller and e[3] == "call" and e[4:] == (target, target_file) for e in edges(project)), edges(
        project
    )


def test_incremental_keeps_controls_and_removes_phantoms(project_factory):
    files = dict(REPRO)
    files["client/show.ts"] = (
        "import { parse } from '../dep'\nexport function show(value: number) { parse(); return String(value) }\n"
    )
    files["dep.ts"] = "export function parse() {}\n"
    project = project_factory(files)
    before = edges(project)
    (project / "client/show.ts").write_text(files["client/show.ts"].replace("parse();", "parse(); Math.max(1, 2);"))
    output, code = index_in_process(project)
    assert code == 0, output
    after = edges(project)
    assert not [e for e in after if e[4] in {"min", "max", "value"}], after
    assert any(e[1] == "show" and e[4:] == ("parse", "dep.ts") for e in after)
    assert [e for e in before if e[4] == "parse"] == [e for e in after if e[4] == "parse"]


@pytest.mark.parametrize("extension", ["js", "ts"])
@pytest.mark.parametrize(
    "expression", ["Math.max(1, 2)", "logger.max()", "unknown.max()", "make().max()", "new unknown.max()"]
)
def test_member_does_not_bind_by_property_name(project_factory, extension, expression):
    project = project_factory(
        {
            f"app.{extension}": f"function max() {{}}\nexport function run() {{ {expression} }}\n",
            f"other.{extension}": "export class Other { max() {} }\n",
        }
    )
    assert not [e for e in edges(project) if e[3] == "call" and e[4] == "max"], edges(project)


@pytest.mark.parametrize("binding", ["value", "{ value }", "[value]", "value = 1", "...value"])
def test_parameter_bindings_are_not_global_references(project_factory, binding):
    project = project_factory(
        {
            "app.js": f"export function run({binding}) {{ consume(value); return {{ value }} }}\n",
            "other.js": "export const value = 1\n",
        }
    )
    assert not [e for e in edges(project) if e[4] == "value"], edges(project)


@pytest.mark.parametrize(
    "declaration", ["const value = 1", "let { x: value } = input", "let [value] = input", "var value = 1"]
)
def test_local_declarations_are_not_global_references(project_factory, declaration):
    project = project_factory(
        {
            "app.js": f"export function run() {{ {declaration}; consume(value) }}\n",
            "other.js": "export const value = 1\n",
        }
    )
    assert not [e for e in edges(project) if e[4] == "value"], edges(project)


def test_shadowed_import_receiver_does_not_bind(project_factory):
    project = project_factory(
        {
            "app.ts": "import * as util from './dep'\nexport function run(util: unknown) { util.parse() }\n",
            "dep.ts": "export function parse() {}\n",
        }
    )
    assert not [e for e in edges(project) if e[3] == "call" and e[4] == "parse"], edges(project)


def test_bare_callback_kept_but_parameter_callback_not_guessed(project_factory):
    project = project_factory(
        {
            "app.ts": "import { callback } from './dep'\nexport function run() { consume(callback) }\nexport function shadow(callback: unknown) { consume(callback) }\n",
            "dep.ts": "export function callback() {}\n",
        }
    )
    refs = [e for e in edges(project) if e[3] == "reference" and e[4] == "callback"]
    assert [e[1] for e in refs] == ["run"], refs


@pytest.mark.parametrize("source_ext,target_ext", [("ts", "py"), ("py", "ts")])
def test_name_fallback_stays_in_language_family(project_factory, source_ext, target_ext):
    caller = "export function run() { foreign() }\n" if source_ext == "ts" else "def run():\n    foreign()\n"
    target = "export function foreign() {}\n" if target_ext == "ts" else "def foreign():\n    pass\n"
    project = project_factory({f"app.{source_ext}": caller, f"other.{target_ext}": target})
    assert not [e for e in edges(project) if e[4] == "foreign"], edges(project)


@pytest.mark.parametrize("extension", ["py", "ts"])
def test_same_language_fallback_still_works(project_factory, extension):
    caller = "export function run() { helper() }\n" if extension == "ts" else "def run():\n    helper()\n"
    target = "export function helper() {}\n" if extension == "ts" else "def helper():\n    pass\n"
    project = project_factory({f"client/app.{extension}": caller, f"lib/other.{extension}": target})
    assert any(e[4] == "helper" and e[3] == "call" for e in edges(project)), edges(project)


def test_receiver_cache_separates_unknown_and_imported_namespace(project_factory):
    project = project_factory(
        {
            "app.ts": "import * as util from './dep'\nexport function unknownRun(unknown: any) { unknown.parse() }\nexport function run() { util.parse() }\n",
            "dep.ts": "export function parse() {}\n",
        }
    )
    assert len([e for e in edges(project) if e[4] == "parse" and e[3] == "call"]) == 1
    # Contract strengthening: keep count=1; separate callers so a false
    # unknown edge cannot deduplicate into the supported run edge.
    from tests.test_js_edge_resolution import _calls

    assert _calls(project) == {("app.ts", "run", "dep.ts", "parse")}


def test_var_binding_is_hoisted_out_of_block(project_factory):
    project = project_factory(
        {
            "app.js": "export function run() { if (true) { var value = 1 } consume(value) }\n",
            "other.js": "export const value = 2\n",
        }
    )
    assert not [e for e in edges(project) if e[4] == "value"], edges(project)


def test_local_constructor_parameter_shadows_import(project_factory):
    project = project_factory(
        {
            "app.ts": "import { Worker } from './dep'\nexport function run(Worker: any) { const x = new Worker(); x.work() }\n",
            "dep.ts": "export class Worker { work() {} }\n",
        }
    )
    assert not [e for e in edges(project) if e[3] == "call" and e[4] in {"work", "Worker"}], edges(project)


@pytest.mark.parametrize(
    "declaration", ["for (const value of []) { consume(value) }", "try {} catch (value) { consume(value) }"]
)
def test_loop_and_catch_bindings_are_local(project_factory, declaration):
    project = project_factory(
        {
            "app.js": f"export function run() {{ {declaration} }}\n",
            "other.js": "export const value = 2\n",
        }
    )
    assert not [e for e in edges(project) if e[4] == "value"], edges(project)


def test_namespace_cannot_call_private_function(project_factory):
    project = project_factory(
        {
            "app.ts": "import * as util from './dep'\nexport function run() { util.hidden() }\n",
            "dep.ts": "function hidden() {}\nexport function visible() {}\n",
        }
    )
    assert not [e for e in edges(project) if e[4] == "hidden"], edges(project)


def test_incremental_changed_file_drops_pre_repair_persisted_edge(project_factory):
    project = project_factory(REPRO)
    # Reproduce the persisted pre-repair value edge, then change its source file.
    with sqlite3.connect(project / ".roam/index.db") as conn:
        source_id, source_file_id = conn.execute(
            "SELECT s.id,s.file_id FROM symbols s JOIN files f ON f.id=s.file_id "
            "WHERE s.name='show' AND f.path='client/show.ts'"
        ).fetchone()
        target_id = conn.execute("SELECT id FROM symbols WHERE qualified_name='Plate.value'").fetchone()[0]
        conn.execute(
            "INSERT INTO edges (source_id,target_id,kind,line,source_file_id) VALUES (?,?,'reference',2,?)",
            (source_id, target_id, source_file_id),
        )
    assert any(e[4] == "value" for e in edges(project))
    (project / "client/show.ts").write_text(REPRO["client/show.ts"] + "// changed source\n")
    output, code = index_in_process(project)
    assert code == 0, output
    assert not [e for e in edges(project) if e[4] == "value"], edges(project)


@pytest.mark.parametrize("annotation", ["Api", "Api<string>"])
def test_explicit_parameter_type_keeps_only_its_own_member(project_factory, annotation):
    project = project_factory(
        {
            "app.ts": f"import {{ Api }} from './api'\nexport function run(api: {annotation}) {{ api.get() }}\n",
            "api.ts": "export interface Api<T = string> { get(): T }\n",
            "decoy.ts": "export interface Other { get(): string }\n",
        }
    )
    assert [e[5] for e in edges(project) if e[3] == "call" and e[4] == "get"] == ["api.ts"]


def test_annotated_variable_keeps_member_and_unknown_variable_drops_it(project_factory):
    project = project_factory(
        {
            "app.ts": "interface Api { get(): string }\nexport function run() { const api: Api = factory(); api.get() }\nexport function unknownRun() { const unknown = factory(); unknown.get() }\n",
        }
    )
    assert len([e for e in edges(project) if e[3] == "call" and e[4] == "get"]) == 1
    # Unchanged count, now with caller identities that expose dedup masking.
    from tests.test_js_edge_resolution import _calls

    assert _calls(project) == {("app.ts", "run", "app.ts", "Api.get")}
