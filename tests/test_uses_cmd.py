"""Tests for roam uses -- show all consumers of a symbol."""

from __future__ import annotations

import json

import pytest

from tests.conftest import (
    assert_json_envelope,
    git_init,
    index_in_process,
    invoke_cli,
    parse_json_output,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def uses_project(tmp_path):
    """Python project designed to exercise the ``uses`` command.

    Layout:
        base.py      -- BaseProcessor (class + process method), validate() utility
        worker.py    -- Worker(BaseProcessor) that calls validate() and defines run()
        manager.py   -- Manager that calls Worker.run() and validate()
        isolated.py  -- standalone() with no callers and no callees
    """
    proj = tmp_path / "uses_proj"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")

    (proj / "base.py").write_text(
        "class BaseProcessor:\n"
        "    def process(self, data):\n"
        "        return data\n"
        "\n"
        "\n"
        "def validate(data):\n"
        "    if data is None:\n"
        "        raise ValueError('empty')\n"
        "    return True\n"
    )

    (proj / "worker.py").write_text(
        "from base import BaseProcessor, validate\n"
        "\n"
        "\n"
        "class Worker(BaseProcessor):\n"
        "    def run(self):\n"
        "        validate(self)\n"
        "        return self.process('work')\n"
    )

    (proj / "manager.py").write_text(
        "from base import validate\n"
        "from worker import Worker\n"
        "\n"
        "\n"
        "class Manager:\n"
        "    def execute(self):\n"
        "        w = Worker()\n"
        "        validate(w)\n"
        "        return w.run()\n"
    )

    (proj / "isolated.py").write_text("def standalone():\n    return 42\n")

    git_init(proj)
    index_in_process(proj)
    return proj


# ---------------------------------------------------------------------------
# Qualified Python lookups
# ---------------------------------------------------------------------------


@pytest.fixture
def type_project(project_factory, monkeypatch):
    proj = project_factory(
        {
            "src/models.ts": "export interface Item { code: string }\nexport interface Unused {}\n",
            "src/other.ts": "export interface Item { price: number }\nexport interface Row {}\n",
            "src/unbound.ts": "export type Phantom = Unused\n",
            "src/packet.ts": (
                "import type { Item as Row } from './models'\n"
                "export interface Packet {\n"
                "  item: Row\n"
                "  again: Row\n"
                "  next: Packet\n"
                "}\n"
                "export type Card = Packet\n"
                "export interface Shadow<Row> { item: Row }\n"
            ),
            "src/Panel.vue": (
                '<template>Item</template>\n<script setup lang="ts">\n'
                "import type { Card } from './packet'\n"
                "const emit = defineEmits<{ pick: [card: Card] }>()\n"
                "</script>\n"
            ),
            "src/test_packet.ts": (
                "import type { Packet } from './packet'\n"
                "export function inspect(value: Packet) { return value }\n"
                "export function indirect() { return inspect(null) }\n"
            ),
            "src/consumer.ts": ("import type { Item } from './other'\nexport const unrelated = ref<Item>()\n"),
        }
    )
    monkeypatch.chdir(proj)
    return proj


def test_imported_field_and_alias_have_the_right_declared_target(type_project):
    import sqlite3

    with sqlite3.connect(type_project / ".roam/index.db") as conn:
        actual = conn.execute(
            "SELECT s.qualified_name, t.qualified_name, tf.path FROM edges e "
            "JOIN symbols s ON s.id=e.source_id JOIN files sf ON sf.id=s.file_id "
            "JOIN symbols t ON t.id=e.target_id JOIN files tf ON tf.id=t.file_id "
            "WHERE sf.path='src/packet.ts' AND e.kind='type_ref' ORDER BY e.line"
        ).fetchall()
    assert actual == [
        ("Packet.item", "Item", "src/models.ts"),
        ("Packet.again", "Item", "src/models.ts"),
        ("Packet.next", "Packet", "src/packet.ts"),
        ("Card", "Packet", "src/packet.ts"),
    ]


def test_type_paths_follow_fields_and_aliases_to_vue(type_project, cli_runner):
    args = ["uses", "src/models.ts:Item", "--type-paths", "--full"]
    result = invoke_cli(cli_runner, args, cwd=type_project, json_mode=True)
    assert result.exit_code == 0, result.output
    data = parse_json_output(result, "uses")
    assert not data["summary"].get("partial_success")
    report = data["type_paths"]
    assert report["state"] == "complete" and report["depth_limit"] == 3
    assert report["target"]["location"] == "src/models.ts:1"
    by_name = {path["steps"][-1]["symbol"]: path for path in report["paths"]}
    assert len(by_name) == len(report["paths"]) == report["path_count"]
    assert set(by_name) == {"Packet.item", "Packet.again", "Packet.next", "Card", "emit", "inspect"}
    assert by_name["inspect"]["scope"] == "test"
    assert by_name["emit"]["depth"] == 3
    assert [(s["via"], s["symbol"], s["location"]) for s in by_name["emit"]["steps"]] == [
        ("type_ref", "Packet.item", "src/packet.ts:3"),
        ("member_of", "Packet", "src/packet.ts:2"),
        ("type_ref", "Card", "src/packet.ts:7"),
        ("type_ref", "emit", "src/Panel.vue:4"),
    ]
    assert "emit" not in {r["name"] for r in data["consumers"]["type_ref"]}
    assert report["indirect_count"] == 4
    text = invoke_cli(cli_runner, args, cwd=type_project)
    assert text.exit_code == 0 and "Packet.item" in text.output and "src/Panel.vue:4" in text.output
    assert "member_of" in text.output and "unrelated" not in text.output


def test_type_paths_need_exact_target_and_distinguish_zero(type_project, cli_runner):
    def run(name, expected):
        result = invoke_cli(cli_runner, ["uses", name, "--type-paths"], cwd=type_project, json_mode=True)
        assert result.exit_code == expected, result.output
        return json.loads(result.stdout)

    duplicate = run("Item", 1)
    assert duplicate["summary"]["error"] == "ambiguous_symbol"
    assert {row["symbol"] for row in duplicate["candidates"]} == {"src/models.ts:Item", "src/other.ts:Item"}
    for query in ("src/bad.ts:Item", "Ite"):
        missing = run(query, 1)
        assert missing["resolution"] == "unresolved" and missing["partial_success"]
    empty = run("src/models.ts:Unused", 0)
    assert empty["type_paths"]["state"] == "complete"
    assert empty["type_paths"]["paths"] == []
    other = run("src/other.ts:Item", 0)
    assert [r["steps"][-1]["symbol"] for r in other["type_paths"]["paths"]] == ["unrelated"]
    plain = invoke_cli(cli_runner, ["uses", "Item"], cwd=type_project, json_mode=True)
    assert plain.exit_code == 0 and "type_paths" not in json.loads(plain.stdout)


def test_type_paths_bound_work_and_keep_direct_consumers(type_project, cli_runner, monkeypatch):
    from roam.commands import cmd_uses

    args = ["uses", "src/models.ts:Item", "--type-paths"]
    monkeypatch.setattr(cmd_uses, "_TYPE_EDGE_LIMIT", 1)
    limited = json.loads(invoke_cli(cli_runner, args, cwd=type_project, json_mode=True).stdout)
    assert limited["type_paths"]["state"] == "truncated"
    assert limited["summary"]["partial_success"] and "limit" in limited["summary"]["verdict"].lower()
    assert len(limited["consumers"]["type_ref"]) == 2

    def fail(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(cmd_uses, "_type_paths", fail)
    broken = json.loads(invoke_cli(cli_runner, args, cwd=type_project, json_mode=True).stdout)
    assert broken["summary"]["partial_success"] and "unavailable" in broken["summary"]["verdict"].lower()
    assert broken["type_paths"]["state"] == "unavailable"
    assert len(broken["consumers"]["type_ref"]) == 2


def test_type_paths_follow_explicit_component_exports_only(project_factory, cli_runner, monkeypatch):
    proj = project_factory(
        {
            "src/schema.ts": "export interface Size { width: number }\n",
            "src/Badge.vue": (
                "<template>export type Fake = number</template>\n"
                '<script setup lang="ts">\n'
                "export type Tone = 'ok' | 'warn'\n"
                "interface Private { other: number }\n"
                "export type { Size as Scale } from './schema'\n"
                "</script>\n"
            ),
            "src/barrel.ts": "export type { Tone } from './Badge.vue'\n",
            "src/decoy.ts": "export interface Tone {}\nexport type Fake = number\nexport interface Private {}\n",
            "src/Dialog.vue": (
                '<script setup lang="ts">\n'
                "import type { Tone as Shade } from './barrel'\n"
                "import type { Scale, Private, Fake } from './Badge.vue'\n"
                "const emit = defineEmits<{ update: [color: Shade] }>()\n"
                "const current = ref<Scale>()\n"
                "const hidden = ref<Private>()\n"
                "const invalid = ref<Fake>()\n"
                "</script>\n"
            ),
        }
    )
    monkeypatch.chdir(proj)
    for name, consumer in [
        ("src/Badge.vue:Tone", "emit"),
        ("src/schema.ts:Size", "current"),
        ("src/decoy.ts:Tone", None),
        ("src/decoy.ts:Fake", None),
        ("src/Badge.vue:Private", None),
    ]:
        result = invoke_cli(cli_runner, ["uses", name, "--type-paths"], cwd=proj, json_mode=True)
        assert result.exit_code == 0, result.output
        report = parse_json_output(result, "uses")["type_paths"]
        assert [p["steps"][-1]["symbol"] for p in report["paths"]] == ([consumer] if consumer else [])


def test_type_paths_mcp_reaches_cli(type_project):
    import inspect

    pytest.importorskip("mcp")
    from roam.mcp_server import roam_uses

    response = inspect.unwrap(roam_uses)("src/models.ts:Item", root=str(type_project), type_paths=True)
    assert response["type_paths"]["indirect_count"] == 4


def test_qualified_sql_table_and_field_resolve_separately(project_factory, cli_runner):
    root = project_factory(
        {
            "schema.sql": (
                "CREATE TABLE app.rates (id integer PRIMARY KEY);\n"
                "CREATE TABLE app.orders (rates integer REFERENCES app.rates(id));\n"
            ),
            "decoy.prg": "DEFINE CLASS app AS Custom\nPROCEDURE rates\nENDPROC\nENDDEFINE\n",
        }
    )

    def uses(name):
        result = invoke_cli(cli_runner, ["uses", name, "--full"], cwd=root, json_mode=True)
        assert result.exit_code == 0, result.output
        return parse_json_output(result, "uses")

    assert not uses("decoy.prg:app.rates")["consumers"]
    table = uses("app.rates")
    assert [r["qualified_name"] for r in table["consumers"]["reference"]] == ["app.orders"]
    assert table["consumers"] == uses("schema.sql:app.rates")["consumers"]
    field = uses("app.orders.rates")
    assert field["summary"]["state"] == "no_consumers"
    assert not field["consumers"] and not field["summary"]["partial_success"]
    for name in ("app.rate", "other.rates", "absent.sql:app.rates"):
        miss = invoke_cli(cli_runner, ["uses", name], cwd=root, json_mode=True)
        assert miss.exit_code == 1
        assert json.loads(miss.stdout)["summary"]["error"] == "symbol_not_found"
    short = invoke_cli(cli_runner, ["uses", "schema.sql:rates"], cwd=root, json_mode=True)
    assert short.exit_code == 1
    assert [c["symbol"] for c in json.loads(short.stdout)["candidates"]] == [
        "schema.sql:app.rates",
        "schema.sql:app.orders.rates",
    ]


def test_qualified_sql_ambiguity_preserves_python_and_duplicate_definitions(project_factory, cli_runner):
    root = project_factory(
        {
            "a.sql": "CREATE TABLE app.items (id integer);\nCREATE TABLE app.start (id integer);\n",
            "b.sql": "CREATE TABLE app.items (id integer);\n",
            "ui.py": "class app:\n    def start(self): pass\n    def run(self): self.start()\n",
        }
    )
    for name, candidates in [
        ("app.items", ["a.sql:app.items", "b.sql:app.items"]),
        ("app.start", ["a.sql:app.start", "ui.py:app.start"]),
    ]:
        result = invoke_cli(cli_runner, ["uses", name], cwd=root, json_mode=True)
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data["summary"]["error"] == "ambiguous_symbol"
        assert not data["consumers"] and data["resolution"] == "unresolved"
        assert [c["symbol"] for c in data["candidates"]] == candidates
        for selector in candidates:
            selected = invoke_cli(cli_runner, ["uses", selector], cwd=root, json_mode=True)
            assert selected.exit_code == 0, selected.output
            expected = 1 if selector.startswith("ui.py:") else 0
            assert json.loads(selected.stdout)["summary"]["total_consumers"] == expected


def test_qualified_python_method_separates_same_named_callers(project_factory, cli_runner, monkeypatch):
    proj = project_factory(
        {
            "hooks.py": (
                "class Parameter:\n"
                "    def process_value(self, value): return value\n"
                "    def parse(self): return self.process_value(1)\n"
                "class Option:\n"
                "    def process_value(self, value): return value\n"
                "    def prompt(self): return self.process_value(2)\n"
            )
        }
    )
    monkeypatch.chdir(proj)
    for symbol, expected in [
        ("Parameter.process_value", {"hooks.py:3"}),
        ("Option.process_value", {"hooks.py:6"}),
        ("process_value", {"hooks.py:3", "hooks.py:6"}),
    ]:
        result = invoke_cli(cli_runner, ["uses", symbol], cwd=proj, json_mode=True)
        assert result.exit_code == 0, result.output
        data = parse_json_output(result, "uses")
        calls = data["consumers"]["call"]
        assert {call["call_location"] for call in calls} == expected
        assert all("self.process_value(" in call["call_line"] for call in calls)
    miss = invoke_cli(cli_runner, ["uses", "Missing.process_value"], cwd=proj, json_mode=True)
    assert miss.exit_code == 1
    assert json.loads(miss.stdout)["resolution"] == "unresolved"


def test_qualified_python_function_uses_exact_path(project_factory, cli_runner):
    root = project_factory(
        {
            "first.py": "def compute(): return 1\ndef direct(): return compute()\n",
            "second.py": "def compute(): return 2\ndef another(): return compute()\n",
            "only_class.py": "class Worker:\n    def compute(self): return 3\n",
        }
    )
    result = invoke_cli(cli_runner, ["uses", "first.py:compute"], cwd=root, json_mode=True)
    assert result.exit_code == 0, result.output
    calls = json.loads(result.stdout)["consumers"]["call"]
    assert [r["call_location"] for r in calls] == ["first.py:2"]
    assert "compute()" in calls[0]["call_line"]
    for path in ("missing.py", "only_class.py"):
        miss = invoke_cli(cli_runner, ["uses", f"{path}:compute"], cwd=root, json_mode=True)
        assert miss.exit_code == 1
        assert json.loads(miss.stdout)["resolution"] == "unresolved"


def test_qualified_python_method_requires_exact_file_when_ambiguous(project_factory, cli_runner, monkeypatch):
    code = "class Handler:\n    def run(self): pass\n    def caller(self): self.run()\n"
    proj = project_factory({"app.py": code, "alt/app.py": code})
    monkeypatch.chdir(proj)
    result = invoke_cli(cli_runner, ["uses", "Handler.run"], cwd=proj, json_mode=True)
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["resolution"] == "unresolved" and data["partial_success"]
    assert data["summary"]["error"] == "ambiguous_symbol"
    assert not data["consumers"]
    assert [c["symbol"] for c in data["candidates"]] == ["alt/app.py:Handler.run", "app.py:Handler.run"]
    text = invoke_cli(cli_runner, ["uses", "Handler.run"], cwd=proj)
    assert text.exit_code == 1 and "alt/app.py:Handler.run" in text.output
    for path in ("app.py", "alt/app.py"):
        selected = invoke_cli(cli_runner, ["uses", f"{path}:Handler.run"], cwd=proj, json_mode=True)
        assert selected.exit_code == 0, selected.output
        calls = parse_json_output(selected, "uses")["consumers"]["call"]
        assert [c["call_location"] for c in calls] == [f"{path}:3"]
        assert "self.run()" in calls[0]["call_line"]
    wrong = invoke_cli(cli_runner, ["uses", "absent.py:Handler.run"], cwd=proj, json_mode=True)
    assert wrong.exit_code == 1 and json.loads(wrong.stdout)["resolution"] == "unresolved"


def test_qualified_method_absence_and_same_file_ambiguity(project_factory, cli_runner, monkeypatch):
    proj = project_factory(
        {
            "handlers.py": (
                "class Parent:\n"
                "    def inherited(self): pass\n"
                "class Child(Parent):\n"
                "    def visit(self): pass\n"
                "    def visit(self, n): pass\n"
            )
        }
    )
    monkeypatch.chdir(proj)
    inherited = invoke_cli(cli_runner, ["uses", "Child.inherited"], cwd=proj, json_mode=True)
    assert inherited.exit_code == 1
    missing = json.loads(inherited.stdout)
    assert missing["resolution"] == "unresolved" and "base classes" in missing["hint"]
    parent = invoke_cli(cli_runner, ["uses", "Parent.inherited"], cwd=proj, json_mode=True)
    resolved = parse_json_output(parent, "uses")
    assert not resolved["consumers"] and not resolved.get("partial_success")
    ambiguous = invoke_cli(cli_runner, ["uses", "handlers.py:Child.visit"], cwd=proj, json_mode=True)
    assert ambiguous.exit_code == 1
    candidates = json.loads(ambiguous.stdout)
    assert candidates["summary"]["candidate_count"] == 2
    assert not candidates["summary"]["candidates_truncated"]
    assert [row["line"] for row in candidates["candidates"]] == [4, 5]


class TestUsesSmoke:
    def test_exits_zero(self, cli_runner, uses_project, monkeypatch):
        """uses with a symbol that has callers should exit 0."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "validate"], cwd=uses_project)
        assert result.exit_code == 0

    def test_no_results_exits_zero(self, cli_runner, uses_project, monkeypatch):
        """uses with a symbol that has no callers should still exit 0."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "standalone"], cwd=uses_project)
        assert result.exit_code == 0

    def test_unknown_symbol(self, cli_runner, uses_project, monkeypatch):
        """uses with a symbol not in the index should exit 1."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "nonexistent_xyz"], cwd=uses_project)
        assert result.exit_code == 1


# ---------------------------------------------------------------------------
# JSON envelope tests
# ---------------------------------------------------------------------------


class TestUsesJSON:
    def test_json_envelope(self, cli_runner, uses_project, monkeypatch):
        """JSON output should follow the standard roam envelope contract."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "validate"], cwd=uses_project, json_mode=True)
        data = parse_json_output(result, "uses")
        assert_json_envelope(data, "uses")

    def test_json_has_callers(self, cli_runner, uses_project, monkeypatch):
        """validate has callers so consumers dict should be non-empty."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "validate"], cwd=uses_project, json_mode=True)
        data = parse_json_output(result, "uses")
        consumers = data.get("consumers", {})
        total = sum(len(v) for v in consumers.values())
        assert total > 0, f"Expected at least 1 consumer, got {total}"

    def test_json_caller_fields(self, cli_runner, uses_project, monkeypatch):
        """Each consumer entry should have name, kind, and location."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "validate"], cwd=uses_project, json_mode=True)
        data = parse_json_output(result, "uses")
        consumers = data.get("consumers", {})
        required_keys = {"name", "kind", "location"}
        for edge_kind, entries in consumers.items():
            for entry in entries:
                missing = required_keys - set(entry.keys())
                assert not missing, f"Consumer under edge_kind='{edge_kind}' missing keys: {missing}. Got: {entry}"

    def test_json_no_callers(self, cli_runner, uses_project, monkeypatch):
        """standalone has no callers so consumers dict should be empty."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "standalone"], cwd=uses_project, json_mode=True)
        data = parse_json_output(result, "uses")
        consumers = data.get("consumers", {})
        total = sum(len(v) for v in consumers.values())
        assert total == 0, f"Expected 0 consumers, got {total}"

    def test_json_summary_total_consumers(self, cli_runner, uses_project, monkeypatch):
        """summary.total_consumers should match the number of consumer entries."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "validate"], cwd=uses_project, json_mode=True)
        data = parse_json_output(result, "uses")
        consumers = data.get("consumers", {})
        actual_total = sum(len(v) for v in consumers.values())
        assert data["summary"]["total_consumers"] == actual_total

    def test_json_summary_total_files(self, cli_runner, uses_project, monkeypatch):
        """summary.total_files should be a non-negative integer."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "validate"], cwd=uses_project, json_mode=True)
        data = parse_json_output(result, "uses")
        assert isinstance(data["summary"]["total_files"], int)
        assert data["summary"]["total_files"] >= 0


# ---------------------------------------------------------------------------
# Text output tests
# ---------------------------------------------------------------------------


class TestUsesText:
    def test_verdict_line(self, cli_runner, uses_project, monkeypatch):
        """Text output should start with a VERDICT: line."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "validate"], cwd=uses_project)
        assert "VERDICT:" in result.output

    def test_shows_caller_names(self, cli_runner, uses_project, monkeypatch):
        """Consumer names should appear when querying a widely-used symbol."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "validate"], cwd=uses_project)
        out = result.output
        # At least one of the calling symbols should be listed
        has_worker_ref = "Worker" in out or "worker" in out.lower() or "run" in out
        has_manager_ref = "Manager" in out or "manager" in out.lower() or "execute" in out
        assert has_worker_ref or has_manager_ref, (
            f"Expected caller names from worker.py or manager.py in output:\n{out}"
        )

    def test_no_callers_text(self, cli_runner, uses_project, monkeypatch):
        """standalone has no callers -- text should indicate that."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "standalone"], cwd=uses_project)
        out = result.output.lower()
        assert "no consumer" in out or "0 consumer" in out, (
            f"Expected 'no consumers' message for standalone, got:\n{result.output}"
        )


# ---------------------------------------------------------------------------
# Detection / semantic tests
# ---------------------------------------------------------------------------


class TestUsesDetection:
    def test_finds_multiple_callers(self, cli_runner, uses_project, monkeypatch):
        """validate is called from worker.py and manager.py -- at least 2 consumers."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "validate"], cwd=uses_project, json_mode=True)
        data = parse_json_output(result, "uses")
        total = data["summary"]["total_consumers"]
        assert total >= 2, f"Expected >= 2 consumers for validate, got {total}"

    def test_groups_by_edge_kind(self, cli_runner, uses_project, monkeypatch):
        """consumers dict should be keyed by edge kind strings."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "validate"], cwd=uses_project, json_mode=True)
        data = parse_json_output(result, "uses")
        consumers = data.get("consumers", {})
        for edge_kind in consumers:
            assert isinstance(edge_kind, str), f"edge kind key should be str, got {type(edge_kind)}"
            # Known edge kinds that roam uses
            known = {"call", "import", "inherits", "implements", "uses_trait", "template"}
            assert edge_kind in known or edge_kind, "Unexpected empty edge kind key"

    def test_inheritance(self, cli_runner, uses_project, monkeypatch):
        """BaseProcessor should have Worker listed as an inheritor or consumer."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "BaseProcessor"], cwd=uses_project, json_mode=True)
        data = parse_json_output(result, "uses")
        consumers = data.get("consumers", {})
        # Flatten all consumer names across all edge kinds
        all_names = []
        for entries in consumers.values():
            all_names.extend(e["name"] for e in entries)
        assert "Worker" in all_names, f"Expected Worker as a consumer of BaseProcessor, got: {all_names}"

    def test_total_files_matches_consumer_locations(self, cli_runner, uses_project, monkeypatch):
        """total_files in summary should match distinct files in consumer entries."""
        monkeypatch.chdir(uses_project)
        result = invoke_cli(cli_runner, ["uses", "validate"], cwd=uses_project, json_mode=True)
        data = parse_json_output(result, "uses")
        consumers = data.get("consumers", {})
        files_seen = set()
        for entries in consumers.values():
            for e in entries:
                # location is "path:line" format
                path = e["location"].rsplit(":", 1)[0] if ":" in e["location"] else e["location"]
                files_seen.add(path)
        assert data["summary"]["total_files"] == len(files_seen)


@pytest.fixture
def connection_project(project_factory, monkeypatch):
    proj = project_factory(
        {
            "core.py": "def rate(): return 1\n\ndef total(): return rate()\n\ndef receipt(): return total()\n",
            "other.py": "def rate(): return 2\n\ndef decoy(): return rate()\n",
            "geometry.dart": "class Base {}\nclass Panel extends Base {}\nclass View extends Panel {}\n",
            "schema.sql": (
                "CREATE TABLE currency (id INT PRIMARY KEY);\n"
                "CREATE TABLE prices (id INT PRIMARY KEY, unit INT REFERENCES currency(id));\n"
                "CREATE TABLE orders (price INT REFERENCES prices(id));\n"
            ),
            "menu.mpr": "DO Preview\nPROCEDURE Preview\nDO RoundValue\nENDPROC\n",
            "calc.prg": "PROCEDURE RoundValue\nENDPROC\n",
            "many.py": "def normalize(): return 2\n"
            + "".join(f"def caller{i}(): return normalize()\n" for i in range(24)),
        }
    )
    monkeypatch.chdir(proj)
    return proj


def test_consumer_paths_reverse_calls_without_inflating_totals(connection_project, cli_runner):
    def run(args):
        result = invoke_cli(cli_runner, ["uses", "core.py:rate", *args], cwd=connection_project, json_mode=True)
        assert result.exit_code == 0, result.output
        return parse_json_output(result, "uses")

    direct = run([])
    mixed = run(["--consumer-paths", "--type-paths", "--full"])
    assert "consumer_paths" not in direct
    assert mixed["consumers"] == direct["consumers"]
    assert mixed["summary"]["total_consumers"] == direct["summary"]["total_consumers"] == 1
    assert mixed["type_paths"]["path_count"] == 0
    report = mixed["consumer_paths"]
    assert report["state"] == "complete" and report["indirect_count"] == 1
    assert report["paths"][0]["depth"] == 2
    assert [(s["via"], s["symbol"], s["location"]) for s in report["paths"][0]["steps"]] == [
        ("call", "total", "core.py:3"),
        ("call", "receipt", "core.py:5"),
    ]
    text = invoke_cli(cli_runner, ["uses", "core.py:rate", "--consumer-paths"], cwd=connection_project)
    assert text.exit_code == 0 and "call receipt" in text.output and "decoy" not in text.output


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("schema.sql:currency", [("reference", "prices"), ("reference", "orders")]),
        ("geometry.dart:Base", [("inherits", "Panel"), ("inherits", "View")]),
        ("calc.prg:RoundValue", [("call", "Preview"), ("call", "menu")]),
    ],
)
def test_consumer_paths_follow_non_python_relations(connection_project, cli_runner, target, expected):
    result = invoke_cli(cli_runner, ["uses", target, "--consumer-paths"], cwd=connection_project, json_mode=True)
    assert result.exit_code == 0, result.output
    report = parse_json_output(result, "uses")["consumer_paths"]
    assert [(s["via"], s["symbol"]) for s in report["paths"][0]["steps"]] == expected


def test_consumer_paths_stop_on_ambiguity_and_report_limits(connection_project, cli_runner, monkeypatch):
    from roam.commands import cmd_uses

    def run(target):
        result = invoke_cli(cli_runner, ["uses", target, "--consumer-paths"], cwd=connection_project, json_mode=True)
        return json.loads(result.stdout)

    duplicate = run("rate")
    assert duplicate["summary"]["error"] == "ambiguous_symbol" and "consumer_paths" not in duplicate
    assert run("rat")["resolution"] == "unresolved"
    zero = run("core.py:receipt")
    assert zero["consumer_paths"]["state"] == "complete" and zero["consumer_paths"]["paths"] == []
    limited = run("many.py:normalize")
    assert limited["consumer_paths"]["path_count"] == 24 and limited["consumer_paths"]["omitted"] == 4
    monkeypatch.setattr(cmd_uses, "_TYPE_EDGE_LIMIT", 1)
    limited = run("core.py:rate")
    assert limited["consumer_paths"]["state"] == "truncated"
    assert limited["summary"]["partial_success"] and limited["summary"]["total_consumers"] == 1


def test_consumer_paths_mcp_preserves_chain_and_exact_definition(connection_project):
    import inspect

    pytest.importorskip("mcp")

    from roam.mcp_server import roam_uses

    result = inspect.unwrap(roam_uses)("core.py:rate", root=str(connection_project), consumer_paths=True)
    assert result["consumer_paths"]["paths"][0]["steps"][-1]["symbol"] == "receipt"


def test_uses_projects_only_required_lines_once_per_file(connection_project, cli_runner, monkeypatch):
    import builtins
    import os

    opened = []
    real_open = builtins.open

    def record(filename, *args, **kwargs):
        if (
            isinstance(filename, (str, os.PathLike))
            and os.path.basename(filename) == "many.py"
            and kwargs.get("encoding") == "utf-8"
        ):
            opened.append(filename)
        return real_open(filename, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", record)
    result = invoke_cli(cli_runner, ["uses", "many.py:normalize"], cwd=connection_project, json_mode=True)
    data = parse_json_output(result, "uses")
    assert len(opened) == 1
    assert sum("call_line" in r for r in data["consumers"]["call"]) == 20
    assert data["consumers"]["call"][0]["call_location"] == "many.py:2"


def test_consumer_paths_combine_types_and_calls_with_rerunnable_selectors(type_project, cli_runner):
    args = ["uses", "src/models.ts:Item", "--consumer-paths", "--full"]
    out = invoke_cli(cli_runner, args, cwd=type_project, json_mode=True)
    data = parse_json_output(out, "uses")
    report = data["consumer_paths"]
    by_name = {p["steps"][-1]["symbol"]: p for p in report["paths"]}
    chain = by_name["indirect"]
    assert chain["scope"] == "test"
    assert [s["via"] for s in chain["steps"]] == ["type_ref", "member_of", "type_ref", "call"]
    assert chain["depth"] == 3
    assert chain["steps"][-1]["selector"] == "src/test_packet.ts:indirect"
    assert report["by_depth"]["3"]["test"] >= 1
    assert sum(sum(row.values()) for row in report["by_depth"].values()) == report["path_count"]
    assert not ({"Item", "unrelated"} & set(by_name))
    assert all(step["via"] not in {"test", "import"} for p in report["paths"] for step in p["steps"])
    replay = invoke_cli(
        cli_runner, ["uses", chain["steps"][1]["selector"], "--consumer-paths"], cwd=type_project, json_mode=True
    )
    assert parse_json_output(replay, "uses")["consumer_paths"]["target"]["symbol"] == "Packet"


def test_consumer_paths_failure_preserves_direct_and_independent_type_results(type_project, cli_runner, monkeypatch):
    from roam.commands import cmd_uses

    def fail(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(cmd_uses, "_consumer_paths", fail)
    result = invoke_cli(
        cli_runner, ["uses", "src/models.ts:Item", "--consumer-paths", "--type-paths"], cwd=type_project, json_mode=True
    )
    data = json.loads(result.stdout)
    assert data["summary"]["partial_success"]
    assert "consumer paths unavailable" in data["summary"]["verdict"]
    assert data["consumer_paths"]["state"] == "unavailable"
    assert data["type_paths"]["state"] == "complete"
    assert len(data["consumers"]["type_ref"]) == 2
