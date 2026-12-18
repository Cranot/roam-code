"""Java type-reference and method-reference extraction — Wave 5 (#19, #20).

Covers:
  JA-T1  method reference String::valueOf      → call edge to valueOf
  JA-T2  method reference this::handleRequest  → call edge to handleRequest
  JA-T3  method reference MyClass::new         → call edge to MyClass
  JA-T4  generic field List<User>              → type_ref to User
  JA-T5  generic Map<String, Config>           → type_refs to String and Config
  JA-T6  method return type User getUser()     → type_ref to User
  JA-T7  method param type void process(Request req) → type_ref to Request
  JA-T8  primitive int field                   → no type_ref
  JA-T9  constructor param type                → type_ref
  JA-T10 nested generic List<Map<Key, Val>>    → type_refs to all
  JA-T11 array type User[]                     → type_ref to User
  JA-T12 local variable declaration type       → type_ref
  JA-NR1 plain method call still works        → non-regression
  JA-NR2 import refs still work               → non-regression
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))


def _parse(source_text: str, file_path: str = "Foo.java"):
    from tree_sitter_language_pack import get_parser

    from roam.index.parser import GRAMMAR_ALIASES, detect_language
    from roam.languages.registry import get_extractor

    language = detect_language(file_path)
    assert language is not None, f"could not detect language for {file_path}"
    grammar = GRAMMAR_ALIASES.get(language, language)
    parser = get_parser(grammar)
    source = source_text.encode("utf-8")
    tree = parser.parse(source)
    extractor = get_extractor(language)
    symbols = extractor.extract_symbols(tree, source, file_path)
    references = extractor.extract_references(tree, source, file_path)
    return symbols, references


def _type_ref_targets(refs) -> set[str]:
    return {r["target_name"] for r in refs if r.get("kind") == "type_ref"}


def _call_targets(refs) -> set[str]:
    return {r["target_name"] for r in refs if r.get("kind") == "call"}


@pytest.mark.parametrize("ext", ["java", "cs"])
@pytest.mark.parametrize("separator", [" ", "\n"])
def test_type_owners_preserve_qualified_method_on_a_shared_line(
    project_factory, cli_runner, monkeypatch, ext, separator
):
    from tests.conftest import invoke_cli

    code = (
        "class Payload {}\nclass Packet { Payload item; }\n"
        "class Display { void show(Payload row) {}" + separator + "void use(Packet box) {} }\n"
    )
    project = project_factory({f"Models.{ext}": code})
    monkeypatch.chdir(project)
    result = invoke_cli(cli_runner, ["uses", "Payload", "--type-paths"], cwd=project, json_mode=True)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert not data["summary"].get("partial_success")
    assert {p["steps"][0]["symbol"] for p in data["type_paths"]["paths"]} == {"Display.show", "Packet"}


def test_java_overlapping_method_owners_remain_unresolved(project_factory, cli_runner, monkeypatch):
    from tests.conftest import invoke_cli

    code = "class Payload {}\nclass Display { void show(Payload p) {} void show(int i) {} }\n"
    project = project_factory({"Models.java": code})
    monkeypatch.chdir(project)
    result = invoke_cli(cli_runner, ["uses", "Payload"], cwd=project, json_mode=True)
    assert result.exit_code == 0, result.output
    assert not json.loads(result.stdout)["consumers"].get("type_ref")


def test_csharp_bare_annotations_skip_shadowed_and_foreign_types():
    code = """namespace App;
class Payload {}
class Packet<Payload> { Payload item; }
class Display {
    void show(Payload row, Payload? maybe, Foreign other, int Payload) {}
    void generic<Payload>(Payload ignored) {}
    void local() { Payload value; }
}
"""
    _, refs = _parse(code, "Models.cs")
    assert [(r["source_name"], r["target_name"], r["line"]) for r in refs if r["kind"] == "type_ref"] == [
        ("App.Display.show", "Payload", 5),
        ("App.Display.show", "Payload", 5),
    ]


def test_csharp_bare_annotations_require_unambiguous_non_generic_peers():
    code = """namespace Other { class Foreign {} class Duplicate {} }
namespace App {
    class Duplicate {}
    class Generic<T> {}
    class Peer {}
    class Display {
        Display(Peer row, Foreign unrelated, Duplicate ambiguous, Generic missingTypeArgument) {}
    }
}
"""
    _, refs = _parse(code, "Models.cs")
    assert [
        (r["source_name"], r["target_name"], r.get("local_target_line")) for r in refs if r["kind"] == "type_ref"
    ] == [("App.Display.Display", "Peer", 5)]


# ---------------------------------------------------------------------------
# JA-T1  method reference → call edge (static method)
# ---------------------------------------------------------------------------


def test_java_method_ref_static():
    """String::valueOf must produce a call edge to valueOf."""
    source = """\
class Foo {
    void setup() {
        list.stream().map(String::valueOf);
    }
}
"""
    _, refs = _parse(source)
    assert "valueOf" in _call_targets(refs), f"valueOf missing from {_call_targets(refs)}"


# ---------------------------------------------------------------------------
# JA-T2  method reference → call edge (instance method)
# ---------------------------------------------------------------------------


def test_java_method_ref_instance():
    """this::handleRequest must produce a call edge to handleRequest."""
    source = """\
class Server {
    void register() {
        router.get("/", this::handleRequest);
    }
    void handleRequest() {}
}
"""
    _, refs = _parse(source)
    assert "handleRequest" in _call_targets(refs), f"handleRequest missing from {_call_targets(refs)}"


# ---------------------------------------------------------------------------
# JA-T3  method reference → call edge (constructor ref)
# ---------------------------------------------------------------------------


def test_java_method_ref_constructor():
    """MyClass::new must produce a call edge to MyClass."""
    source = """\
class Factory {
    void build() {
        supplier = MyClass::new;
    }
}
"""
    _, refs = _parse(source)
    assert "MyClass" in _call_targets(refs), f"MyClass missing from {_call_targets(refs)}"


# ---------------------------------------------------------------------------
# JA-T4  generic field List<User> → type_ref to User
# ---------------------------------------------------------------------------


def test_java_generic_field_type_ref():
    """Generic field type argument must produce a type_ref edge."""
    source = """\
import java.util.List;

class Registry {
    private List<User> users;
}
"""
    _, refs = _parse(source)
    assert "User" in _type_ref_targets(refs), f"User missing from {_type_ref_targets(refs)}"


# ---------------------------------------------------------------------------
# JA-T5  generic Map<String, Config> → type_refs to both
# ---------------------------------------------------------------------------


def test_java_generic_map_type_refs():
    """Both type arguments of Map<String, Config> must produce type_ref edges."""
    source = """\
import java.util.Map;

class Cache {
    private Map<String, Config> store;
}
"""
    _, refs = _parse(source)
    targets = _type_ref_targets(refs)
    assert "String" in targets, f"String missing from {targets}"
    assert "Config" in targets, f"Config missing from {targets}"


# ---------------------------------------------------------------------------
# JA-T6  method return type → type_ref
# ---------------------------------------------------------------------------


def test_java_method_return_type_ref():
    """Method return type must produce a type_ref edge."""
    source = """\
class Service {
    User getUser(long id) {
        return null;
    }
}
"""
    _, refs = _parse(source)
    assert "User" in _type_ref_targets(refs), f"User missing from {_type_ref_targets(refs)}"


# ---------------------------------------------------------------------------
# JA-T7  method parameter type → type_ref
# ---------------------------------------------------------------------------


def test_java_method_param_type_ref():
    """Method parameter type must produce a type_ref edge."""
    source = """\
class Handler {
    void process(Request req) {}
}
"""
    _, refs = _parse(source)
    assert "Request" in _type_ref_targets(refs), f"Request missing from {_type_ref_targets(refs)}"


# ---------------------------------------------------------------------------
# JA-T8  primitive int field → no type_ref
# ---------------------------------------------------------------------------


def test_java_primitive_not_emitted():
    """Primitive Java types must not produce type_ref edges."""
    source = """\
class Counter {
    private int count;
    private boolean active;
    private double score;
    private long timestamp;

    void reset(int value) {}
    int getCount() { return count; }
}
"""
    _, refs = _parse(source)
    targets = _type_ref_targets(refs)
    primitives = {"int", "boolean", "double", "long", "float", "short", "byte", "char", "void"}
    overlap = targets & primitives
    assert not overlap, f"primitive types leaked into type_refs: {overlap}"


# ---------------------------------------------------------------------------
# JA-T9  constructor parameter type → type_ref
# ---------------------------------------------------------------------------


def test_java_constructor_param_type_ref():
    """Constructor parameter type must produce a type_ref edge."""
    source = """\
class Service {
    Service(Repository repo, Config config) {}
}
"""
    _, refs = _parse(source)
    targets = _type_ref_targets(refs)
    assert "Repository" in targets, f"Repository missing from {targets}"
    assert "Config" in targets, f"Config missing from {targets}"


# ---------------------------------------------------------------------------
# JA-T10  nested generic List<Map<Key, Val>> → type_refs for all
# ---------------------------------------------------------------------------


def test_java_nested_generic_type_refs():
    """Nested generic type arguments must all produce type_ref edges."""
    source = """\
import java.util.List;
import java.util.Map;

class Store {
    List<Map<Key, Value>> index;
}
"""
    _, refs = _parse(source)
    targets = _type_ref_targets(refs)
    assert "Key" in targets, f"Key missing from {targets}"
    assert "Value" in targets, f"Value missing from {targets}"


# ---------------------------------------------------------------------------
# JA-T11  array type User[] → type_ref to User
# ---------------------------------------------------------------------------


def test_java_array_type_ref():
    """Array element type must produce a type_ref edge."""
    source = """\
class Team {
    User[] members;
}
"""
    _, refs = _parse(source)
    assert "User" in _type_ref_targets(refs), f"User missing from {_type_ref_targets(refs)}"


# ---------------------------------------------------------------------------
# JA-T12  local variable declaration type → type_ref
# ---------------------------------------------------------------------------


def test_java_local_variable_type_ref():
    """Local variable declaration type must produce a type_ref edge."""
    source = """\
class Processor {
    void run() {
        Config cfg = new Config();
    }
}
"""
    _, refs = _parse(source)
    # Config should appear as type_ref (from declaration) and call (from new Config())
    assert "Config" in _type_ref_targets(refs), f"Config missing from {_type_ref_targets(refs)}"


# ---------------------------------------------------------------------------
# JA-NR1  plain method call still works → non-regression
# ---------------------------------------------------------------------------


def test_java_plain_method_call_unaffected():
    """Adding type/method-ref emission must not break plain method call extraction."""
    source = """\
class App {
    void run() {
        service.start();
        logger.log("hello");
    }
}
"""
    _, refs = _parse(source)
    calls = _call_targets(refs)
    assert "service.start" in calls or "start" in calls, f"start missing from {calls}"


# ---------------------------------------------------------------------------
# JA-NR2  import refs still work → non-regression
# ---------------------------------------------------------------------------


def test_java_import_refs_unaffected():
    """Import references must still work alongside type_refs."""
    source = """\
import java.util.List;
import com.example.Config;

class App {}
"""
    _, refs = _parse(source)
    import_targets = {r["target_name"] for r in refs if r.get("kind") == "import"}
    assert "List" in import_targets, f"List import missing from {import_targets}"


# ---------------------------------------------------------------------------
# Generic coverage beyond the named cases: every declaration position and the
# remaining method-reference shapes.
# ---------------------------------------------------------------------------


def test_java_other_declaration_positions_emit_type_refs():
    source = """\
class A<T extends Base> {
    <U extends Bar> void m(Qux... rest) throws Err {
        for (Item i : items) {}
        try (Res r = open()) {} catch (E1 | E2 e) {}
        Object o = (Cast) y;
        if (o instanceof Typ t) {}
        java.util.List<pkg.Inner> q;
        int n;
    }
}
"""
    _, refs = _parse(source)
    targets = _type_ref_targets(refs)
    expected = {"Base", "Bar", "Qux", "Err", "Item", "Res", "E1", "E2", "Object", "Cast", "Typ", "List", "Inner"}
    assert expected <= targets, f"missing {expected - targets}"
    # declared type parameters and package qualifiers are not references
    assert not {"T", "U", "java", "util", "pkg", "int"} & targets


def test_java_inheritance_not_duplicated_as_type_ref():
    _, refs = _parse("class A extends Base implements Face {}\n")
    assert not _type_ref_targets(refs) & {"Base", "Face"}


def test_java_method_ref_shapes():
    source = """\
class A {
    void f() {
        g(Z[]::new);
        h(super::go);
        k(a.b.C::run);
        m(make()::use);
    }
}
"""
    _, refs = _parse(source)
    calls = _call_targets(refs)
    assert {"Z", "go", "run", "use", "make"} <= calls, calls
    assert "Z" in _type_ref_targets(refs)


def test_chain_extracts_receiver_and_argument_calls_once_at_own_lines():
    _, refs = _parse(
        "class Example {\n"
        "  void install() {\n"
        "    engine.plugins(makeConfig())\n"
        "          .register(new Adapter());\n"
        "    new Service().start();\n"
        "  }\n"
        "}\n"
    )
    calls = [r for r in refs if r["kind"] == "call"]
    assert sorted((r["target_name"], r["line"]) for r in calls) == sorted(
        [
            ("engine.plugins", 3),
            ("makeConfig", 3),
            ("engine.plugins(makeConfig()).register", 4),
            ("Adapter", 4),
            ("Service", 5),
            ("new Service().start", 5),
        ]
    )
    assert {r["source_name"] for r in calls} == {"Example.install"}


def test_chain_preserves_ordinary_receiver_and_argument():
    _, refs = _parse("class Example { void send() { sink.write(build().value()); } }")
    assert sorted(r["target_name"] for r in refs if r["kind"] == "call") == ["build", "build().value", "sink.write"]


def test_java_direct_same_class_factory_qualifies_the_returned_method():
    source = """class Stage {
        static Stage create() { return new Stage(); }
        void render() { create().draw(); }
        void draw() {}
    }"""
    _, refs = _parse(source)
    assert sorted(r["target_name"] for r in refs if r["source_name"] == "Stage.render" and r["kind"] == "call") == [
        "Stage.draw",
        "create",
    ]


def test_java_chain_retains_uncertain_foreign_or_overloaded_receivers():
    for factory in (
        "static Other create() { return null; }",
        "static Stage create() { return null; } static Stage create(int i) { return null; }",
        "static <Stage> Stage create() { return null; }",
        "static Stage[] create() { return null; }",
        "static Stage create() { return null; } void draw(String s) {}",
    ):
        _, refs = _parse("class Stage { " + factory + " void render() { create().draw(); } void draw() {} }")
        assert "create().draw" in _call_targets(refs)
        assert "Stage.draw" not in _call_targets(refs)
