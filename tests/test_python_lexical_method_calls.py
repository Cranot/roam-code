from __future__ import annotations

import sqlite3
from textwrap import dedent

import pytest

SOURCE = dedent("""\
    class Parameter:
        def cast(self, value):
            return value

        def process(self, value):
            return self.cast(value)

        def handle(self, value):
            return self.process(value)

    def through_constructor(x):
        return Parameter().process(x)

    def shadow_param(Parameter):
        return Parameter().process(42)

    def shadow_import():
        from other import Parameter
        return Parameter().process(42)

    def dynamic(factory):
        return factory().process(42)

    def comprehension(items):
        return [Parameter().process(42) for Parameter in items]

    class Duplicate:
        def process(self, value): return value

    class Duplicate:
        def process(self, value): return value

    class Factory:
        def __new__(cls): return object()
        def process(self, value): return value

    class Intercepted:
        def __getattribute__(self, attr): return object()
        def process(self, value): return value

    @decorator
    class Wrapped:
        def process(self, value): return value

    class Property:
        @property
        def process(self): return lambda x: x

    class Patched:
        def process(self, value): return value

    Patched.process = lambda self, x: x

    class Bound:
        def __init__(self, callback): self.process = callback
        def process(self, value): return value

    def uncertain():
        Duplicate().process(42)
        Factory().process(42)
        Intercepted().process(42)
        Wrapped().process(42)
        Property().process(42)
        Patched().process(42)
        Bound(None).process(42)

    class Option(Parameter):
        def prompt(self):
            return lambda value: self.process(value)

        def process(self, value):
            return super().process(value)

        def inherited(self, value):
            return self.cast(value)

        def shadowed(self, value):
            return (lambda self: self.process(value))(value)

        @staticmethod
        def static(self):
            return self.process(1)

        def rebound(self, other):
            self = other
            return self.process(1)

        def shadowed_super(self, super):
            return super().process(1)

        def foreign(self, other):
            return other.process(1)

    def inherited_constructor():
        return Option().cast(1)

    class Mixed(Option, Parameter):
        def delegate(self):
            return super().process(1)

    class Shadow(Option):
        process = None
        def delegate(self):
            return self.process(1)

    class InstanceShadow(Option):
        def __init__(self, callback):
            self.process = callback
        def delegate(self):
            return self.process(1)
        def base(self):
            return super().process(1)

    class RenamedInstance(Option):
        def __init__(this, callback):
            this.process = callback
        def delegate(self):
            return self.process(1)

    class TupleWrite(Option):
        def __init__(self, callback):
            self.process, self.flag = callback, True
        def delegate(self):
            return self.process(1)

    class Captured(Option):
        def delegate(self, value):
            match value:
                case {"other": self}:
                    return self.process(1)
    """)


@pytest.fixture(scope="module")
def method_edges(tmp_path_factory):
    from tests.conftest import git_init, index_in_process

    project = tmp_path_factory.mktemp("lexical-methods")
    (project / "core.py").write_text(SOURCE)
    (project / "other.py").write_text("class Parameter:\n    def process(self, value): return value\n")
    git_init(project)
    index_in_process(project)
    with sqlite3.connect(project / ".roam/index.db") as conn:
        return {
            (src, dst, path)
            for src, dst, path in conn.execute(
                "SELECT s.qualified_name, t.qualified_name, f.path FROM edges e "
                "JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id "
                "JOIN files f ON f.id=t.file_id WHERE e.kind='call' AND t.kind='method'"
            )
        }


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("Parameter.process", "Parameter.cast"),
        ("through_constructor", "Parameter.process"),
        ("Parameter.handle", "Parameter.process"),
        ("Option.prompt", "Option.process"),
        ("Option.process", "Parameter.process"),
        ("Option.inherited", "Parameter.cast"),
        ("InstanceShadow.base", "Option.process"),
    ],
)
def test_calls_reach_the_lexical_implementation(method_edges, source, target):
    assert {(dst, path) for src, dst, path in method_edges if src == source} == {(target, "core.py")}


def test_ambiguous_dispatch_and_shadowed_receivers_stay_unresolved(method_edges):
    sources = {
        "Option.shadowed",
        "Option.static",
        "Option.rebound",
        "Option.shadowed_super",
        "Option.foreign",
        "Mixed.delegate",
        "Shadow.delegate",
        "InstanceShadow.delegate",
        "RenamedInstance.delegate",
        "TupleWrite.delegate",
        "Captured.delegate",
        "shadow_param",
        "shadow_import",
        "dynamic",
        "comprehension",
        "uncertain",
        "inherited_constructor",
    }
    assert not {edge for edge in method_edges if edge[0] in sources}


@pytest.mark.parametrize("old_version", ["2.0.0", "3.7.0", None])
def test_plain_index_rebuilds_an_old_python_receiver_graph(project_factory, monkeypatch, old_version):
    import json

    from roam.commands.cmd_doctor import _check_index_manifest
    from tests.conftest import index_in_process

    project = project_factory({"core.py": SOURCE})
    monkeypatch.chdir(project)
    with sqlite3.connect(project / ".roam/index.db") as conn:
        versions = json.loads(conn.execute("SELECT component_versions FROM index_manifest").fetchone()[0])
        versions["extractors"]["python"] = old_version
        conn.execute("UPDATE index_manifest SET component_versions=?", (json.dumps(versions),))
        conn.execute("UPDATE symbols SET extractor_version=?", (old_version,))
        conn.execute("DELETE FROM edges WHERE kind='call'")
    assert "`roam index`" in _check_index_manifest()["detail"]
    output, code = index_in_process(project)
    assert code == 0, output
    with sqlite3.connect(project / ".roam/index.db") as conn:
        row = conn.execute(
            "SELECT count(*) FROM edges e JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id "
            "WHERE e.kind='call' AND s.qualified_name='Option.process' AND t.qualified_name='Parameter.process'"
        ).fetchone()
        assert row == (1,)
        calls = conn.execute(
            "SELECT t.qualified_name FROM edges e JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id "
            "WHERE e.kind='call' AND s.qualified_name='through_constructor' ORDER BY t.qualified_name"
        ).fetchall()
        assert calls == [("Parameter",), ("Parameter.process",)]
    assert _check_index_manifest()["passed"]
