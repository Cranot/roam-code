"""PHP ``X::class`` constant-expression reference extraction.

Measured false-positive this pins: roam's PHP extractor emitted NO
reference edge for the ``::class`` constant expression (tree-sitter-php
node type ``class_constant_access_expression``). A class referenced only
via ``X::class`` — Laravel ``$casts = ['col' => MyCast::class]``,
``$dispatchesEvents``, provider ``$bindings``, config arrays — therefore
produced no *incoming* edge, and ``roam dead`` falsely labelled it
unreferenced / safe to delete.

``PhpExtractor._extract_class_constant_ref`` now emits a reference to the
left-hand class for the ``::class`` form only, mirroring the class-
reference emission ``_extract_new`` already uses for ``new X()``
(``kind="call"``, ``line``, ``source_name``).

Two test layers:

* **Unit** — parse real PHP with the tree-sitter grammar and call
  ``extract_references`` directly. Proves the parser change fires ONLY on
  ``::class`` (not ``X::SOME_CONST``, not ``self/static/parent::class``,
  not dynamic ``$obj::class``) and never explodes edge counts on normal
  static calls / constant-heavy code.
* **End-to-end** — index a tiny PHP project and assert on the ``edges``
  table (the literal FP mechanism: "no inbound edge") plus the
  user-facing ``roam dead`` output. ``tn``: a class referenced ONLY via
  ``['col' => Foo::class]`` gains an inbound edge and drops out of the
  dead set. ``tp``: a genuinely-unreferenced class stays dead.
"""

from __future__ import annotations

import json

from click.testing import CliRunner

from roam.cli import cli
from roam.db.connection import open_db
from roam.languages.php_lang import PhpExtractor
from tests.conftest import make_src_project

# ---------------------------------------------------------------------------
# Unit — direct extract_references() on the real tree-sitter parse
# ---------------------------------------------------------------------------


def _refs(php_source: str) -> list[dict]:
    """Parse ``php_source`` and return the extractor's reference dicts."""
    from roam.parser_pack import get_parser

    parser = get_parser("php")
    src = php_source.encode("utf-8")
    tree = parser.parse(src)
    return PhpExtractor().extract_references(tree, src, "x.php")


def _targets(refs: list[dict]) -> list[str]:
    return [r["target_name"] for r in refs]


def test_nullsafe_reads_keep_nested_calls_and_class_literals_without_inventing_methods():
    refs = _refs(
        r"""<?php
namespace App\Billing;
class Invoice {
    function inspect($row) {
        $plain = $row->amount;
        $read = $row?->amount;
        $dynamic = $row?->{$name};
        $nested = lookup(Tax::class)?->amount;
        $unknown = $row?->parent?->subtotal(Discount::class)?->amount;
        return $this->subtotal()?->amount;
    }
    function subtotal() {}
}
"""
    )
    assert [(r["kind"], r["target_name"], r["line"]) for r in refs] == [
        ("reference", "Tax", 8),
        ("reference", "Discount", 9),
        ("call", r"App\Billing\Invoice\subtotal", 10),
    ]


def test_laravel_app_calls_keep_the_literal_and_resolve_only_the_direct_receiver():
    refs = _refs(
        r"""<?php
namespace Sales;
use Illuminate\Http\Request;
use Domain\{Writer as Sink, Batch};
class Report {
    function render(Request $request) {
        app(Sink::class)->write();
        return app(Batch::class)
            ->run(app(\Other\Writer::class)?->write(...))
            ->finish();
    }
}
"""
    )
    assert [(r["kind"], r["target_name"], r["line"]) for r in refs if r["kind"] != "import"] == [
        ("reference", "Sink", 7),
        ("call", r"Domain\Writer\write", 7),
        ("call", r"Domain\Batch\run", 9),
        ("reference", "Batch", 8),
        ("reference", r"Other\Writer\write", 9),
        ("reference", "Writer", 9),
        ("call", "finish", 10),
    ]


def test_laravel_app_does_not_infer_a_receiver_from_unrelated_factories_or_ambiguous_arguments():
    for expr in (
        "factory(Writer::class)",
        r"Other\app(Writer::class)",
        "$app(Writer::class)",
        "app($class)",
        "app(Writer::KEY)",
        "app($flag ? Writer::class : Backup::class)",
        "app($arg, Writer::class)",
    ):
        refs = _refs(r"<?php use Illuminate\Http\Request; function f() { " + expr + "->write(); }")
        assert [r["target_name"] for r in refs if r["kind"] == "call"] == ["write"], expr
    for extra in (
        "",
        r"use Illuminate\Http\Request; use function Custom\factory as app;",
        r"use Illuminate\Http\Request; function app($key) {}",
        r"namespace First; use Illuminate\Http\Request; namespace Second;",
    ):
        refs = _refs("<?php " + extra + " function f() { app(Writer::class)->write(); }")
        assert [r["target_name"] for r in refs if r["kind"] == "call"] == ["write"], extra


def test_laravel_app_call_reaches_only_the_requested_class_in_uses(tmp_path, monkeypatch):
    proj = make_src_project(
        tmp_path,
        {
            "Domain/Writer.php": r"<?php namespace Domain; class Writer { function write() {} }",
            "App/Decoy.php": r"<?php namespace App; class Decoy { function write() {} }",
            "App/Report.php": r"""<?php
namespace App;
use Illuminate\Http\Request;
use Domain\Writer as Sink;
class Report {
    function emit(Request $request) { app(Sink::class)->write(); }
    function chain() { app(Sink::class)->write()->done(); }
    function missing() { app(\Absent\Writer::class)->write(); }
    function local() { app(Decoy::class)->write(); }
}""",
        },
    )
    monkeypatch.chdir(proj)
    runner = CliRunner()
    result = runner.invoke(cli, ["index"], catch_exceptions=False)
    assert result.exit_code == 0, result.output

    def calls(target):
        result = runner.invoke(cli, ["--json", "uses", target, "--full"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        rows = json.loads(result.output)["consumers"].get("call", [])
        return sorted((c["name"], c["call_location"]) for c in rows)

    assert calls(r"Domain\Writer\write") == [
        ("chain", "src/App/Report.php:7"),
        ("emit", "src/App/Report.php:6"),
    ]
    assert calls(r"App\Decoy\write") == [("local", "src/App/Report.php:9")]


def test_typed_property_calls_follow_aliases_and_their_declaring_class():
    refs = _refs(
        r"""<?php
namespace Sales;
use Core\{Queue as Jobs, Bus};
class Worker {
    function run() {
        $this->jobs->enqueue();
        $this->bus?->enqueue(...$args);
        $this->other
             ->enqueue(...);
        $this->raw->enqueue();
    }
    function __construct(private readonly Jobs $jobs, protected ?Bus $bus) {}
    private \External\Bus $first, $other;
    private LocalQueue $raw;
}
namespace Backup;
class Worker {
    private Jobs $jobs;
    function run() { $this->jobs->enqueue(); }
}
"""
    )
    assert [(r["source_name"], r["kind"], r["target_name"], r["line"]) for r in refs if r["kind"] != "import"] == [
        (r"Sales\Worker\run", "call", r"Core\Queue\enqueue", 6),
        (r"Sales\Worker\run", "call", r"Core\Bus\enqueue", 7),
        (r"Sales\Worker\run", "reference", r"External\Bus\enqueue", 9),
        (r"Sales\Worker\run", "call", r"Sales\LocalQueue\enqueue", 10),
        (r"Backup\Worker\run", "call", r"Backup\Jobs\enqueue", 19),
    ]


def test_typed_and_local_calls_survive_chains_without_inventing_intermediate_owners():
    refs = _refs(
        r"""<?php
namespace App;
class Batch {
    private Queue $jobs;
    function run() {
        $this->load()->sort()->all();
        $this->jobs->pending()?->count;
        $this->load(...);
        $this->jobs->push($this->load())->all();
        $this->jobs->push(new Wrapper($this->load()))->all();
        $unknown->load()->all();
        $unknown->pending()?->id;
    }
    function load() {}
}
"""
    )
    assert [(r["kind"], r["target_name"], r["line"]) for r in refs if "\\" in r["target_name"]] == [
        ("call", r"App\Batch\load", 6),
        ("call", r"App\Queue\pending", 7),
        ("reference", r"App\Batch\load", 8),
        ("call", r"App\Queue\push", 9),
        ("call", r"App\Batch\load", 9),
        ("call", r"App\Queue\push", 10),
        ("call", r"App\Batch\load", 10),
    ]
    assert "sort" not in _targets(refs)


def test_ambiguous_types_dynamic_calls_and_static_properties_do_not_guess_a_receiver():
    refs = _refs(
        r"""<?php
class Worker {
    private A|B $either;
    private A&B $both;
    private static A $shared;
    public function run($name) {
        $this->either->process();
        $this->both->process();
        $this->shared->process();
        $this->{$name}->process();
        $this->$name(Validator::verify());
        $this->load(...$args);
    }
    private function load() {}
}
"""
    )
    assert [(r["kind"], r["target_name"]) for r in refs] == [
        ("call", "Validator.verify"),
        ("call", r"Worker\load"),
    ]


def test_typed_property_calls_resolve_only_unique_methods_in_the_named_type(tmp_path, monkeypatch):
    proj = make_src_project(
        tmp_path,
        {
            "Lib/Worker.php": r"""<?php namespace Lib;
class Worker { public function process() {} }
class PropertyOnly { public $process; }
class Duplicate { public function process() {} }""",
            "Copy/Duplicate.php": r"<?php namespace Lib; class Duplicate { public function process() {} }",
            "Other/Worker.php": r"<?php namespace Other; class Worker { public function process() {} }",
            "App/Runner.php": r"""<?php
namespace App;
use Lib\Worker as Service;
class Runner {
    function __construct(private Service $worker, private ?\Other\Worker $alt) {}
    private \Lib\PropertyOnly $data;
    private \Lib\Duplicate $dupe;
    private \External\Worker $missing;
    function first() { $this->worker->process(); }
    function second() { $this->alt?->process()->save(); }
    function callback() { return $this->worker->process(...); }
    function unknown() { $this->missing->process(); }
    function property() { $this->data->process(); }
    function ambiguous() { $this->dupe->process(); }
}""",
        },
    )
    monkeypatch.chdir(proj)
    runner = CliRunner()
    result = runner.invoke(cli, ["index"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    with open_db(readonly=True) as conn:
        rows = conn.execute(
            "SELECT s.name, e.kind, t.qualified_name FROM edges e "
            "JOIN symbols s ON s.id=e.source_id JOIN symbols t ON t.id=e.target_id "
            "WHERE t.name='process' ORDER BY s.name"
        )
        assert [tuple(row) for row in rows] == [
            ("callback", "reference", r"Lib\Worker\process"),
            ("first", "call", r"Lib\Worker\process"),
            ("second", "call", r"Other\Worker\process"),
        ]
    result = runner.invoke(cli, ["--json", "uses", r"Other\Worker\process", "--full"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    calls = json.loads(result.output)["consumers"]["call"]
    assert [(row["name"], row["call_location"]) for row in calls] == [("second", "src/App/Runner.php:10")]


def test_receiver_context_stops_at_anonymous_classes_and_static_closures():
    refs = _refs(
        r"""<?php
namespace Sales;
class Host {
    private Engine $engine;
    function run() {
        $a = (new class {
            public function fetch() { return $this->load(); }
        })->fetch();
        $b = static fn () => $this->load();
        $c = static function () { $this->engine->load(); };
        $d = fn () => $this->load();
        return $this->load();
    }
    static function create() { return $this->load(); }
    function load() {}
}
"""
    )
    assert [(r["source_name"], r["target_name"], r["line"]) for r in refs if r["target_name"].endswith("load")] == [
        (r"Sales\Host\run", r"Sales\Host\load", 11),
        (r"Sales\Host\run", r"Sales\Host\load", 12),
    ]


def test_direct_construction_and_self_calls_in_chains_bind_only_the_first_receiver():
    refs = _refs(
        r"""<?php
namespace Sales;
use Core\Job as Worker;
class Host {
    public function run() {
        (new Worker())->prepare()->save();
        (new \Core\Other())->prepare();
        self::choose()->send();
        static::choose()->send();
        parent::choose()->send();
        (new $class())->prepare()->save();
    }
    private static function choose() {}
}
"""
    )
    assert [(r["target_name"], r["line"]) for r in refs if r["kind"] == "call"] == [
        (r"Core\Job\prepare", 6),
        ("save", 6),
        (r"Core\Other\prepare", 7),
        (r"Sales\Host\choose", 8),
        ("send", 8),
        ("send", 9),
        ("send", 10),
        ("save", 11),
    ]


def test_namespace_owners_follow_declarations_across_sections():
    for source in (
        r"<?php namespace A\B; class C { function f() { work(); } } namespace D; function f() { run(); }",
        r"<?php namespace A\B { class C { function f() { work(); } } } namespace D { function f() { run(); } }",
    ):
        assert [(r["source_name"], r["target_name"]) for r in _refs(source)] == [
            (r"A\B\C\f", "work"),
            (r"D\f", "run"),
        ]
    refs = _refs(r"<?php namespace A; use B\C; C::run();")
    assert not any(r["source_name"] for r in refs)  # Keep top-level imports and calls at file scope.


def test_static_calls_follow_namespace_imports_without_borrowing_another_section():
    for template in (
        r"<?php namespace One; %s namespace Two; %s",
        r"<?php namespace One { %s } namespace Two { %s }",
    ):
        refs = _refs(
            template
            % (
                r"use Lib\{Guard as G, function check}; use Lib as L; use function Wrong\Helper; "
                r"function a() { G::check(); L\Guard::check(); Helper::check(); namespace\G::check(); }",
                r"function b() { G::check(); \Lib\Guard::check(); }",
            )
        )
        assert [(r["source_name"], r["target_name"]) for r in refs if r["kind"] == "call"] == [
            (r"One\a", r"Lib\Guard.check"),
            (r"One\a", r"Lib\Guard.check"),
            (r"One\a", r"One\Helper.check"),
            (r"One\a", r"One\G.check"),
            (r"Two\b", r"Two\G.check"),
            (r"Two\b", r"Lib\Guard.check"),
        ]


def test_static_calls_in_fluent_callbacks_reach_the_exact_php_method(tmp_path, monkeypatch):
    proj = make_src_project(
        tmp_path,
        {
            "Lib/Guard.php": r"<?php namespace Lib; class Guard { public static function check($x) {} }",
            "Other/Guard.php": r"<?php namespace Other; class Guard { public static function check($x) {} }",
            "Other/Pretend.php": r"""<?php namespace Other;
class Pretend { public static $check; public function instance() {} }
class Both { public static $check; public static function check() {} }
""",
            "App/Batch.php": r"""<?php
namespace App;
use Lib\Guard;
use Other\Guard as Alias;
class Batch {
    function first($items) {
        return $items->filter(function ($item) {
            return ! \Lib\Guard::check($item);
        })->values();
    }
    function second($item) { return \Lib\Guard::check($item); }
    function third($items) { return $items->some(fn ($x) => Guard::check($x)); }
    function other($item) { return Alias::check($item); }
    function unknown($cls, $item) { return $cls::check($item); }
    function missing($item) { return \Elsewhere\Guard::check($item); }
    function property() { \Other\Pretend::check(); }
    function instanceOnly() { \Other\Pretend::instance(); }
    function both() { \Other\Both::check(); }
    function callback() { return Guard::check(...); }
}
""",
        },
    )
    monkeypatch.chdir(proj)
    runner = CliRunner()
    result = runner.invoke(cli, ["index"], catch_exceptions=False)
    assert result.exit_code == 0, result.output

    def calls(target):
        result = runner.invoke(cli, ["--json", "uses", target, "--full"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        rows = json.loads(result.output)["consumers"].get("call", [])
        return sorted((c["name"], c["call_location"]) for c in rows)

    assert calls(r"Lib\Guard\check") == [
        ("first", "src/App/Batch.php:8"),
        ("second", "src/App/Batch.php:11"),
        ("third", "src/App/Batch.php:12"),
    ]
    assert calls(r"Other\Guard\check") == [("other", "src/App/Batch.php:13")]
    with open_db(readonly=True) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM edges e JOIN symbols t ON e.target_id=t.id "
                "WHERE e.kind='call' AND t.kind='method' AND t.qualified_name=?",
                (r"Other\Both\check",),
            ).fetchone()[0]
            == 1
        )
        assert not conn.execute(
            "SELECT 1 FROM edges e JOIN symbols t ON e.target_id=t.id "
            "WHERE e.kind='call' AND (t.kind='property' OR t.name='instance')"
        ).fetchall()


def test_static_callable_references_keep_owner_and_reject_duplicate_declarations(tmp_path, monkeypatch):
    proj = make_src_project(
        tmp_path,
        {
            "Lib/Rules.php": r"<?php namespace Lib; class Rules { public static function check($x) {} }",
            "Lib/Feature.php": r"<?php namespace Lib; class Feature { public static function check() {} }",
            "copy/Feature.php": r"<?php namespace Lib; class Feature { public function check() {} }",
            "App/Runner.php": r"""<?php
namespace App;
use Lib\{Rules as R, Feature};
function callback() { return R::check(...); }
function invoke($args) { return R::check(...$args); }
function ambiguous() { Feature::check(); }
""",
        },
    )
    monkeypatch.chdir(proj)
    result = CliRunner().invoke(cli, ["index"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    with open_db(readonly=True) as conn:
        rows = conn.execute(
            "SELECT s.name, e.kind, t.qualified_name, e.line FROM edges e "
            "JOIN symbols s ON e.source_id=s.id JOIN symbols t ON e.target_id=t.id "
            "WHERE t.kind='method' AND t.name='check' ORDER BY e.line"
        )
        assert [tuple(row) for row in rows] == [
            ("callback", "reference", r"Lib\Rules\check", 4),
            ("invoke", "call", r"Lib\Rules\check", 5),
        ]


def test_uses_attributes_nullsafe_call_to_declared_method_even_on_a_shared_line(tmp_path, monkeypatch):
    proj = make_src_project(
        tmp_path,
        {
            "Report.php": r"""<?php
namespace App\Billing;
class Report {
    public function amount() { return 1; }
    public function read($row) { return $row?->amount; }
    public function unrelated() {} public function calculate() { return $this?->amount(); }
    public function unknown($request) { return $request->amount()?->id; }
    public function known() { return $this->amount()?->id; }
}
class Decoy { public function alsoUnknown() { return $this->amount()?->id; } }
"""
        },
    )
    monkeypatch.chdir(proj)
    runner = CliRunner()
    result = runner.invoke(cli, ["index"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    result = runner.invoke(cli, ["--json", "uses", "amount", "--full"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    calls = json.loads(result.output)["consumers"]["call"]
    assert sorted((c["name"], c["call_location"].rsplit(":", 1)[-1]) for c in calls) == [
        ("calculate", "6"),
        ("known", "8"),
    ]


def test_qualified_php_uses_keeps_targets_separate_and_rejects_ambiguous_names(project_factory, monkeypatch):
    template = r"""<?php
namespace Shop;
class Invoice {
    public function amount() { return 1; }
    public function calculate() { return $this->amount(); }
}
"""
    proj = project_factory(
        {
            "app/Invoice.php": template,
            "copy/Invoice.php": template,
            "other/Invoice.php": template.replace("namespace Shop;", "namespace Other;"),
        }
    )
    monkeypatch.chdir(proj)
    runner = CliRunner()

    def uses(symbol, exit_code=0):
        result = runner.invoke(cli, ["--json", "uses", symbol, "--full"], catch_exceptions=False)
        assert result.exit_code == exit_code, result.output
        return json.loads(result.output)

    def sites(symbol):
        data = uses(symbol)
        assert not data.get("partial_success")
        return {r["call_location"] for r in data["consumers"]["call"]}

    assert sites("amount") == {"app/Invoice.php:5", "copy/Invoice.php:5", "other/Invoice.php:5"}
    assert sites(r"Other\Invoice\amount") == sites(r"\Other\Invoice\amount") == {"other/Invoice.php:5"}
    ambiguous = uses(r"Shop\Invoice\amount", 1)
    assert ambiguous["summary"]["error"] == "ambiguous_symbol"
    assert ambiguous["partial_success"] and not ambiguous["consumers"]
    assert [r["symbol"] for r in ambiguous["candidates"]] == [
        r"app/Invoice.php:Shop\Invoice\amount",
        r"copy/Invoice.php:Shop\Invoice\amount",
    ]
    assert sites(r"app\Invoice.php:Shop\Invoice\amount") == {"app/Invoice.php:5"}
    assert sites(r"copy/Invoice.php:Shop\Invoice\amount") == {"copy/Invoice.php:5"}
    for symbol in (
        r"other/Invoice.php:Shop\Invoice\amount",
        r"Invoice.php:Shop\Invoice\amount",
        r"Missing\Invoice\amount",
    ):
        missing = uses(symbol, 1)
        assert missing["resolution"] == "unresolved" and not missing["consumers"]
        assert "Python" not in missing["hint"]


class TestClassConstantReferenceEmission:
    def test_class_literals_in_receiver_expressions_preserve_scope_line_and_multiplicity(self):
        refs = _refs(
            r"""<?php
class Host {
    public function demo() {
        return app(\App\Billing\Engine::class)
            ->register(First::class, Second::class)
            ?->run(Last::class);
    }
}
"""
        )
        assert sorted((r["target_name"], r["line"], r["source_name"]) for r in refs if r["kind"] == "reference") == [
            ("Engine", 4, "Host\\demo"),
            ("First", 5, "Host\\demo"),
            ("Last", 6, "Host\\demo"),
            ("Second", 5, "Host\\demo"),
        ]
        # A class reference alone cannot establish the receiver type.
        assert _targets([r for r in refs if r["kind"] == "call"]) == ["run"]

    def test_class_literals_in_constructor_and_callback_arguments(self):
        refs = _refs(
            "<?php new Wrapper(One::class); $build(Two::class); "
            "(new Wrapper(Three::class))->run(); $build(Four::class)?->run();"
        )
        assert sorted(r["target_name"] for r in refs if r["kind"] == "reference") == ["Four", "One", "Three", "Two"]
        assert "$build" not in _targets(refs)

    def test_receiver_class_literals_exclude_comments_strings_and_dynamic_or_relative_names(self):
        refs = _refs(
            "<?php app('Ghost::class', /* Hidden::class */ $x::class, self::class, "
            "static::class, parent::class, Other::KEY)->run();"
        )
        assert _targets(refs) == ["run"]

    def test_scoped_receiver_can_contain_an_independent_class_literal(self):
        refs = _refs("<?php resolve(Provider::class)::make(Foo::class);")
        assert sorted(r["target_name"] for r in refs if r["kind"] == "reference") == ["Foo", "Provider"]

    def test_bare_class_constant_produces_reference(self):
        """``Foo::class`` emits a declaration reference to ``Foo``."""
        refs = _refs("<?php $x = Foo::class;")
        matches = [r for r in refs if r["target_name"] == "Foo"]
        assert len(matches) == 1
        assert matches[0]["kind"] == "reference"

    def test_casts_array_value_produces_reference(self):
        """The canonical Laravel FP: ``['col' => MyCast::class]`` references MyCast."""
        refs = _refs("<?php class W { protected $casts = ['col' => MyCast::class]; }")
        assert "MyCast" in _targets(refs)

    def test_qualified_left_hand_side_uses_simple_name(self):
        """``\\App\\Casts\\MyCast::class`` resolves to the simple name ``MyCast``
        (mirrors how ``_extract_new`` shortens qualified class names)."""
        refs = _refs("<?php class W { protected $casts = ['col' => \\App\\Casts\\MyCast::class]; }")
        assert "MyCast" in _targets(refs)
        # The fully-qualified string must NOT leak through as the target.
        assert "\\App\\Casts\\MyCast" not in _targets(refs)

    def test_dispatches_events_array_references_each_class(self):
        """``$dispatchesEvents`` maps to several ``::class`` values — each
        must produce its own reference."""
        refs = _refs(
            "<?php class M { protected $dispatchesEvents = ['saved' => Saved::class, 'deleted' => Deleted::class]; }"
        )
        targets = _targets(refs)
        assert "Saved" in targets
        assert "Deleted" in targets

    def test_self_static_parent_class_are_skipped(self):
        """``self::class`` / ``static::class`` / ``parent::class`` reference no
        external class (relative_scope), matching how ``_extract_scoped_call``
        skips self/static/parent."""
        for scope in ("self", "static", "parent"):
            refs = _refs(f"<?php class W {{ function f() {{ return {scope}::class; }} }}")
            assert refs == [], f"{scope}::class should emit no reference, got {refs}"

    def test_other_class_constant_does_not_reference_class(self):
        """Conservative firing: ``Foo::SOME_CONST`` (a normal class constant,
        not the magic ``::class``) must NOT emit a reference to ``Foo``."""
        refs = _refs("<?php $x = Foo::SOME_CONST;")
        assert "Foo" not in _targets(refs)
        assert refs == []

    def test_dynamic_scope_class_is_skipped(self):
        """``$obj::class`` has a dynamic (non-static-name) left-hand side and
        cannot resolve to a class name — no reference is emitted."""
        refs = _refs("<?php function f($obj) { return $obj::class; }")
        assert refs == []

    def test_normal_static_call_unchanged(self):
        """A regular ``Foo::bar()`` still yields its ``Foo.bar`` scoped-call
        reference and NO spurious bare ``Foo`` ``::class``-style reference."""
        refs = _refs("<?php Foo::bar();")
        targets = _targets(refs)
        assert "Foo.bar" in targets
        assert "Foo" not in targets  # the ::class handler must not fire here

    def test_no_edge_explosion_on_constant_heavy_code(self):
        """Constant-heavy code must not gain references from every
        ``X::CONST`` access — only genuine ``::class``, calls, and ``new``
        emit refs. Guards the high-blast-radius over-firing risk."""
        refs = _refs("<?php $a = A::X; $b = B::Y; $c = C::Z; Foo::bar(); new Baz();")
        targets = _targets(refs)
        # Only the real call + constructor produce refs; the three bare
        # class-constant accesses (A::X, B::Y, C::Z) produce none.
        assert "Foo.bar" in targets
        assert "Baz" in targets
        assert "A" not in targets
        assert "B" not in targets
        assert "C" not in targets


# ---------------------------------------------------------------------------
# End-to-end — index a PHP project; assert on edges + roam dead
# ---------------------------------------------------------------------------

# ``MyCast`` is referenced ONLY via a fully-qualified ``::class`` in a
# ``$casts`` array — deliberately WITHOUT a ``use`` import, so the ``::class``
# reference is the ONLY thing that can create an inbound edge to it. ``Ghost``
# is referenced nowhere.
_MYCAST_PHP = """
<?php
namespace App\\Casts;
class MyCast {
    public function get() { return 1; }
}
"""

_WIDGET_PHP = """
<?php
namespace App\\Models;
class Widget {
    protected $casts = ['col' => \\App\\Casts\\MyCast::class];
}
"""

_GHOST_PHP = """
<?php
namespace App\\Ghost;
class Ghost {
    public function unused() { return 2; }
}
"""


def _index_php_project(tmp_path):
    """Build + index a 3-class PHP project; return the project root."""
    proj = make_src_project(
        tmp_path,
        {
            "Casts/MyCast.php": _MYCAST_PHP,
            "Models/Widget.php": _WIDGET_PHP,
            "Ghost/Ghost.php": _GHOST_PHP,
        },
    )
    runner = CliRunner()
    old_cwd = __import__("os").getcwd()
    __import__("os").chdir(str(proj))
    try:
        result = runner.invoke(cli, ["index"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
    finally:
        __import__("os").chdir(old_cwd)
    return proj


def _class_id(conn, name: str) -> int | None:
    row = conn.execute("SELECT id FROM symbols WHERE name = ? AND kind = 'class'", (name,)).fetchone()
    return row["id"] if row else None


def _dead_class_names(runner) -> set[str]:
    """Names appearing in the dead-export findings (SAFE + REVIEW buckets)."""
    result = runner.invoke(cli, ["dead", "--json", "--detail"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    names: set[str] = set()
    for bucket in ("high_confidence", "low_confidence"):
        for finding in data.get(bucket) or []:
            value = finding.get("value", finding) if isinstance(finding, dict) else {}
            for key in ("name", "qualified_name"):
                if value.get(key):
                    names.add(value[key])
    return names


class TestClassConstOnlyReferenceIsNotDead:
    def test_fluent_class_reference_reaches_the_index_and_dead_command(self, tmp_path, monkeypatch):
        proj = make_src_project(
            tmp_path,
            {
                "Casts/MyCast.php": _MYCAST_PHP,
                "Ghost/Ghost.php": _GHOST_PHP,
                "Models/Widget.php": r"""<?php
namespace App\Models;
class Widget {
    public function render() {
        return app(\App\Casts\MyCast::class)
            ->decorate('Ghost::class')
            ->apply();
    }
}
""",
            },
        )
        monkeypatch.chdir(proj)
        runner = CliRunner()
        indexed = runner.invoke(cli, ["index"], catch_exceptions=False)
        assert indexed.exit_code == 0, indexed.output
        with open_db(readonly=True) as conn:
            edges = conn.execute(
                "SELECT s.name, e.kind, e.line FROM edges e JOIN symbols s ON s.id = e.source_id WHERE e.target_id = ?",
                (_class_id(conn, "MyCast"),),
            ).fetchall()
            assert [tuple(row) for row in edges] == [("render", "reference", 5)]
        dead = _dead_class_names(runner)
        assert "Ghost" in dead and "MyCast" not in dead

    def test_class_referenced_only_via_class_const_gains_inbound_edge(self, tmp_path):
        """tn — ``MyCast``, referenced ONLY via ``['col' => MyCast::class]``,
        now has an inbound edge (sourced from the ``Widget`` class where the
        ``::class`` appears). Pre-fix it had zero inbound edges and was a FP."""
        import os

        proj = _index_php_project(tmp_path)
        old_cwd = os.getcwd()
        os.chdir(str(proj))
        try:
            with open_db(readonly=True) as conn:
                mycast_id = _class_id(conn, "MyCast")
                widget_id = _class_id(conn, "Widget")
                assert mycast_id is not None, "MyCast class was not indexed"
                inbound = conn.execute(
                    "SELECT source_id FROM edges WHERE target_id = ?",
                    (mycast_id,),
                ).fetchall()
                assert len(inbound) >= 1, "MyCast still has no inbound edge (the ::class FP)"
                # Provenance: the edge originates at the ``Widget`` class — the
                # site of the ``::class`` reference — not from nowhere.
                assert widget_id in {r["source_id"] for r in inbound}

            runner = CliRunner()
            dead_names = _dead_class_names(runner)
            assert "MyCast" not in dead_names, "MyCast is still flagged dead despite the ::class reference"
        finally:
            os.chdir(old_cwd)


class TestGenuinelyUnreferencedClassStillDead:
    def test_unreferenced_class_has_no_inbound_edge_and_is_dead(self, tmp_path):
        """tp — ``Ghost`` is referenced nowhere: it must still have zero
        inbound edges and still be reported as a dead export. Guards against
        the ``::class`` handler over-firing."""
        import os

        proj = _index_php_project(tmp_path)
        old_cwd = os.getcwd()
        os.chdir(str(proj))
        try:
            with open_db(readonly=True) as conn:
                ghost_id = _class_id(conn, "Ghost")
                assert ghost_id is not None, "Ghost class was not indexed"
                inbound = conn.execute(
                    "SELECT COUNT(*) FROM edges WHERE target_id = ?",
                    (ghost_id,),
                ).fetchone()[0]
                assert inbound == 0, "genuinely-unreferenced Ghost gained a spurious inbound edge"

            runner = CliRunner()
            dead_names = _dead_class_names(runner)
            assert "Ghost" in dead_names, "genuinely-unreferenced Ghost is no longer detected as dead"
        finally:
            os.chdir(old_cwd)
