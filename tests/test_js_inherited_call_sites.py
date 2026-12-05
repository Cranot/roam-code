"""Persist exact call-site and declaration identities for two inherited JS/TS call shapes."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from tests.conftest import index_in_process


def targets(project, file, caller, text):
    lines = (project / file).read_text(encoding="utf-8").splitlines()
    (site,) = [i for i, line in enumerate(lines, 1) if text in line]
    with closing(sqlite3.connect(project / ".roam/index.db")) as conn:
        return set(
            conn.execute(
                "SELECT tf.path, t.qualified_name, t.line_start FROM edges e "
                "JOIN symbols s ON s.id=e.source_id JOIN files sf ON sf.id=s.file_id "
                "JOIN symbols t ON t.id=e.target_id JOIN files tf ON tf.id=t.file_id "
                "WHERE e.kind='call' AND sf.path=? AND s.qualified_name=? AND e.line=?",
                (file, caller, site),
            )
        )


@pytest.fixture(params=["ts", "js"])
def inherited_project(request, project_factory):
    ext = request.param
    return project_factory(
        {
            f"base.{ext}": """export class Text {
  replace(x) { return x; }
  static replace(x) { return x; }
  slice() { return this; }
}
export class RangeValue {
  range() { return Range.create(); }
  eq(other) { return this === other; }
}
export class Range {
  static create() { return new Range(); }
}
""",
            f"decoy.{ext}": """export class Text { replace(x) { return x; } }
export class RangeValue { range() { return 1; } }
export class EditorSelection { static range() { return 2; } }
""",
            f"client.{ext}": """import { Text as Parent, RangeValue as Base } from './base';
export class TextLeaf extends Parent {
  replace(x) { return super.replace(x); }
  static viaStatic(x) { return super.replace(x); }
}
export class Value extends Base {}
export function mk() { return new Value().range(); }
export class OwnValue extends Base { range() { return 3; } }
export function own() { return new OwnValue().range(); }
export function sliceArray(children) { return children.slice(1); }
""",
            "other.py": "class Text:\n    def replace(self, x):\n        return x\n",
        }
    ), ext


def test_super_calls_the_parent_instance_declaration(inherited_project):
    project, ext = inherited_project
    assert targets(project, f"client.{ext}", "TextLeaf.replace", "  replace(x) { return super.replace") == {
        (f"base.{ext}", "Text.replace", 2)
    }


def test_new_then_inherited_method_preserves_the_constructor(inherited_project):
    project, ext = inherited_project
    assert targets(project, f"client.{ext}", "mk", "new Value().range") == {
        (f"client.{ext}", "Value", 6),
        (f"base.{ext}", "RangeValue.range", 7),
    }


def test_static_super_selects_the_static_declaration(inherited_project):
    project, ext = inherited_project
    assert targets(project, f"client.{ext}", "TextLeaf.viaStatic", "static viaStatic") == {
        (f"base.{ext}", "Text.replace", 3)
    }


def test_concrete_override_wins(inherited_project):
    project, ext = inherited_project
    assert targets(project, f"client.{ext}", "own", "new OwnValue().range") == {
        (f"client.{ext}", "OwnValue", 8),
        (f"client.{ext}", "OwnValue.range", 8),
    }


def test_static_positive_and_unknown_array_negative_are_retained(inherited_project):
    project, ext = inherited_project
    assert targets(project, f"client.{ext}", "sliceArray", "children.slice") == set()
    assert targets(project, f"base.{ext}", "RangeValue.range", "return Range.create") == {
        (f"base.{ext}", "Range.create", 11)
    }


def test_existing_typed_receiver_and_interface_targets(project_factory):
    project = project_factory(
        {
            "types.ts": """export class RangeValue { eq(other: RangeValue) { return this === other; } }
export interface RangeComparator { comparePoint(): void }
export function cmpVal(a: RangeValue, b: RangeValue) { return a.eq(b); }
export function compare(c: RangeComparator) { c.comparePoint(); }
""",
            "unrelated.ts": "export class Other { eq() {} comparePoint() {} }\n",
        }
    )
    assert targets(project, "types.ts", "cmpVal", "return a.eq") == {("types.ts", "RangeValue.eq", 1)}
    assert targets(project, "types.ts", "compare", "c.comparePoint") == {
        ("types.ts", "RangeComparator.comparePoint", 2)
    }


def test_incremental_reparenting_retargets_super_and_external_constructor_calls(project_factory):
    project = project_factory(
        {
            "base.ts": "export class A { mark() {} }\nexport class B { mark() {} }\n",
            "child.ts": """import { A, B } from './base';
export class Child extends A { delegate() { return super.mark(); } }
""",
            "usage.ts": "import { Child } from './child';\nexport function read() { return new Child().mark(); }\n",
        }
    )

    def edges():
        return (
            targets(project, "child.ts", "Child.delegate", "return super.mark"),
            targets(project, "usage.ts", "read", "new Child().mark"),
        )

    child = ("child.ts", "Child", 2)
    first = ("base.ts", "A.mark", 1)
    assert edges() == ({first}, {child, first})
    client = project / "child.ts"
    client.write_text(client.read_text().replace("extends A", "extends B"), encoding="utf-8")
    output, code = index_in_process(project)
    assert code == 0, output
    second = ("base.ts", "B.mark", 2)
    assert edges() == ({second}, {child, second})
    (project / "later.ts").write_text(
        "import { Child } from './child';\nexport function later() { return new Child().mark(); }\n", encoding="utf-8"
    )
    output, code = index_in_process(project)
    assert code == 0, output
    assert edges() == ({second}, {child, second})
    assert targets(project, "later.ts", "later", "new Child().mark") == {child, second}


def test_shadowing_and_static_only_members_do_not_leak_inherited_targets(project_factory):
    project = project_factory(
        {
            "base.ts": """export class Parent {
  static onlyStatic() {}
  mark() {}
}
""",
            "client.ts": """import { Parent } from './base';
export class Child extends Parent {}
export class Blocked extends Child { mark = 0; }
export function field() { return new Blocked().mark(); }
export function staticOnly() { return new Child().onlyStatic(); }
export function shadow(Child: any) { return new Child().mark(); }
""",
        }
    )
    assert targets(project, "client.ts", "field", "new Blocked().mark") == {("client.ts", "Blocked", 3)}
    assert targets(project, "client.ts", "staticOnly", "new Child().onlyStatic") == {("client.ts", "Child", 2)}
    assert targets(project, "client.ts", "shadow", "return new Child().mark") == set()


def test_array_field_on_derived_text_node_never_targets_text_slice(project_factory):
    project = project_factory(
        {
            "text.ts": """class Text { slice() {} }
class TextNode extends Text {
  children: Text[] = [];
  replace() { return this.children.slice(1); }
}
""",
        }
    )
    assert targets(project, "text.ts", "TextNode.replace", "this.children.slice") == set()


@pytest.mark.parametrize(
    "case",
    [
        "self",
        "unrelated",
        "subpath",
        "opaque_build",
        "compound_build",
        "missing_dependency",
        "wrong_bundle",
        "nested_package",
        "direct_root",
        "conflicting_conditions",
        "import_only",
        "require_only",
        "shared_conditions",
    ],
)
def test_inherited_member_through_a_self_package_barrel(project_factory, case):
    import json

    manifest = {
        "name": "@scope/state",
        "type": "module",
        "main": "dist/index.cjs",
        "module": "dist/index.js",
        "exports": {"import": "./dist/index.js", "require": "./dist/index.cjs"},
        "scripts": {"prepare": "cm-buildhelper src/index.ts"},
        "devDependencies": {"@codemirror/buildhelper": "^1.0.0"},
    }
    import_path = {"unrelated": "@scope/other", "subpath": "@scope/state/private"}.get(case, "@scope/state")
    if case == "opaque_build":
        manifest["scripts"]["prepare"] = "node scripts/build.mjs"
    if case == "compound_build":
        manifest["scripts"]["prepare"] += " && node rewrite-bundle.mjs"
    if case == "missing_dependency":
        del manifest["devDependencies"]
    if case == "wrong_bundle":
        manifest["exports"] = {"import": "./dist/other.js", "require": "./dist/other.cjs"}
    source_cases = {"direct_root", "conflicting_conditions", "import_only", "require_only", "shared_conditions"}
    if case in source_cases:
        del manifest["scripts"], manifest["devDependencies"]
        entry = "./src/index.ts"
        manifest["exports"] = {
            ".": {
                "direct_root": entry,
                "conflicting_conditions": {"import": entry, "require": "./src/other.ts"},
                "import_only": {"import": entry},
                "require_only": {"require": entry},
                "shared_conditions": {"import": entry, "require": entry},
            }[case]
        }
    files = {
        "package.json": json.dumps(manifest),
        "src/index.ts": 'export { RangeValue, read } from "./rangeset";\n',
        "src/rangeset.ts": "export class RangeValue { range(from: number) { return from; } }\nexport function read() {}\n",
        "src/selection.ts": "export class EditorSelection { static range(from: number) { return from; } }\n",
        "test/ranges.ts": f'import {{ RangeValue }} from "{import_path}";\n'
        "class Value extends RangeValue {}\n"
        "export function mk() { return new Value().range(1); }\n",
    }
    if case in source_cases:
        files["test/common.cjs"] = 'const {read} = require("@scope/state");\nfunction cjsRead() { return read(); }\n'
    if case == "conflicting_conditions":
        files["src/other.ts"] = "export class RangeValue { range(from: number) { return from + 1; } }\n"
    if case == "nested_package":
        files["test/package.json"] = json.dumps({"name": "@scope/independent", "type": "module"})
    project = project_factory(files)
    expected = {("test/ranges.ts", "Value", 2)}
    if case in {"self", "direct_root", "shared_conditions"}:
        expected.add(("src/rangeset.ts", "RangeValue.range", 1))
    if case in source_cases:
        cjs = {("src/rangeset.ts", "read", 2)} if case in {"direct_root", "shared_conditions"} else set()
        assert targets(project, "test/common.cjs", "cjsRead", "return read") == cjs
    assert targets(project, "test/ranges.ts", "mk", "new Value().range") == expected
    if case == "self":
        manifest["exports"] = "./dist/other.js"
        (project / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
        output, code = index_in_process(project)
        assert code == 0, output
        assert targets(project, "test/ranges.ts", "mk", "new Value().range") == {("test/ranges.ts", "Value", 2)}
        manifest["exports"] = {"import": "./dist/index.js", "require": "./dist/index.cjs"}
        (project / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
        output, code = index_in_process(project)
        assert code == 0, output
        assert targets(project, "test/ranges.ts", "mk", "new Value().range") == expected
