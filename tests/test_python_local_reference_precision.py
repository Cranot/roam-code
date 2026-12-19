"""Local values must not become cross-file callback or impacted-test edges."""

from __future__ import annotations

import json

import pytest
from tree_sitter_language_pack import get_parser

from roam.commands.cmd_affected_tests import _gather_affected_tests
from roam.commands.cmd_verify import _gather_and_rank_tests
from roam.db.connection import open_db
from roam.languages.python_lang import PythonExtractor
from tests.conftest import index_in_process, invoke_cli


def test_plain_import_keeps_same_named_functions_and_their_tests_distinct(project_factory, cli_runner):
    root = project_factory(
        {
            "src/shop/first.py": "def label(x): return str(x)\n",
            "src/shop/second.py": "def label(x): return repr(x)\n",
            **{
                f"tests/test_{side}.py": (
                    f"from shop.{side} import (\n    label,\n)\n"
                    f"def test_{side}(): assert label(0) == '0'\n"
                    f"def test_callback_{side}(): assert list(map(label, [0])) == ['0']\n"
                )
                for side in ("first", "second")
            },
            "tests/test_elsewhere.py": (
                "from elsewhere import label\n"
                "def test_external(): return label(0)\n"
                "def test_shadow(label): return label(0)\n"
            ),
        }
    )
    for side in ("first", "second"):
        target = f"src/shop/{side}.py:label"
        result = invoke_cli(cli_runner, ["--json", "impact", target], cwd=root)
        assert result.exit_code == 0, result.output
        callers = json.loads(result.stdout)["direct_dependents"]["call"]
        assert {row["name"] for row in callers} == {f"test_{side}"}
        result = invoke_cli(cli_runner, ["--json", "affected-tests", target], cwd=root)
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["test_files"] == [f"tests/test_{side}.py"]
        assert {row["symbol"] for row in data["tests"] if row["kind"] == "DIRECT"} == {
            f"test_{side}",
            f"test_callback_{side}",
        }


def test_module_qualified_calls_and_callbacks_follow_the_written_import(project_factory, cli_runner, monkeypatch):
    root = project_factory(
        {
            "labels.py": "def render(): return 'one'\n",
            "pkg/labels.py": "def render(): return 'two'\n",
            "decoy.py": "class labels:\n    def render(self): pass\n",
            "tests/test_labels.py": (
                "import labels\n"
                "import pkg.labels as other\n"
                "import unavailable\n"
                "def test_simple(): return labels.render()\n"
                "def test_chain(): return labels.render().strip()\n"
                "def test_callback(): return register(labels.render)\n"
                "def test_other(): return other.render()\n"
                "def test_external(): return unavailable.render()\n"
                "def test_param(labels): return labels.render()\n"
                "def test_assign(obj):\n    labels = obj\n    return labels.render()\n"
                "def test_loop(items): return [labels.render() for labels in items]\n"
                "def test_replaced(obj):\n    labels.render = obj\n    return labels.render()\n"
            ),
        }
    )
    result = invoke_cli(cli_runner, ["--json", "impact", "labels.py:render"], cwd=root)
    assert result.exit_code == 0, result.output
    direct = json.loads(result.stdout)["direct_dependents"]
    assert {row["name"] for row in direct.get("call", [])} == {"test_simple", "test_chain"}
    monkeypatch.chdir(root)
    with open_db(readonly=True) as db:
        rows = db.execute(
            "SELECT s.name, f.path, e.kind, e.line FROM edges e JOIN symbols s ON s.id=e.source_id "
            "JOIN symbols t ON t.id=e.target_id JOIN files f ON t.file_id=f.id WHERE t.name='render'"
        )
        assert sorted(tuple(r) for r in rows) == [
            ("test_callback", "labels.py", "reference", 6),
            ("test_chain", "labels.py", "call", 5),
            ("test_other", "pkg/labels.py", "call", 7),
            ("test_simple", "labels.py", "call", 4),
        ]


def test_lazy_module_getter_follows_only_unambiguous_local_aliases(project_factory, cli_runner):
    root = project_factory(
        {
            "labels.py": "def render(): return 'one'\n",
            "pkg/labels.py": "def render(): return 'two'\n",
            "consumer.py": (
                "def load():\n    import labels\n    return labels\n"
                "def other():\n    import pkg.labels as fmt\n    return fmt\n"
                "def direct():\n    fmt = load()\n    return fmt.render()\n"
                "def chain():\n    fmt = other()\n    return fmt.render().strip()\n"
                "@cache\n"
                "def cached(items):\n    fmt = load()\n    return [fmt.render() for item in items]\n"
                "def parameter(load):\n    fmt = load()\n    return fmt.render()\n"
                "def local(obj):\n    load = obj\n    fmt = load()\n    return fmt.render()\n"
                "def changed(obj):\n    fmt = load()\n    fmt = obj\n    return fmt.render()\n"
                "def patch(obj):\n    fmt = load()\n    fmt.render = obj\n    return fmt.render()\n"
                "def late():\n    fmt.render()\n    fmt = load()\n"
                "def shadow(items):\n    fmt = load()\n    return [fmt.render() for fmt in items]\n"
                "def branch(flag):\n    if flag: fmt = load()\n    return fmt.render()\n"
                "def conditional():\n    if flag: import labels\n    return labels\n"
                "def guarded():\n    fmt = conditional()\n    return fmt.render()\n"
                "async def fetch():\n    import labels\n    return labels\n"
                "def coroutine():\n    fmt = fetch()\n    return fmt.render()\n"
                "@wrap\n"
                "def wrapped():\n    import labels\n    return labels\n"
                "def decorated():\n    fmt = wrapped()\n    return fmt.render()\n"
            ),
            "rebound.py": (
                "def load():\n    import labels\n    return labels\n"
                "load = override\n"
                "def replaced():\n    fmt = load()\n    return fmt.render()\n"
            ),
        }
    )
    for file, names in (("labels.py", {"direct", "cached"}), ("pkg/labels.py", {"chain"})):
        result = invoke_cli(cli_runner, ["--json", "impact", f"{file}:render"], cwd=root)
        assert result.exit_code == 0, result.output
        calls = json.loads(result.stdout)["direct_dependents"].get("call", [])
        assert {(row["file"], row["name"]) for row in calls} == {("consumer.py", name) for name in names}


def test_local_module_imports_obey_scope_order_and_member_writes(project_factory, monkeypatch):
    root = project_factory(
        {
            "base.py": "def render(): return 'one'\n",
            "pkg/labels.py": "def render(): return 'two'\n",
            "consumer.py": (
                "import base as labels\n"
                "def outer(): return labels.render()\n"
                "def local():\n    import pkg.labels as labels\n    return labels.render()\n"
                "def nested(labels):\n"
                "    def inside(items):\n        import base\n        return base.render(), [base.render() for base in items]\n"
                "    return inside\n"
                "def conditional(flag):\n    if flag: import base\n    return base.render()\n"
                "def rebound(obj):\n    import base\n    base.render = obj\n    return base.render()\n"
                "def late():\n    labels.render()\n    import pkg.labels as labels\n"
                "def competing():\n    import base\n    import pkg.labels as base\n    return base.render()\n"
                "def repeated():\n    import base\n    value = base.render()\n    import base\n    return value\n"
                "def repeated_after():\n    import base\n    import base\n    return base.render()\n"
                "def too_early():\n    base.render()\n    import base\n    import base\n"
                "def mixed(flag):\n    if flag: import base\n    base.render()\n    import base\n"
            ),
        }
    )
    monkeypatch.chdir(root)
    with open_db(readonly=True) as db:
        rows = db.execute(
            "SELECT s.qualified_name, f.path FROM edges e JOIN symbols s ON s.id=e.source_id "
            "JOIN symbols t ON t.id=e.target_id JOIN files f ON t.file_id=f.id WHERE t.name='render' AND e.kind='call'"
        )
        assert sorted(tuple(r) for r in rows) == [
            ("local", "pkg/labels.py"),
            ("nested.inside", "base.py"),
            ("outer", "base.py"),
            ("repeated", "base.py"),
            ("repeated_after", "base.py"),
        ]


def test_method_local_import_has_its_own_call_and_import_edges(project_factory, monkeypatch):
    root = project_factory(
        {
            "pkg/one.py": "def parse(): return 1\n",
            "pkg/two.py": "def parse(): return 2\n",
            "tests/test_details.py": (
                "class TestDetails:\n"
                "    def test_one(self):\n        from pkg.one import parse\n        assert parse() == 1\n"
                "    def test_two(self):\n        from pkg.two import parse\n        assert parse() == 2\n"
                "    def test_alias(self):\n        from pkg.two import parse as load\n        assert load() == 2\n"
                "    def test_rebound(self):\n        from pkg.one import parse\n        parse = str\n        parse()\n"
                "    def test_competing(self):\n        from pkg.one import parse\n        from pkg.two import parse\n        parse()\n"
            ),
        }
    )
    monkeypatch.chdir(root)
    with open_db(readonly=True) as db:
        rows = list(
            db.execute(
                "SELECT s.name, e.kind, f.path FROM edges e JOIN symbols s ON s.id=e.source_id "
                "JOIN symbols t ON t.id=e.target_id JOIN files f ON t.file_id=f.id WHERE t.name='parse'"
            )
        )
    for kind in ("import", "call"):
        assert {(r[0], r[2]) for r in rows if r[1] == kind and r[0] in {"test_one", "test_two", "test_alias"}} == {
            ("test_one", "pkg/one.py"),
            ("test_two", "pkg/two.py"),
            ("test_alias", "pkg/two.py"),
        }
    assert not [r for r in rows if r[1] == "call" and r[0] in {"test_rebound", "test_competing"}]


def test_local_import_overrides_an_outer_parameter_but_not_a_comprehension(project_factory, monkeypatch):
    root = project_factory(
        {
            "pkg/one.py": "def parse(): return 1\n",
            "pkg/two.py": "def parse(): return 2\n",
            "app.py": (
                "def outer(parse):\n"
                "    def inner(callbacks):\n"
                "        from pkg.one import parse\n"
                "        result = parse()\n"
                "        return result, [parse() for parse in callbacks]\n"
                "    return inner([])\n"
            ),
        }
    )
    monkeypatch.chdir(root)
    with open_db(readonly=True) as db:
        rows = db.execute(
            "SELECT s.qualified_name, f.path, e.line FROM edges e JOIN symbols s ON s.id=e.source_id "
            "JOIN symbols t ON t.id=e.target_id JOIN files f ON t.file_id=f.id WHERE t.name='parse' AND e.kind='call'"
        )
        assert [tuple(row) for row in rows] == [("outer.inner", "pkg/one.py", 4)]


def test_renamed_import_recovers_caller_without_alias_namesakes(project_factory, cli_runner, monkeypatch):
    root = project_factory(
        {
            "query_api.py": "def legacy_query(client): return client.fetch()\nclass Other:\n    def legacy_query(self): pass\n",
            "decoy.py": "def ask(): pass\n",
            "views.py": (
                "from query_api import legacy_query, legacy_query as ask\n"
                "def summary(client): return legacy_query(client)\n"
                "def invoices(client): return ask(client)\n"
                "def shadow(ask): return ask()\n"
                "def nested(ask):\n    def inner(): return ask()\n    return inner\n"
                "def rebound(fn):\n    ask = fn\n    return ask()\n"
                "def loop(items):\n    for ask in items: ask()\n"
                "def comp(items): return [ask() for ask in items]\n"
                "def local():\n    def ask(): return 42\n    return ask()\n"
            ),
        }
    )
    result = invoke_cli(cli_runner, ["--json", "impact", "query_api.py:legacy_query"], cwd=root)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert {row["name"] for row in data["direct_dependents"]["call"]} == {"summary", "invoices"}
    monkeypatch.chdir(root)
    with open_db(readonly=True) as db:
        rows = db.execute(
            "SELECT s.qualified_name, t.qualified_name FROM edges e JOIN symbols s ON s.id=e.source_id "
            "JOIN symbols t ON t.id=e.target_id WHERE e.kind='call' AND t.name IN ('ask','legacy_query')"
        )
        assert {tuple(row) for row in rows} == {
            ("local", "local.ask"),
            ("summary", "legacy_query"),
            ("invoices", "legacy_query"),
        }


def test_renamed_import_follows_only_unambiguous_reexports(project_factory, monkeypatch):
    root = project_factory(
        {
            "src/shop/__init__.py": "from .core import calculate as charge\n",
            "src/shop/core.py": "async def calculate(): pass\n",
            "src/shop/other.py": "class Replacement: pass\n",
            "src/shop/consumer.py": "from . import charge as run\ndef pay(): return run()\n",
            "unrelated.py": "def charge(): pass\ndef run(): pass\ndef calculate(): pass\n",
            "external.py": "from missing import charge as run\ndef unknown(): return run()\n",
            "ambiguous.py": "from shop import charge as run\nrun = None\ndef changed(): return run()\n",
        }
    )
    monkeypatch.chdir(root)

    def targets():
        with open_db(readonly=True) as db:
            return [
                tuple(row)
                for row in db.execute(
                    "SELECT s.name, f.path, t.qualified_name FROM edges e JOIN symbols s ON s.id=e.source_id "
                    "JOIN symbols t ON t.id=e.target_id JOIN files f ON f.id=t.file_id "
                    "WHERE e.kind='call' AND s.name IN ('pay','unknown','changed')"
                )
            ]

    assert targets() == [("pay", "src/shop/core.py", "calculate")]
    barrel = root / "src/shop/__init__.py"
    barrel.write_text("from .other import Replacement as charge\n", encoding="utf-8")
    output, status = index_in_process(root)
    assert status == 0, output
    assert targets() == [("pay", "src/shop/other.py", "Replacement")]
    barrel.write_text("from .other import Replacement as charge\ncharge = None\n", encoding="utf-8")
    output, status = index_in_process(root)
    assert status == 0, output
    assert targets() == []


_DJANGO_LAUNCHER = (
    "import os, sys\n"
    "from django.core.management import execute_from_command_line\n"
    "if __name__ == '__main__':\n"
    "    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'shop.settings')\n"
    "    execute_from_command_line(sys.argv)\n"
)


def test_nested_django_aliases_follow_only_the_enclosing_project(project_factory, cli_runner, monkeypatch):
    files = {"outside.py": "from store import buy as order\ndef outside(): return order()\n"}
    for folder in ("server", "tools/example", "unrelated"):
        files.update(
            {
                f"{folder}/manage.py": _DJANGO_LAUNCHER if folder != "unrelated" else f"'''{_DJANGO_LAUNCHER}'''\n",
                f"{folder}/store/__init__.py": "from .rules import validate as buy\n",
                f"{folder}/store/rules.py": "def validate(): pass\n",
                f"{folder}/orders.py": "from store import buy as order\ndef save(): return order()\n",
            }
        )
    root = project_factory(files)
    monkeypatch.chdir(root)

    def pairs():
        with open_db(readonly=True) as db:
            return {
                tuple(row)
                for row in db.execute(
                    "SELECT a.path,b.path FROM edges e JOIN symbols s ON s.id=e.source_id "
                    "JOIN symbols t ON t.id=e.target_id JOIN files a ON a.id=s.file_id JOIN files b ON b.id=t.file_id "
                    "WHERE e.kind='call' AND t.name='validate'"
                )
            }

    server = ("server/orders.py", "server/store/rules.py")
    example = ("tools/example/orders.py", "tools/example/store/rules.py")
    assert pairs() == {server, example}
    result = invoke_cli(cli_runner, ["--json", "impact", "server/store/rules.py:validate"], cwd=root)
    assert result.exit_code == 0, result.output
    assert [row["name"] for row in json.loads(result.stdout)["direct_dependents"]["call"]] == ["save"]
    launcher = root / "server/manage.py"
    for code, expected in [("pass\n", {example}), (_DJANGO_LAUNCHER, {server, example}), (None, {example})]:
        if code is None:
            launcher.unlink()
        else:
            launcher.write_text(code, encoding="utf-8")
        output, status = index_in_process(root)
        assert status == 0, output
        assert pairs() == expected


def test_nested_django_alias_abstains_on_competing_modules(project_factory, monkeypatch):
    root = project_factory(
        {
            "app/manage.py": _DJANGO_LAUNCHER,
            "app/billing.py": "def calculate(): pass\n",
            "billing.py": "def calculate(): pass\n",
            "app/views.py": "from billing import calculate as run\ndef save(): return run()\n",
        }
    )
    monkeypatch.chdir(root)

    def targets():
        with open_db(readonly=True) as db:
            return [
                row[0]
                for row in db.execute(
                    "SELECT f.path FROM edges e JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id "
                    "JOIN files f ON f.id=t.file_id WHERE e.kind='call' AND s.name='save' AND t.name='calculate'"
                )
            ]

    assert targets() == []
    collision = root / "billing.py"
    collision.unlink()
    output, status = index_in_process(root)
    assert status == 0, output
    assert targets() == ["app/billing.py"]
    collision.write_text("def calculate(): pass\n", encoding="utf-8")
    output, status = index_in_process(root)
    assert status == 0, output
    assert targets() == []


@pytest.mark.parametrize("package", ["src", "src/shop"])
def test_relative_imports_stay_with_their_package_across_src_roots(project_factory, monkeypatch, package):
    """Direct and re-exported calls have a known owner even with a second import root."""
    alternate = "shop/" if package == "src/shop" else ""
    absolute = alternate.replace("/", ".") + "rules"
    root = project_factory(
        {
            f"{package}/__init__.py": "",
            f"{package}/rules.py": "def charge(): return 1\n",
            f"{package}/api.py": "from .rules import charge as fee\n",
            f"{package}/views.py": (
                "from .rules import charge\nfrom .api import fee\nfrom .missing import other\n"
                "def direct(): return charge()\ndef via_api(): return fee()\ndef absent(): return other()\n"
            ),
            f"{alternate}rules.py": "def charge(): return 2\n",
            f"{alternate}missing.py": "def other(): return 3\n",
            "external.py": f"from {absolute} import charge\ndef ambiguous(): return charge()\n",
        }
    )
    monkeypatch.chdir(root)
    with open_db(readonly=True) as db:
        calls = [
            tuple(row)
            for row in db.execute(
                "SELECT s.name, f.path, t.name FROM edges e JOIN symbols s ON s.id=e.source_id "
                "JOIN symbols t ON t.id=e.target_id JOIN files f ON f.id=t.file_id "
                "WHERE e.kind='call' AND s.name IN ('direct','via_api','absent','ambiguous') ORDER BY s.name"
            )
        ]
    assert calls == [("direct", f"{package}/rules.py", "charge"), ("via_api", f"{package}/rules.py", "charge")]


def test_django_relative_import_cannot_borrow_a_root_package(project_factory, monkeypatch):
    root = project_factory(
        {
            "server/manage.py": _DJANGO_LAUNCHER,
            "server/store/__init__.py": "from .rules import charge as order\n",
            "server/store/views.py": "from .rules import charge as run\ndef update(): return run()\n",
            "server/views.py": "from store import order as run\ndef save(): return run()\n",
            "store/rules.py": "def charge(): pass\n",
        }
    )
    monkeypatch.chdir(root)
    with open_db(readonly=True) as db:
        assert not db.execute(
            "SELECT 1 FROM edges e JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id "
            "WHERE e.kind='call' AND s.name IN ('save', 'update') AND t.name='charge'"
        ).fetchall()


def test_imported_constructor_identity_and_distinct_caller_names(project_factory, cli_runner):
    root = project_factory(
        {
            "a.py": "class Model: pass\n",
            "b.py": "class Model: pass\n",
            "use.py": (
                "from a import Model as Record\nfrom b import Model\n"
                "class First:\n    def __init__(self): self.data = Record()\n"
                "class Second:\n    def __init__(self): self.data = Record()\n"
                "def chained(): return Record().read()\n"
                "def plain(): return Model()\n"
            ),
        }
    )
    for path, names in [
        ("a.py", {"First.__init__", "Second.__init__", "chained"}),
        ("b.py", {"plain"}),
    ]:
        result = invoke_cli(cli_runner, ["--json", "impact", f"{path}:Model"], cwd=root)
        assert result.exit_code == 0, result.output
        rows = json.loads(result.stdout)["direct_dependents"].get("call", [])
        assert {row["name"] for row in rows} == names


def test_python_receiver_calls_keep_their_lexical_owner(project_factory, cli_runner):
    root = project_factory(
        {
            "api.py": "def build(value=None): pass\ndef prepare(): pass\n",
            "decoy.py": "def build(): pass\ndef ask(): pass\ndef execute(): pass\ndef missing(): pass\n",
            "consumer.py": (
                "from api import build, build as ask, prepare\n"
                "from external import missing\n"
                "def plain(): return build().read()\n"
                "def deep(): return ask(prepare()).read().strip()\n"
                "def factory(): return build()()\n"
                "def field(): return (build()).item.read()\n"
                "def prefix(): return ask()[0].strip()\n"
                "def bound(build): return build()[0].strip()\n"
                "def helper(): return 42\n"
                "def direct(): return helper().read()\n"
                "def shadow(build): return build().read()\n"
                "def closure(ask): return lambda: ask().read()\n"
                "def loop(items): return [build().read() for build in items]\n"
                "def unknown(conn): return conn.execute().fetchone(), missing().read()\n"
                "def local():\n    def build(): return 42\n    return build().read()\n"
                "class Page:\n    def helper(self): pass\n    def load(self): return self.helper().read()\n"
                "    def title(self): return self.helper().split(':')[0].strip()\n"
            ),
        }
    )
    for symbol, callers in [
        ("api.py:build", {"plain", "deep", "factory", "field", "prefix"}),
        ("api.py:prepare", {"deep"}),
        ("consumer.py:helper", {"direct"}),
        ("consumer.py:Page.helper", {"Page.load", "Page.title"}),
        ("consumer.py:local.build", {"local"}),
        ("decoy.py:build", set()),
        ("decoy.py:ask", set()),
        ("decoy.py:execute", set()),
        ("decoy.py:missing", set()),
    ]:
        result = invoke_cli(cli_runner, ["--json", "impact", symbol], cwd=root)
        assert result.exit_code == 0, result.output
        rows = json.loads(result.stdout)["direct_dependents"].get("call", [])
        assert {row["name"] for row in rows} == callers, symbol


def test_module_calls_survive_result_properties_and_unknown_chain_arguments():
    refs = _refs(
        "import labels\n"
        "def use(sink):\n"
        "    check(labels.verify().ok)\n"
        "    check(ok=labels.verify().ok)\n"
        "    sink.wrap(labels.verify()).send()\n"
        "    return (labels.verify() or {}).get('ok')\n"
    )
    calls = [
        (ref["target_name"], ref["line"])
        for ref in refs
        if ref["kind"] == "call" and ref.get("python_import_module") == "labels"
    ]
    assert calls == [("verify", line) for line in range(3, 7)]
    assert not any(ref["target_name"] in {"sink.wrap", "wrap", "ok"} for ref in refs)


def test_python_receiver_calls_traverse_arguments_once_and_keep_line_numbers():
    refs = _refs(
        "from api import build as ask, prepare\n"
        "def use():\n"
        "    return (\n"
        "        ask(prepare()).read().strip()\n"
        "    )\n"
    )
    calls = [(ref["target_name"], ref["line"]) for ref in refs if ref["kind"] == "call"]
    assert calls.count(("build", 4)) == calls.count(("prepare", 4)) == 1
    assert all(name != "ask" for name, _ in calls)


def test_python_subscript_receiver_keeps_the_producer_once():
    refs = _refs(
        "from api import build as ask, prepare\n"
        "def use(): return ask(prepare())[0][1:].strip()\n"
        "def skip(ask): return ask()[0].strip()\n"
    )
    calls = [(ref["target_name"], ref["line"]) for ref in refs if ref["kind"] == "call"]
    assert calls.count(("build", 2)) == calls.count(("prepare", 2)) == 1
    assert ("build", 3) not in calls


def test_python_receiver_operands_preserve_calls_once_with_their_exact_binding():
    refs = _refs(
        "import labels\n"
        "from source import key as pick\n"
        "def build(): return []\n"
        "def choose(items):\n"
        "    build()[pick():labels.end()].clear()\n"
        "    items[labels.offset(pick()), pick()].append(0)\n"
        "    return {'label': pick(), 'fallback': labels.text() + '!'}.get('label')\n"
        "def text(): return ('%s' % (pick(),)).encode()\n"
    )
    targets = sorted(
        (r["line"], r["python_import_module"], r["target_name"])
        for r in refs
        if r["kind"] == "call" and "python_import_module" in r
    )
    assert targets == [
        (5, "", "build"),
        (5, "labels", "end"),
        (5, "source", "key"),
        (6, "labels", "offset"),
        (6, "source", "key"),
        (6, "source", "key"),
        (7, "labels", "text"),
        (7, "source", "key"),
        (8, "source", "key"),
    ]


def test_python_receiver_preserves_existing_callable_fallback_and_its_arguments():
    refs = _refs(
        "from api import parse\n"
        "def read(f, text): return (f or (lambda x: len(parse(x)[0])))(text)\n"
        "def shadow(f, text): return (f or (lambda parse: parse(text)))(text)\n"
    )
    assert [(r["source_name"], r["line"]) for r in refs if r.get("python_import_module") == "api"] == [("read", 2)]


def test_python_receiver_indices_and_dict_values_are_not_global_method_guesses(project_factory, cli_runner):
    root = project_factory(
        {
            "api.py": "def key(row): return row\n",
            "decoy.py": "def key(row): return 0\ndef choose(): return 1\n",
            "caller.py": (
                "from api import key\n"
                "def add(rows, row): rows[key(row)].append(row)\n"
                "def table(row): return {'x': key(row)}.get('x')\n"
                "def shadow(rows, row, key): rows[key(row)].append(row)\n"
                "def comp(row, keys): return [{1: key(row)}.get(1) for key in keys]\n"
                "def unknown(rows): rows[choose()].append(0)\n"
                "def foreign(rows, row, service): rows[service.key(row)].append(row)\n"
            ),
        }
    )
    for symbol, callers in (("api.py:key", {"add", "table"}), ("decoy.py:key", set()), ("decoy.py:choose", set())):
        result = invoke_cli(cli_runner, ["--json", "impact", symbol], cwd=root)
        assert result.exit_code == 0, result.output
        rows = json.loads(result.stdout)["direct_dependents"].get("call", [])
        assert {row["name"] for row in rows} == callers, symbol


def test_python_receiver_calls_do_not_rebind_nested_parameters(project_factory, cli_runner):
    root = project_factory(
        {
            "api.py": "def prepare(): pass\ndef build(value): pass\n",
            "consumer.py": (
                "from api import build, prepare\n"
                "def valid(): return build(prepare()).read()\n"
                "def shadow(prepare): return build(prepare()).read()\n"
                "def nested(prepare): return lambda: build(prepare()).read()\n"
                "def comp(fns): return [build(prepare()).read() for prepare in fns]\n"
                "def reassigned(callback):\n    prepare = callback\n    return build(prepare()).read()\n"
                "def ordinary(prepare): return prepare()\n"
            ),
        }
    )
    result = invoke_cli(cli_runner, ["--json", "impact", "api.py:prepare"], cwd=root)
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)["direct_dependents"].get("call", [])
    assert [row["name"] for row in rows] == ["valid"]


def test_renamed_import_callback_and_shadow_boundaries(project_factory, monkeypatch):
    root = project_factory(
        {
            "api.py": "def charge(*args): pass\n",
            "decoy.py": "def ask(): pass\n",
            "consumer.py": (
                "from api import charge as ask\n"
                "def collect(xs): return [ask(x) for x in xs]\n"
                "def first(xs): return [ask for ask in ask(xs)]\n"
                "def later(xs): return [ask() for ask in xs]\n"
                "def changed(fn):\n    xs = [(ask := fn) for i in [1]]\n    return ask()\n"
                "def header(fn):\n    def nested(h=(ask := fn)): pass\n    return ask()\n"
                "def install(): register(ask)\n"
                "def keyword(rows): return sorted(rows, key=ask)\n"
                "def wrapper():\n    @ask\n    def action(): pass\n    return action\n"
                "def maybe(ask): return ask(inner())\n"
                "def inner(): return 42\n"
            ),
        }
    )
    monkeypatch.chdir(root)
    with open_db(readonly=True) as db:
        rows = db.execute(
            "SELECT s.qualified_name, t.qualified_name, e.kind FROM edges e JOIN symbols s ON s.id=e.source_id "
            "JOIN symbols t ON t.id=e.target_id WHERE e.kind IN ('call','reference') AND t.name IN ('charge','ask','inner')"
        )
        assert {tuple(row) for row in rows} == {
            ("collect", "charge", "call"),
            ("first", "charge", "call"),
            ("wrapper", "charge", "call"),
            ("install", "charge", "reference"),
            ("keyword", "charge", "reference"),
            ("maybe", "inner", "call"),
        }


def test_repeated_plain_import_does_not_drop_the_existing_constructor(project_factory, cli_runner):
    root = project_factory(
        {
            "pkg/__init__.py": "",
            "pkg/args.py": "class Parser: pass\n",
            "pkg/config.py": (
                "from pkg.args import Parser\n"
                "class Config:\n    def build(self):\n        from .args import Parser\n        return Parser()\n"
            ),
        }
    )
    result = invoke_cli(cli_runner, ["--json", "impact", "pkg/args.py:Parser"], cwd=root)
    assert result.exit_code == 0, result.output
    assert [row["name"] for row in json.loads(result.stdout)["direct_dependents"].get("call", [])] == ["Config.build"]


def test_augmented_assignment_keeps_renamed_calls_with_the_right_owner(project_factory, cli_runner):
    root = project_factory(
        {
            "first.py": "def transform(items): return items\n",
            "other.py": "def transform(items): return items\n",
            "collect.py": (
                "from first import transform as convert\nfrom other import transform as alternate\n"
                "def one(items):\n    parts = []\n    parts += convert(items)\n    return parts\n"
                "def two(items):\n    parts = []\n    parts += alternate(items)\n    return parts\n"
                "def shadow(convert):\n    parts = []\n    parts += convert()\n    return parts\n"
            ),
        }
    )
    for path, expected in [("first.py", "one"), ("other.py", "two")]:
        result = invoke_cli(cli_runner, ["--json", "impact", f"{path}:transform"], cwd=root)
        assert result.exit_code == 0, result.output
        rows = json.loads(result.stdout)["direct_dependents"].get("call", [])
        assert [row["name"] for row in rows] == [expected]


def test_reference_definition_change_does_not_reuse_v2_metric_baselines():
    from roam.commands.metrics_history import SNAPSHOT_METRICS_VERSION, is_current_metrics_version

    assert SNAPSHOT_METRICS_VERSION >= 3
    assert not is_current_metrics_version({"metrics_version": 2})


def _refs(source_text):
    source = source_text.encode()
    tree = get_parser("python").parse(source)
    assert not tree.root_node.has_error
    extractor = PythonExtractor()
    extractor.extract_symbols(tree, source, "sample.py")
    return extractor.extract_references(tree, source, "sample.py")


@pytest.mark.parametrize(
    "binding",
    [
        "project = {}",
        "project: dict = {}",
        "project: dict",
        "project = other = {}",
        "project, other = ({}, 1)",
        "[project, *other] = [{}, 1]",
        "project += 1",
        "if False:\n        project = {}",
    ],
)
def test_assigned_local_argument_is_not_a_global_reference(binding):
    refs = _refs(f"def project(): pass\ndef consume(value): pass\ndef use():\n    {binding}\n    consume(project)\n")
    assert not [ref for ref in refs if ref["source_name"] == "use" and ref["target_name"] == "project"]
    assert any(ref["source_name"] == "use" and ref["target_name"] == "consume" for ref in refs)


def test_local_callback_alias_keeps_the_real_definition_reference():
    refs = _refs("def callback(): pass\ndef use():\n    alias = callback\n    register(alias)\n")
    assert any(ref["target_name"] == "callback" and ref["source_name"] == "use" for ref in refs)
    assert not any(ref["target_name"] == "alias" for ref in refs)


def test_comprehension_callback_value_binds_after_first_iterable():
    refs = _refs(
        "def project(): pass\n"
        "def use(items):\n"
        "    a = [register(project) for project in items]\n"
        "    b = [register(project) for item in items]\n"
        "    c = [register(project) for project in load(project)]\n"
    )
    assert [ref["line"] for ref in refs if ref["target_name"] == "project"] == [4, 5]


@pytest.mark.parametrize(
    "body",
    [
        "global project\n    project = {}\n    register(project)",
        "def nested():\n        project = {}\n    register(project)",
        "class Nested:\n        project = {}\n    register(project)",
        "register(project)",
    ],
)
def test_global_and_unshadowed_callbacks_remain_references(body):
    refs = _refs(f"def project(): pass\ndef use():\n    {body}\n")
    assert any(ref["target_name"] == "project" and ref["source_name"] == "use" for ref in refs)


def test_enclosing_assignment_shadows_global_in_closure():
    refs = _refs("def project(): pass\ndef outer():\n    project = {}\n    def inner():\n        register(project)\n")
    assert not any(ref["target_name"] == "project" for ref in refs)


def test_inner_global_declaration_does_not_bind_to_outer_local():
    refs = _refs(
        "def project(): pass\ndef outer(project):\n    def inner():\n        global project\n        register(project)\n"
    )
    assert any(ref["target_name"] == "project" and ref["source_name"] == "outer.inner" for ref in refs)


def test_parameter_default_runs_in_the_enclosing_scope():
    refs = _refs("def project(): pass\ndef use(project=register(project)):\n    register(project)\n")
    project_refs = [ref for ref in refs if ref["target_name"] == "project"]
    assert len(project_refs) == 1
    assert project_refs[0]["line"] == 2


@pytest.mark.parametrize(
    "parameter", ["project", "project: dict", "project=None", "project: dict=None", "*project", "**project"]
)
def test_parameter_forms_remain_local(parameter):
    refs = _refs(f"def project(): pass\ndef use({parameter}):\n    register(project)\n")
    assert not any(ref["target_name"] == "project" for ref in refs)


@pytest.mark.parametrize("target", ["obj.project", "obj[project]"])
def test_attribute_and_subscript_mutation_do_not_bind_a_local(target):
    refs = _refs(f"def project(): pass\ndef use():\n    {target} = 1\n    register(project)\n")
    assert any(ref["target_name"] == "project" for ref in refs)


def test_nonlocal_assignment_preserves_enclosing_binding():
    refs = _refs(
        "def project(): pass\ndef outer():\n    project = {}\n    def inner():\n        nonlocal project\n        project = {}\n        register(project)\n"
    )
    assert not any(ref["target_name"] == "project" for ref in refs)


def test_alias_chain_retains_callback_without_resolving_local_aliases_globally():
    refs = _refs("def callback(): pass\ndef use():\n    first = callback\n    second = first\n    register(second)\n")
    assert [ref["target_name"] for ref in refs] == ["callback", "register"]


def test_binding_scan_is_cached_per_function_and_reset_per_extraction(monkeypatch):
    extractor = PythonExtractor()
    scans = []
    original = extractor._binding_target_names

    def track(node, source):
        if node is not None and node.type == "identifier":
            scans.append(source[node.start_byte : node.end_byte])
        return original(node, source)

    monkeypatch.setattr(extractor, "_binding_target_names", track)
    source = ("def use():\n    project = {}\n" + "    register(project)\n" * 100).encode()
    tree = get_parser("python").parse(source)
    for _ in range(2):
        refs = extractor.extract_references(tree, source, "sample.py")
        assert not any(ref["target_name"] == "project" for ref in refs)
    # One body scan for 100 references, but no stale cache across generations.
    assert scans == [b"project", b"project"]


def test_python_reference_decisions_share_scope_walk_and_skip_leaves(monkeypatch):
    extractor = PythonExtractor()
    walked = []
    visited = []
    scopes = extractor._containing_value_scopes
    visit = extractor._walk_refs

    def track(node, **kwargs):
        walked.append(node.start_byte)
        return scopes(node, **kwargs)

    def visit_children(node, *args, **kwargs):
        if node.child_count == 0:
            visited.append(node.type)
        return visit(node, *args, **kwargs)

    monkeypatch.setattr(extractor, "_containing_value_scopes", track)
    monkeypatch.setattr(extractor, "_walk_refs", visit_children)
    src = b"""def outer(items):
    def callback(): pass
    def inner(fn=callback()):
        try:
            return [register(callback, item) for item in items]
        except ValueError as callback:
            register(callback)
"""
    tree = get_parser("python").parse(src)
    assert not tree.root_node.has_error
    refs = extractor.extract_references(tree, src, "sample.py")
    # Default arguments see the outer definition. The exception alias shadows it.
    assert [(r["line"], r.get("local_target_line")) for r in refs if r["target_name"] == "callback"] == [
        (3, 2),
        (5, 2),
    ]
    assert [r["line"] for r in refs if r["target_name"] == "register"] == [5, 7]
    assert not any(r["target_name"] == "item" for r in refs)
    assert len(walked) == len(set(walked)) > 0
    assert not visited


def test_real_graph_retains_shared_fixture_without_local_value_fanout(project_factory, monkeypatch):
    project = project_factory(
        {
            "pytest.ini": "[pytest]\n",
            "tests/__init__.py": "",
            "tests/test_provider.py": "import pytest\n@pytest.fixture\ndef project():\n    return {}\ndef test_own(project):\n    assert project == {}\n",
            "tests/test_shared.py": "from tests.test_provider import project\ndef test_shared(project):\n    assert project == {}\n",
            "tests/test_unrelated.py": "def test_unrelated():\n    project = {}\n    assert isinstance(project, dict)\n",
        }
    )
    monkeypatch.chdir(project)
    with open_db(readonly=True) as conn:
        ids = {
            row[0]
            for row in conn.execute(
                "SELECT s.id FROM symbols s JOIN files f ON f.id=s.file_id WHERE f.path='tests/test_provider.py'"
            )
        }
        entries = _gather_affected_tests(conn, ids, [])
        ordered, unavailable = _gather_and_rank_tests(conn, ids, [], ["tests/test_provider.py"], project)
    assert unavailable is None
    assert set(ordered) == {"tests/test_provider.py", "tests/test_shared.py"}, entries


def test_public_verify_runs_the_narrowed_real_test_set(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {
            "pytest.ini": "[pytest]\n",
            "test_provider.py": "def project():\n    return {}\ndef test_own():\n    assert project() == {}\n",
            "test_unrelated.py": "def test_unrelated():\n    project = {}\n    assert isinstance(project, dict)\n    raise AssertionError('unrelated test must not be selected by a local name')\n",
        }
    )
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTEST_ADDOPTS", "")
    result = invoke_cli(cli_runner, ["verify", "--checks", "tests", "test_provider.py"], cwd=project, json_mode=True)
    envelope = json.loads(result.stdout)
    assert result.exit_code == 0, envelope
    tests = envelope["categories"]["tests"]
    assert tests["tests_total_impacted"] == tests["tests_targeted"] == 1
    assert tests["test_execution"]["passed"] == 1
    assert envelope["summary"]["verification_complete"] is True


@pytest.mark.parametrize("handler", ["except", "except*"])
def test_exception_aliases_do_not_become_unrelated_consumers(handler):
    refs = _refs(
        "def callback(): pass\n"
        "def normal():\n"
        "    register(callback)\n"
        "try: run()\n"
        f"{handler} Failure as callback:\n"
        "    register(callback)\n"
        "    raise Wrapped() from callback\n"
        "def handle():\n"
        "    try: run()\n"
        f"    {handler} (Failure, Timeout) as callback:\n"
        "        def nested():\n"
        "            report(callback)\n"
        "        raise callback\n"
        "def reroute(callback):\n"
        "    raise Wrapped() from callback\n"
        "def plain():\n"
        "    raise Failure\n"
        "def chain():\n"
        "    raise Wrapped() from build_error()\n"
        "def iterate(items):\n"
        "    for callback in items: raise callback\n"
    )
    assert [(r["kind"], r["line"]) for r in refs if r["target_name"] == "callback"] == [("reference", 3)]
    assert {(r["kind"], r["line"]) for r in refs if r["target_name"] == "Failure"} == {
        ("type_ref", 5),
        ("type_ref", 10),
        ("call", 17),
    }
    assert {r["line"] for r in refs if r["target_name"] == "Wrapped" and r["kind"] == "call"} == {7, 15, 19}
    assert [r["line"] for r in refs if r["target_name"] == "build_error"] == [19]


class TestPythonValueOwnership:
    def test_builtin_names_local_values_and_real_method_callers(self, project_factory, cli_runner, monkeypatch):
        root = project_factory(
            {
                "core.py": """from dataclasses import dataclass
@dataclass
class Registry:
    type: str
    conn: int
    fn: object
    def all(self):
        return []
    def own(self):
        return self.all()

REGISTRY = Registry('x', 1, None)
def snapshot():
    return REGISTRY.all()
""",
                "facade.py": "from core import REGISTRY as service\n",
                "other.py": """class Registry:
    def all(self): return []
REGISTRY = Registry()
""",
                "tests/test_first.py": """from facade import service as api
def test_first():
    return api.all()
""",
                "tests/test_unrelated.py": """from other import REGISTRY
def test_other():
    return REGISTRY.all()
def test_builtin(items, fn):
    return all(items), type(items), fn(items)
def test_connection():
    with get_db() as conn:
        return inspect(conn)
""",
                "consumer.py": """from core import REGISTRY
def direct():
    return REGISTRY.all()
def shadow(REGISTRY):
    return REGISTRY.all()
def assigned():
    REGISTRY = obtain()
    return REGISTRY.all()
def local():
    from core import REGISTRY as reg
    return reg.all()
def guarded():
    try:
        from core import REGISTRY as reg
    except ImportError:
        return None
    return reg.all()
def conditional(enabled):
    if enabled:
        from core import REGISTRY as reg
    return reg.all()
def mutated():
    REGISTRY.all = external
    return REGISTRY.all()
""",
            }
        )
        monkeypatch.chdir(root)
        with open_db(readonly=True) as db:
            hits = {
                tuple(r)
                for r in db.execute(
                    """SELECT s.qualified_name, t.qualified_name FROM edges e
                   JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id
                   JOIN files f ON f.id=t.file_id WHERE f.path='core.py'
                   AND e.kind IN ('call','reference') AND t.qualified_name LIKE 'Registry.%'"""
                )
            }
        callers = {"Registry.own", "snapshot", "test_first", "direct", "local", "guarded"}
        assert hits == {(name, "Registry.all") for name in callers}
        target = "core.py:Registry.all"
        impact = json.loads(invoke_cli(cli_runner, ["--json", "impact", target], cwd=root).stdout)
        assert {r["name"] for r in impact["direct_dependents"]["call"]} == callers
        tests = json.loads(invoke_cli(cli_runner, ["--json", "affected-tests", target], cwd=root).stdout)
        assert {r["symbol"] for r in tests["tests"] if r["kind"] == "DIRECT"} == {"test_first"}

    def test_with_walrus_and_returned_functions_keep_lexical_identity(self):
        refs = _refs("""def conn(): return 1
def key(): return 2
def helper(): return 3
def returned(): return helper
def shadow(helper): return helper
def nested(items):
    with open_db() as (conn, other):
        inspect(conn)
    if (key := read()):
        inspect(key)
    inspect([i for i in items if (helper := check(i))])
    inspect(helper)
    return conn
def alias():
    with open_db() as holder.conn:
        inspect(conn)
def supplied(conn):
    return conn()
def local():
    def conn(): return 3
    return conn()
""")
        uses = [
            (r["source_name"], r["kind"], r["target_name"])
            for r in refs
            if r["target_name"] in {"conn", "key", "helper"}
        ]
        assert uses == [("returned", "reference", "helper"), ("alias", "reference", "conn"), ("local", "call", "conn")]

    def test_comprehensions_and_branch_imports_have_real_receivers(self, project_factory, monkeypatch):
        root = project_factory(
            {
                "core.py": """class Catalog:
    def all(self): return []
    def first(self): return [x for x in self.all()]
    def more(self, xs): return [self.all() for x in xs]
    def bound(self, xs): return [self.all() for self in xs]
    def iterable(self): return [self for self in self.all()]
    def later(self, xs): return [y for self in xs for y in self.all()]
SERVICE = Catalog()
def version(): pass
def get_extractor(): pass
""",
                "clients.py": """def recover(flag):
    if flag:
        from core import SERVICE as chosen
        return chosen.all()
def find():
    try:
        from core import get_extractor as load
        return load
    except ImportError:
        return None
def unrelated(flag):
    if flag:
        from importlib.metadata import version
        return version('example')
def unproven(flag):
    if flag:
        from core import version
    return version()
def production():
    from core import version
    return version()
def shadowed(version):
    return version()
def bad_fallback():
    try:
        from core import SERVICE
    except ImportError:
        pass
    return SERVICE.all()
""",
            }
        )
        monkeypatch.chdir(root)
        with open_db(readonly=True) as db:
            hits = {
                tuple(r)
                for r in db.execute(
                    """SELECT s.qualified_name,e.kind,t.qualified_name FROM edges e
                   JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id
                   WHERE e.kind IN ('call','reference') AND t.qualified_name IN
                   ('Catalog.all','version','get_extractor')"""
                )
            }
        assert hits == {
            ("Catalog.first", "call", "Catalog.all"),
            ("Catalog.more", "call", "Catalog.all"),
            ("Catalog.iterable", "call", "Catalog.all"),
            ("recover", "call", "Catalog.all"),
            ("find", "reference", "get_extractor"),
            ("production", "call", "version"),
        }

    def test_repeated_lazy_imports_and_guarded_imports_in_with(self, project_factory, monkeypatch):
        root = project_factory(
            {
                "core.py": """def inspect_row(): pass
class Registry:
    def lookup(self): pass
REGISTRY = Registry()
class Redirect:
    @staticmethod
    def __new__(cls): return Registry()
    def lookup(self): pass
PROXY = Redirect()
""",
                "other.py": "def inspect_row(): pass\n",
                "client.py": """from core import PROXY
def repeated(flag):
    if flag:
        from core import inspect_row as inspect, REGISTRY
        inspect()
        return REGISTRY.lookup()
    from core import inspect_row as inspect, REGISTRY
    inspect()
    return REGISTRY.lookup()
def nested(ctx):
    with ctx:
        try:
            from core import inspect_row
        except ImportError:
            return
        return inspect_row()
def outside(flag):
    if flag:
        try:
            from core import inspect_row
        except ImportError:
            return
    return inspect_row()
def conflicting(flag):
    if flag:
        from other import inspect_row
    else:
        from core import inspect_row
    return inspect_row()
def same_block():
    from core import inspect_row
    from other import inspect_row
    return inspect_row()
def proxy():
    return PROXY.lookup()
""",
            }
        )
        monkeypatch.chdir(root)
        with open_db(readonly=True) as db:
            hits = {
                tuple(row)
                for row in db.execute(
                    """SELECT s.name, t.qualified_name FROM edges e
                       JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id
                       WHERE e.kind = 'call' AND t.name IN ('inspect_row','lookup')"""
                )
            }
        assert hits == {("repeated", "inspect_row"), ("repeated", "Registry.lookup"), ("nested", "inspect_row")}

    def test_explicit_imports_keep_their_own_values(self, project_factory, monkeypatch):
        root = project_factory(
            {
                "alpha.py": "LIMIT = 1\nrun_query = None\n",
                "policy.py": """from functools import partial
LIMIT: int = 5
run_query = partial(print, 'query')
if enabled:
    MAYBE = 1
CHOICE = 1
CHOICE = 2
""",
                "client.py": """from policy import LIMIT
def local():
    from policy import LIMIT, run_query
    run_query(LIMIT)
def global_value():
    print(LIMIT)
def unsure():
    from policy import MAYBE, CHOICE
    print(MAYBE, CHOICE)
def external():
    from unavailable import LIMIT
    print(LIMIT)
""",
            }
        )
        monkeypatch.chdir(root)
        with open_db(readonly=True) as db:
            hits = {
                tuple(row)
                for row in db.execute(
                    """SELECT s.name, e.kind, f.path, t.name FROM edges e
                       JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id
                       JOIN files f ON f.id=t.file_id
                       WHERE e.kind IN ('call','reference','import')
                       AND s.name IN ('local', 'global_value', 'unsure', 'external')
                       AND t.name IN ('LIMIT', 'run_query', 'MAYBE', 'CHOICE')"""
                )
            }
        assert hits == {
            ("local", "reference", "policy.py", "LIMIT"),
            ("local", "import", "policy.py", "LIMIT"),
            ("local", "import", "policy.py", "run_query"),
            ("local", "call", "policy.py", "run_query"),
            ("global_value", "reference", "policy.py", "LIMIT"),
        }

    def test_exact_value_selector_keeps_module_and_excludes_class(self, project_factory, cli_runner):
        root = project_factory(
            {
                "alpha.py": "LIMIT = 1\nrun_query = None\n",
                "policy.py": "from functools import partial\nLIMIT: int = 5\nrun_query = partial(print, 'query')\n",
                "nested.py": "class Example:\n    LIMIT = 7\n",
                "client.py": "def check():\n    from policy import LIMIT, run_query\n    run_query(LIMIT)\n",
            }
        )
        for name, kind in (("LIMIT", "reference"), ("run_query", "call")):
            result = invoke_cli(cli_runner, ["uses", f"policy.py:{name}"], cwd=root, json_mode=True)
            assert result.exit_code == 0, result.output
            found = json.loads(result.stdout)
            assert [r["name"] for r in found["consumers"][kind]] == ["check"]
            other = invoke_cli(cli_runner, ["uses", f"alpha.py:{name}"], cwd=root, json_mode=True)
            assert other.exit_code == 0, other.output
            assert json.loads(other.stdout)["summary"]["total_consumers"] == 0
        miss = invoke_cli(cli_runner, ["uses", "nested.py:LIMIT"], cwd=root, json_mode=True)
        assert miss.exit_code == 1
        assert json.loads(miss.stdout)["summary"]["resolution"] == "unresolved"

    def test_registry_retargeting_updates_unchanged_callers(self, project_factory, monkeypatch):
        provider = """class A:
    def fetch(self): pass
class B:
    def fetch(self): pass
SERVICE = A()
"""
        root = project_factory(
            {
                "provider.py": provider,
                "jobs.py": "from provider import SERVICE\ndef run(): return SERVICE.fetch()\n",
            }
        )
        monkeypatch.chdir(root)

        def targets():
            with open_db(readonly=True) as db:
                return [
                    r[0]
                    for r in db.execute(
                        """SELECT t.qualified_name FROM edges e JOIN symbols t ON t.id=e.target_id
                       JOIN symbols s ON s.id=e.source_id WHERE s.name='run' AND e.kind='call'"""
                    )
                ]

        assert targets() == ["A.fetch"]
        for code, expected in [
            ("SERVICE = B()\n", ["B.fetch"]),
            ("SERVICE = B()\nSERVICE = A()\n", []),
            ("SERVICE = B()\nSERVICE.fetch = other\n", []),
            ("SERVICE = choose()\n", []),
        ]:
            (root / "provider.py").write_text(provider.split("SERVICE =")[0] + code)
            out, rc = index_in_process(root)
            assert rc == 0, out
            assert targets() == expected

    def test_metric_version_excludes_pre_binding_graphs(self):
        from roam.commands.metrics_history import SNAPSHOT_METRICS_VERSION, is_current_metrics_version

        assert SNAPSHOT_METRICS_VERSION >= 9
        assert not is_current_metrics_version({"metrics_version": 8})
