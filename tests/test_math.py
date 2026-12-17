"""Tests for roam algo (formerly math) -- algorithmic improvement detection.

Covers: catalog structure, AST signal extraction, detector functions,
CLI text/JSON output, filtering options, and backward compat alias.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))
from conftest import assert_json_envelope, invoke_cli, parse_json_output

# CI SIGBUS mitigation: this module's detector tests each build a full
# tree-sitter index (grammar mmaps + SQLite). Under pytest-xdist two such
# index builds running concurrently spike the runner's memory and trip
# "Fatal Python error: Bus error". The xdist_group (honored by the CI's
# ``--dist loadgroup``) pins every test here onto ONE worker so they run
# serially relative to each other — the concurrent-build spike can't form.
pytestmark = pytest.mark.xdist_group("grammar_heavy")

# ============================================================================
# Catalog tests
# ============================================================================


class TestAvoidMaterialization:
    @pytest.mark.parametrize(
        "task,report,source",
        [
            ("avoid-materialization", "operation_scan", "def score(s: str):\n    return s.split(':')[0]\n"),
            (
                "repeated-lookup",
                "lookup_scan",
                "def score(keys, rows):\n    for key in keys:\n"
                "        emit(next((row for row in rows if row.id == key), None))\n",
            ),
        ],
    )
    def test_skip_changed_source_before_binding_owner(self, project_factory, task, report, source):
        import os

        proj = project_factory({"left.py": source, "right.py": source})
        args = ["algo", "--task", task, "--limit", "0"]

        def scan():
            return parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")

        assert len(scan()["findings"]) == 2
        path = proj / "left.py"
        stamp = path.stat()
        path.write_bytes(path.read_bytes().replace(b"score", b"price"))
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        stale = scan()
        assert [f["location"].split(":")[0] for f in stale["findings"]] == ["right.py"]
        summary = stale["summary"]
        assert summary["partial_success"] and "roam index" in summary["verdict"]
        assert summary[report]["stale_files"] == 1 and summary[report]["files_checked"] == 1
        raw = invoke_cli(CliRunner(), ["--sarif", *args], cwd=proj)
        run = json.loads(raw.stdout)["runs"][0]
        assert len(run["results"]) == 1 and "roam index" in json.dumps(run["invocations"])
        assert invoke_cli(CliRunner(), ["index", "--force"], cwd=proj).exit_code == 0
        fresh = scan()
        assert not fresh["summary"]["partial_success"]
        assert {f["symbol_name"] for f in fresh["findings"]} == {"price", "score"}

    def test_exact_operands_and_receiver_evidence(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "cost.py": """\
def score(xs, ys):
    a = set(xs)
    b = {v for v in ys}
    overlap = len(a & b)
    size = len(a | b)
    return overlap / size if size else 0

def ratio(a: set[str], b: set[str]):
    return len(a & b) / len(a | b)

def first(s: str):
    return s.split(':')[0], s.split('::')[0]
""",
                "skip.py": """\
def gaps(a: set, b: set, c: set):
    k = len(a & b)
    b.clear()
    n = len(a | b)
    return len(a & b) / len(a | c), n, k

def unrelated(a, b):
    return len(a & b) / len(a | b)

def custom(a: set, b: set, len):
    return len(a & b) / len(a | b)

def rebound(a: set, b: set, other):
    a = other
    return len(a & b) / len(a | b)

def changed(a: set, b: set):
    a = len(a & b)
    n = len(a | b)
    return n

def controls(name: str, other, sep):
    return (name.split()[0], name.split(sep)[0], name.split('')[0],
            name.split('aa')[-1], name.split(':', 1)[0], other.split(':')[0],
            name.split(':')[False], name.split(':')[0:1])

def hidden(name: str):
    name = get_custom()
    return name.split(':')[0]
""",
                "shadow.py": """\
set = custom
def ratio(xs, ys):
    a, b = set(xs), set(ys)
    return len(a & b) / len(a | b)
""",
            }
        )
        args = ["algo", "--task", "avoid-materialization", "--limit", "0"]

        def scan(*extra):
            result = invoke_cli(CliRunner(), [*args, *extra], cwd=proj, json_mode=True)
            return parse_json_output(result, "algo")

        data = scan()
        assert data["summary"]["operation_scan"]["files_checked"] == 3
        assert not data["summary"]["partial_success"]
        hits = data["findings"]
        assert sorted(f["location"] for f in hits) == ["cost.py:12"] * 2 + ["cost.py:5", "cost.py:9"]
        assert all(f["review_only"] and not f["suggested_way"] for f in hits)
        sizes = [f for f in hits if f["evidence"]["operation"]["kind"] == "union_size"]
        assert len(sizes) == 2 and all("len(a) + len(b)" in f["tip"] for f in sizes)
        fields = [f for f in hits if f["evidence"]["operation"]["kind"] == "first_field"]
        assert len(fields) == 2 and all(f["evidence"]["operation"]["limit"] == 1 for f in fields)
        baseline = proj / "baseline.json"
        baseline.write_text(json.dumps({"findings": sizes + fields[:1]}), encoding="utf-8")
        (new,) = scan("--since", str(baseline))["findings"]
        assert new["evidence"]["operation"] == fields[1]["evidence"]["operation"]
        result = invoke_cli(CliRunner(), ["--sarif", *args], cwd=proj)
        results = json.loads(result.output)["runs"][0]["results"]
        assert len(results) == 4 and all(r["properties"]["operation"] and "fixes" not in r for r in results)
        assert len({r["partialFingerprints"]["roamFindingFingerprint/v1"] for r in results}) == 4
        empty = scan("--path", "skip.py")
        assert empty["summary"]["operation_scan"]["files_selected"] == 1 and not empty["findings"]
        assert "filters" in empty["summary"]["verdict"]
        from roam.catalog import python_idioms
        from roam.catalog.detectors import run_detectors
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert "avoid-materialization" not in run_detectors(conn, return_meta=True)[1]["detector_metadata"]
        read = python_idioms._file_text

        def malformed(conn, fid, **kwargs):
            source = read(conn, fid, **kwargs)
            return "def split(" if source and "def gaps" in source else source

        monkeypatch.setattr(python_idioms, "_file_text", malformed)
        broken = scan()
        assert broken["summary"]["partial_success"] and len(broken["findings"]) == 4
        assert broken["summary"]["operation_scan"]["unparsed"] == 1
        assert "incomplete" in broken["summary"]["verdict"].lower()

    def test_first_field_limits_depend_on_the_language(self, project_factory):
        proj = project_factory(
            {
                "sample.ts": """\
export function head(s: string) { return s.split(':')[0] }
""",
                "Fields.php": """<?php
function head(string $s) { return explode('::', $s)[0]; }
function skip($s, $sep, $obj) {
    return [explode(':', $s, 2)[0], explode($sep, $s)[0], explode('', $s)[0],
            $obj->explode(':', $s)[0], explode(':', $s)[1], explode("$sep", $s)[0]];
}
""",
                "Alias.php": """<?php
use function Vendor\\cut as explode;
function custom($s) { return explode(':', $s)[0]; }
""",
                "Imported.php": """<?php
use function Vendor\\explode;
function custom($s) { return explode(':', $s)[0]; }
""",
                "Upper.php": """<?php
function head($value) { return EXPLODE(':', $value)[0]; }
""",
            }
        )
        args = ["algo", "--task", "avoid-materialization"]
        data = parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")
        assert not data["summary"]["partial_success"]
        assert {f["location"]: f["evidence"]["operation"]["limit"] for f in data["findings"]} == {
            "sample.ts:1": 1,
            "Fields.php:2": 2,
            "Upper.php:2": 2,
        }
        text = invoke_cli(CliRunner(), args, cwd=proj).output
        assert "split(sep, 1)[0]" in text and "explode($sep, $s, 2)[0]" in text
        assert "Fix:" not in text

    def test_baseline_and_sarif_reopen_changed_operations(self, project_factory, tmp_path):
        def project(sep, right):
            return project_factory(
                {
                    "head.py": f"def head(s: str): return s.split('{sep}')[0]\n",
                    "head.ts": f"function head(s: string) {{ return s.split('{sep}')[0] }}\n",
                    "Head.php": f"<?php\nfunction head($s) {{ return explode('{sep}', $s)[0]; }}\n",
                    "ratio.py": f"def ratio(a: set, b: set, c: set): return len(a & {right}) / len(a | {right})\n",
                    "same.py": "def same(s: str): return s.split('unchanged')[0]\n",
                }
            )

        before, after = project("alpha_marker", "b"), project("bravo_marker", "c")
        args = ["algo", "--task", "avoid-materialization", "--limit", "0"]

        def scan(repo, *extra):
            result = invoke_cli(CliRunner(), [*args, *extra], cwd=repo, json_mode=True)
            data = parse_json_output(result, "algo")
            assert not data["summary"]["partial_success"]
            assert "_marker" not in result.stdout
            return data["findings"]

        baseline = tmp_path / "baseline.json"
        old = scan(before)
        assert len(old) == 5
        baseline.write_text(json.dumps({"findings": old}), encoding="utf-8")
        assert not scan(before, "--since", str(baseline))
        changed = scan(after, "--since", str(baseline))
        assert {f["location"] for f in changed} == {"head.py:1", "head.ts:1", "Head.php:2", "ratio.py:1"}

        def fingerprints(repo):
            result = invoke_cli(CliRunner(), ["--sarif", *args], cwd=repo)
            assert "_marker" not in result.stdout
            rows = json.loads(result.stdout)["runs"][0]["results"]
            assert len(rows) == 5
            return [r["partialFingerprints"] for r in rows]

        prev, current = fingerprints(before), fingerprints(after)
        for key in ("primaryLocationLineHash", "roamFindingFingerprint/v1"):
            assert len({r[key] for r in prev} & {r[key] for r in current}) == 1

        # A baseline made before separator evidence existed cannot close first-field reviews.
        for f in old:
            f["evidence"]["operation"].pop("separator_digest", None)
        baseline.write_text(json.dumps({"findings": old}), encoding="utf-8")
        assert len(scan(before, "--since", str(baseline))) == 4

    def test_set_advice_never_overwrites_an_operand(self):
        from roam.catalog.detectors import _operation_advice, _operation_sites

        source = "def score(overlap: set, b: set): return len(overlap & b) / len(overlap | b)"
        ((_, _, detail),) = _operation_sites(source, "python")
        _, tip, _ = _operation_advice(detail, "python")
        assert "overlap =" not in tip and "len(overlap) + len(b)" in tip

    def test_one_hop_set_factory_and_rebound_control(self):
        from roam.catalog.detectors import _operation_sites

        source = """\
def parts(s):
    return {t for t in s.split('-') if t}

def match(x, y):
    a = parts(x)
    b = parts(y)
    common = len(a & b)
    count = len(a | b)
    return common, count
"""
        ((line, _, detail),) = _operation_sites(source, "python")
        assert line == 8 and detail["basis"] == ["set_factory", "set_factory"]
        assert not list(_operation_sites(source + "\nparts = external\n", "python"))
        assert not list(_operation_sites(source.replace("match(x, y)", "match(x, y, parts)"), "python"))
        assert not list(
            _operation_sites(source.replace("return {t", "if not s: return other\n    return {t"), "python")
        )


class TestFirstResult:
    def test_import_alias_binding_and_separate_calls_on_same_line(self, project_factory):
        proj = project_factory(
            {
                "pkg/ordering.py": "def rank(xs):\n    return sorted(xs)\n",
                "pkg/alias.py": """\
from pkg.ordering import rank as order

def pick(a, b):
    return order(a)[0], order(b)[0]

@register
def preview(xs):
    return order(xs)[:5]

def shadow(xs, order):
    return order(xs)[0]
""",
                "unrelated.py": """\
def rank(rows):
    return sorted(rows)

def delayed(xs):
    answer = rank(xs)
    def child(answer):
        return answer[0]
    return child(xs)

def fake(rows, sorted=list):
    return sorted(rows)

def rebound(xs):
    return sorted(xs)

rebound = list

def use(xs):
    return fake(xs)[0], rebound(xs)[0]
""",
                "overridden.py": """\
from pkg.ordering import rank as order
order = list

def pick_again(xs):
    return order(xs)[0]
""",
                "builtin.py": """\
sorted = list

def rank(xs):
    return sorted(xs)

def caller(xs):
    return rank(xs)[0]
""",
            }
        )

        def scan(*extra):
            args = ["algo", "--task", "py-first-result", *extra]
            return parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")

        hits = scan()["findings"]
        assert [f["location"] for f in hits] == ["pkg/alias.py:4"] * 2
        details = [hit["evidence"]["result_use"] for hit in hits]
        assert all(d["producer"] == "pkg/ordering.py:1" for d in details)
        assert all(d["observed_uses"] == {"first": 2, "prefix": 1} for d in details)
        assert len({d["column"] for d in details}) == 2
        baseline = proj / "baseline.json"
        baseline.write_text(json.dumps({"findings": hits[:1]}), encoding="utf-8")
        (new,) = scan("--since", str(baseline))["findings"]
        assert new["evidence"]["result_use"]["column"] == details[1]["column"]
        filtered = scan("--confidence", "high")
        assert not filtered["findings"] and "filters" in filtered["summary"]["verdict"]
        args = ["--sarif", "algo", "--task", "py-first-result"]
        results = json.loads(invoke_cli(CliRunner(), args, cwd=proj).output)["runs"][0]["results"]
        for key in ("primaryLocationLineHash", "roamFindingFingerprint/v1"):
            assert len({r["partialFingerprints"][key] for r in results}) == 2

    def test_compare_call_sites_without_changing_shared_result(self, project_factory):
        proj = project_factory(
            {
                "choices.py": """\
def rank(rows):
    return sorted(rows, key=lambda x: x.score)

def pick(rows):
    ranked = rank(rows)
    if not ranked:
        return None
    return ranked[0]

def preview(rows):
    return rank(rows)[:5]

def need_both(rows):
    full = rank(rows)
    first = full[0]
    return first, full

def strict(rows):
    return rank(rows)[0]

def shadow(rank, rows):
    return rank(rows)[0]

def passthrough(rows):
    return rows

def unrelated(rows):
    return passthrough(rows)[0]
"""
            }
        )
        args = ["algo", "--task", "py-first-result"]
        report = parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")
        assert not report["summary"]["partial_success"]
        findings = report["findings"]
        assert {f["location"] for f in findings} == {"choices.py:5", "choices.py:19"}
        assert all(f["review_only"] and not f["suggested_way"] for f in findings)
        details = {f["symbol_name"]: f["evidence"]["result_use"] for f in findings}
        assert details["pick"]["empty"] == "guarded"
        assert details["strict"]["empty"] == "unguarded"
        assert details["pick"]["producer"] == "choices.py:1"
        assert details["pick"]["link"] == "indexed_call"
        assert details["pick"]["observed_uses"] == {"first": 2, "prefix": 1, "other": 1}
        assert details["pick"]["other_example"] == "choices.py:11"
        assert "choices.py:1" in invoke_cli(CliRunner(), args, cwd=proj).output
        sarif = json.loads(invoke_cli(CliRunner(), ["--sarif", *args], cwd=proj).output)
        results = sarif["runs"][0]["results"]
        assert len(results) == 2 and all(r["properties"]["result_use"] and "fixes" not in r for r in results)

    def test_import_evidence_scope_and_incomplete_input(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "ranks.py": "def choose(items):\n    return sorted(items)\n",
                "other/ranks.py": "def choose(items):\n    return sorted(items, reverse=True)\n",
                "consume.py": """\
try:
    import ranks
except ImportError:
    from . import ranks

def take(xs):
    rows = ranks.choose(xs)
    return rows[0] if rows else None

def other(ranks, xs):
    return ranks.choose(xs)[0]

def delayed(xs):
    rows = ranks.choose(xs)
    def keep():
        return rows
    return rows[0]

def unbound(xs, external):
    return external.choose(xs)[0]
""",
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import run_detectors
        from roam.db.connection import open_db

        with open_db(readonly=False, project_root=proj) as conn:
            conn.execute("DELETE FROM edges")
            conn.commit()
            assert "py-first-result" not in run_detectors(conn, return_meta=True)[1]["detector_metadata"]

        def scan(*extra):
            args = ["algo", "--task", "py-first-result", *extra]
            return parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")

        data = scan()
        (hit,) = data["findings"]
        detail = hit["evidence"]["result_use"]
        assert hit["symbol_name"] == "take" and detail["link"] == "sibling_import"
        assert detail["producer"] == "ranks.py:1" and detail["empty"] == "guarded"
        assert hit["confidence"] == "low"
        scoped = scan("--path", "consume.py")
        assert not scoped["findings"] and "scope" in scoped["summary"]["verdict"].lower()
        assert scoped["summary"]["result_use_scan"]["files_checked"] == 1
        from roam.catalog import python_idioms

        original = python_idioms._file_text

        def missing(conn, file_id):
            text = original(conn, file_id)
            return None if text and "reverse=True" in text else text

        monkeypatch.setattr(python_idioms, "_file_text", missing)
        incomplete = scan()
        assert incomplete["summary"]["partial_success"] and len(incomplete["findings"]) == 1
        assert incomplete["summary"]["result_use_scan"]["unreadable"] == 1
        assert "incomplete" in incomplete["summary"]["verdict"].lower()


class TestScanReview:
    def test_limit_counts_suppression_on_the_returned_page(self, project_factory):
        proj = project_factory(
            {
                "report.py": "".join(
                    f"def scan{i}(text, pat):\n"
                    "    for m in pat.finditer(text):\n"
                    '        yield text.count("\\n", 0, m.start())  # roam: ignore-math[py-prefix-recount]\n'
                    for i in range(3)
                )
            }
        )
        args = ["algo", "--task", "py-prefix-recount", "--limit", "1"]
        report = parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")
        summary = report["summary"]
        assert summary["total"] == len(report["findings"]) == 1
        assert summary["unsuppressed_total"] == 0 and summary["suppressed_count"] == 1
        assert summary["total_before_limit"] == summary["suppressed_before_limit"] == 3
        assert summary["truncated"] and "1 of 3" in summary["verdict"]

    def test_prefix_recount_requires_the_same_match_and_input(self, project_factory):
        proj = project_factory(
            {
                "report.py": r"""
def lines(text, pattern):
    out = []
    for m in pattern.finditer(text):
        out.append(text[:m.start()].count("\n") + 1)
    return out

def twice(raw, patterns):
    for pattern in patterns:
        yield from (raw.count("\n", 0, match.start()) for match in pattern.finditer(raw))

def as_bytes(body):
    return [body.count(b"\n", 0, m.start()) for m in re.finditer(rb"x", body)]

def unrelated(text, other, pattern, last):
    pos = 0
    for m in pattern.finditer(text):
        other.count("\n", 0, m.start())
        text[:last.start()].count("\n")
        text.count("\n", pos, m.start())
        text.count("x", 0, m.start())
        text[:m.start():2].count("\n")
        pos = m.start()
    return text.count("\n", 0, m.start())

def reassigned(text, pattern):
    for m in pattern.finditer(text):
        text = new_text()
        text.count("\n", 0, m.start())

def inner(text, pattern):
    for m in pattern.finditer(text):
        def delayed():
            return text.count("\n", 0, m.start())
""",
                "other.py": r"""def report(text, pat):
    for match in pat.finditer(text):
        print(text[:match.start()].count("\n"))
""",
            }
        )
        args = ["algo", "--task", "py-prefix-recount", "--path", "report.py"]
        result = invoke_cli(CliRunner(), args, cwd=proj, json_mode=True)
        assert result.exit_code == 0, result.output
        data = parse_json_output(result, "algo")
        assert not data["summary"]["partial_success"]
        hits = data["findings"]
        assert {f["location"] for f in hits} == {"report.py:5", "report.py:10", "report.py:13"}
        assert len(hits) == 3
        assert {f["evidence"]["prefix_scan"]["form"] for f in hits} == {"slice", "range"}
        assert all(f["review_only"] and "reset" in f["tip"].lower() for f in hits)
        assert all("previous" in f["fix"] and "start" in f["fix"] for f in hits)
        limited = invoke_cli(CliRunner(), [*args, "--limit", "1"], cwd=proj, json_mode=True)
        summary = parse_json_output(limited, "algo")["summary"]
        assert "1 of 3" in summary["verdict"] and summary["total_before_limit"] == 3
        report = json.loads(invoke_cli(CliRunner(), ["--sarif", *args], cwd=proj).output)
        results = report["runs"][0]["results"]
        assert len(results) == 3
        assert all(r["properties"]["prefix_scan"] and "fixes" not in r for r in results)

    def test_front_insert_does_not_claim_pop_or_mapping(self, project_factory):
        proj = project_factory(
            {
                "work.py": """\
def drain(items):
    queue = list(items)
    while queue:
        yield queue.pop(0)

def zero_key(items):
    d = {0: 1}
    for item in items:
        d.pop(0)

def unrelated_insert(items):
    d = {0: 1}
    out = []
    for item in items:
        d.pop(0)
        out.insert(3, item)

def prepend(items):
    out = []
    for item in items:
        out.insert(0, item)
    return out
"""
            }
        )
        result = invoke_cli(CliRunner(), ["algo", "--task", "list-prepend"], cwd=proj, json_mode=True)
        (hit,) = parse_json_output(result, "algo")["findings"]
        assert hit["symbol_name"] == "prepend"


class TestSelectionReview:
    """A sort by itself cannot tell us which values a caller needs."""

    def test_vue_sort_covers_computed_and_component_callbacks_but_excludes_template(self, project_factory):
        proj = project_factory(
            {
                "Ranking.vue": """\
<script setup lang="ts">
const latest = computed(() => {
    const sorted = [...rows.value].sort(byRank)
    return sorted[0] ?? null
})
watch(rows, () => {
    listen(entries => {
        const winner = entries.filter(row => row.visible).sort(bySize)[0]
        render(winner)
    })
})
</script>
<template><p>{{ rows.sort(byTime)[0] }}</p></template>
<!-- <script>const cached = rows.sort()[0]</script> -->
""",
                "outside.ts": "export const best = items.toSorted()[0]\n",
            }
        )
        args = ["algo", "--task", "sort-to-select", "--limit", "0"]
        report = parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")
        assert not report["summary"]["partial_success"]
        assert sorted((h["location"], h["symbol_name"]) for h in report["findings"]) == [
            ("Ranking.vue:3", "latest"),
            ("Ranking.vue:8", "Ranking"),
            ("outside.ts:1", "best"),
        ]
        scoped = invoke_cli(CliRunner(), [*args, "--path", "Ranking.vue"], cwd=proj, json_mode=True)
        hits = parse_json_output(scoped, "algo")["findings"]
        assert sorted(h["location"] for h in hits) == ["Ranking.vue:3", "Ranking.vue:8"]
        assert all(any(line["is_match"] for line in h["evidence"]["context_lines"]) for h in hits)

    def test_javascript_sort_nested_ownership_and_mixed_consumers(self, project_factory):
        proj = project_factory(
            {
                "nested.ts": """\
function outer(rows) {
    function inner(xs) {
        return xs.sort().pop()!
    }
    return inner(rows)
}
function compare(xs, ys) {
    const sorted = xs.sort()
    return sorted[ys.length - 1]
}
function both(xs) {
    const sorted = xs.sort()
    const first = sorted[0]
    return {first, sorted}
}
function other(xs) {
    const sorted = xs.sort()
    return (() => sorted[0])()
}
function take(xs) {
    return xs.sort().slice(1, 3)
}
class Ranker {
    rank(rows: string[]) { return rows.toSorted().at(-1) }
}
"""
            }
        )
        args = ["algo", "--task", "sort-to-select", "--limit", "0"]
        report = parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")
        assert not report["summary"]["partial_success"]
        hits = sorted(report["findings"], key=lambda hit: hit["symbol_line"])
        assert [f["location"] for f in hits] == ["nested.ts:3", "nested.ts:24"]
        # Some extractors only index the enclosing function. Prefer the
        # narrowest indexed range, never report the same source call twice.
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            owner = conn.execute(
                "SELECT id FROM symbols WHERE kind IN ('function', 'method') "
                "AND line_start <= 3 AND line_end >= 3 ORDER BY line_end - line_start LIMIT 1"
            ).fetchone()
        assert hits[0]["symbol_id"] == owner[0]
        assert [f["evidence"]["selection"]["access"] for f in hits] == ["pop", "at"]
        assert "removal" in hits[0]["tip"]

    def test_javascript_sort_uses_the_actual_receiver_and_keeps_stable_ties(self, project_factory):
        proj = project_factory(
            {
                "choices.ts": """\
function all(rows: number[][]) {
    return rows.sort((a, b) => a[0] - b[0])
}
function unrelated(rows, labels) {
    rows.sort()
    return labels[0]
}
function keepBoth(rows) {
    const ordered = rows.sort()
    return [ordered[0], ordered]
}
function top(rows: string[], count: number) {
    return rows.sort((a, b) => b.length - a.length).slice(0, count)
}
function last(rows: string[]) {
    const ordered = [...rows].sort((a, b) => a.localeCompare(b))
    return ordered[ordered.length - 1] ?? ''
}
function negativeProperty(rows) {
    return rows.sort()[-1]
}
function replace(rows) {
    rows.sort()[0] = 4
}
function comment(rows) {
    return "rows.sort()[0]"
}
function first(rows) {
    rows.sort()
    return rows[0]
}
""",
                "same.js": "function ends(a, b) { return [a.toSorted()[0], b.sort().at(-1)] }\n",
                "List.vue": """\
<script setup lang="ts">
function full(rows) {
    return [...rows].sort((a, b) => String(a[1]).localeCompare(String(b[1])))
}
function observe(rows) {
    return rows.map(items => items.filter(x => x.active)
        .sort((a, b) => b.height - a.height)[0])
}
</script>
<template><p>rows.sort()[0]</p></template>
""",
            }
        )
        args = ["algo", "--task", "sort-to-select", "--limit", "0"]
        report = parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")
        assert not report["summary"]["partial_success"]
        hits = report["findings"]
        assert sorted(f["location"] for f in hits) == [
            "List.vue:7",
            "choices.ts:13",
            "choices.ts:16",
            "choices.ts:29",
            "same.js:1",
            "same.js:1",
        ]
        detail = {f["location"]: f["evidence"]["selection"] for f in hits}
        assert detail["choices.ts:13"]["position"] == "prefix"
        assert detail["choices.ts:16"]["position"] == "last"
        assert detail["choices.ts:29"]["position"] == "first"
        assert detail["List.vue:7"]["in_place"] and detail["List.vue:7"]["comparator"]
        ends = [f["evidence"]["selection"] for f in hits if f["location"] == "same.js:1"]
        assert [(s["position"], s["in_place"], s.get("occurrence", 1)) for s in ends] == [
            ("first", False, 1),
            ("last", True, 2),
        ]
        for hit in hits:
            assert hit["review_only"] and not hit["suggested_way"]
            assert hit["evidence"]["selection"]["candidate"] is None
            assert "ties" in hit["fix"] and "undefined" in hit["fix"]

    def test_require_the_named_result_to_have_one_local_use(self, project_factory):
        proj = project_factory(
            {
                "owned.py": """\
def need_all(xs):
    ordered = sorted(xs)
    first = ordered[0]
    return first, ordered

def different_binding(xs, ys):
    ordered = sorted(xs)
    return (lambda ordered: ordered[0])(ys)

def just_one(xs):
    ordered = sorted(xs)
    first = ordered[0]
    return first
"""
            }
        )
        result = invoke_cli(CliRunner(), ["algo", "--task", "sort-to-select"], cwd=proj, json_mode=True)
        assert [f["location"] for f in parse_json_output(result, "algo")["findings"]] == ["owned.py:11"]

    def test_same_line_selections_survive_baseline_and_sarif(self, project_factory):
        proj = project_factory({"two.py": "def ends(xs, ys):\n    return sorted(xs)[0], sorted(ys)[-1]\n"})
        args = ["algo", "--task", "sort-to-select"]
        result = invoke_cli(CliRunner(), args, cwd=proj, json_mode=True)
        findings = parse_json_output(result, "algo")["findings"]
        assert len(findings) == 2
        baseline = proj / "since.json"
        baseline.write_text(json.dumps({"findings": findings[:1]}), encoding="utf-8")
        delta = invoke_cli(CliRunner(), [*args, "--since", str(baseline)], cwd=proj, json_mode=True)
        (added,) = parse_json_output(delta, "algo")["findings"]
        assert added["evidence"]["selection"]["position"] == "last"
        sarif = json.loads(invoke_cli(CliRunner(), ["--sarif", *args], cwd=proj).output)
        results = sarif["runs"][0]["results"]
        assert all(r["properties"]["review_only"] for r in results)
        for key in ("primaryLocationLineHash", "roamFindingFingerprint/v1"):
            assert len({r["partialFingerprints"][key] for r in results}) == 2

    def test_select_through_projection_and_ignore_unrelated_reads(self, project_factory):
        proj = project_factory(
            {
                "labels.py": """\
def label(names):
    names.sort(key=lambda pair: pair[0])
    title = names[0][1].lower()
    return title

def all_names(names):
    names.sort()
    result = names[0], names
    return result

def mixed(names):
    names.sort()
    return names[0], names[-1]
"""
            }
        )
        result = invoke_cli(CliRunner(), ["algo", "--task", "sort-to-select"], cwd=proj, json_mode=True)
        (hit,) = parse_json_output(result, "algo")["findings"]
        assert hit["location"] == "labels.py:2"
        assert hit["evidence"]["selection"]["in_place"]

    def test_mixed_file_and_unresolved_reads_require_receiver_evidence(self, project_factory):
        proj = project_factory(
            {
                "mixed.py": """\
def mixed(paths, labels):
    out = []
    for path in paths:
        out.append((labels.get(path), path.find("."), open(path).read()))
    return out

def unresolved(ids):
    out = []
    for key in ids:
        out.append(get(key))
    return out
"""
            }
        )
        args = ["algo", "--task", "io-in-loop"]
        data = parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")
        assert len(data["findings"]) == 2
        for hit in data["findings"]:
            assert hit["review_only"] and not hit["suggested_way"]
            assert "receiver" in hit["reason"] and "fetch_many" not in str(hit)
        assert "file" in next(f["tip"] for f in data["findings"] if f["symbol_name"].endswith("mixed"))

    def test_file_io_has_no_database_template(self, project_factory):
        proj = project_factory(
            {
                "folder.py": """\
def picture(paths):
    out = {}
    for path in paths:
        out[path] = open(path, 'rb').read()
    return out
"""
            }
        )
        args = ["algo", "--task", "io-in-loop", "--limit", "0"]
        data = parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")
        (hit,) = data["findings"]
        assert not data["summary"]["truncated"]
        assert hit["review_only"] and not hit["suggested_way"]
        assert "file" in hit["tip"] and "fetch_many" not in hit["fix"]
        assert "batch-query" not in str(hit)
        output = invoke_cli(CliRunner(), args, cwd=proj).output
        assert "N+1" not in output and "WHERE IN" not in output
        sarif = json.loads(invoke_cli(CliRunner(), ["--sarif", *args], cwd=proj).output)
        (result,) = sarif["runs"][0]["results"]
        assert "fixes" not in result and "file" in result["message"]["text"]

    def test_require_the_actual_consumer(self, project_factory):
        proj = project_factory(
            {
                "report.py": """\
def histogram(rows, options):
    counts = {s: rows.count(s) for s in sorted(set(rows))}
    return counts, options[0]

def display(items):
    items.sort()
    for x in items:
        print(x)
    return items[0]

def shadows(sorted, items):
    return sorted(items)[0]

def unrelated(items, other):
    items.sort()
    return other[0]

def doc():
    return "sorted(items)[0]"

def keep_all(items):
    return sorted(items)[:]

def outer(items):
    def inner():
        return sorted(items)[0]
    return inner

def actual(items):
    log(sorted(items))
    return sorted(items, key=lambda x: (x.rank, x.id))[0]
"""
            }
        )
        result = invoke_cli(CliRunner(), ["algo", "--task", "sort-to-select"], cwd=proj, json_mode=True)
        data = parse_json_output(result, "algo")
        assert not data["summary"]["partial_success"]
        assert {f["location"] for f in data["findings"]} == {"report.py:26", "report.py:31"}
        assert len(data["findings"]) == 2

    def test_selection_advice_survives_cli_and_sarif(self, project_factory):
        proj = project_factory(
            {
                "rank.py": """\
def first(xs):
    return sorted(xs)[0]

def last(xs):
    return sorted(xs, key=lambda x: x[0])[-1]

def second(xs):
    return sorted(xs)[1]

def mutating(xs):
    xs.sort()
    return xs[0]

def descending(xs):
    return sorted(xs, reverse=True)[0]

def page(xs, k):
    return sorted(xs)[:k]

def varying(xs, desc):
    return sorted(xs, reverse=desc)[-1]

def assigned(xs):
    ordered = sorted(xs, reverse=True)
    return ordered[-1]
"""
            }
        )
        args = ["algo", "--task", "sort-to-select", "--max-per-task", "20"]
        result = invoke_cli(CliRunner(), args, cwd=proj, json_mode=True)
        data = parse_json_output(result, "algo")
        assert "Review" in data["summary"]["verdict"]
        by_name = {f["symbol_name"]: f for f in data["findings"]}
        assert len(by_name) == 8
        sel = {name: f["evidence"]["selection"] for name, f in by_name.items()}
        assert sel["first"]["candidate"] == "min"
        assert "IndexError" in by_name["first"]["fix"] and "ValueError" in by_name["first"]["fix"]
        assert sel["descending"]["candidate"] == "max"
        assert sel["last"]["keyed"] and sel["last"]["position"] == "last"
        assert "last" in by_name["last"]["tip"] and "first" in by_name["last"]["tip"]
        assert sel["second"]["position"] == "interior" and sel["second"]["index"] == 1
        assert sel["mutating"]["in_place"] and "input" in by_name["mutating"]["fix"]
        assert sel["varying"]["reverse"] is None
        assert sel["assigned"]["candidate"] == "min"
        assert sel["page"]["candidate"] == "heapq.nsmallest"
        assert "negative" in by_name["page"]["fix"]
        for name in ("mutating", "second", "varying"):
            assert sel[name]["candidate"] is None
            assert by_name[name]["suggested_way"] != "direct-select"
        for f in by_name.values():
            assert f["tip"] in f["evidence_path"]
            assert "best = min(items)" not in f["fix"]
        text = invoke_cli(CliRunner(), args, cwd=proj).output
        assert "Better:" not in text and "Fix:" not in text
        assert by_name["mutating"]["fix"] in text and by_name["second"]["tip"] in text
        sarif = json.loads(invoke_cli(CliRunner(), ["--sarif", *args], cwd=proj).output)
        results = sarif["runs"][0]["results"]
        assert len(results) == 8
        assert all("fixes" not in r for r in results)
        assert all(r["properties"]["selection"]["position"] for r in results)
        assert any("IndexError" in r["message"]["text"] for r in results)
        assert "Prefer direct-select" not in str(sarif)

    def test_runtime_changes_priority_only(self, project_factory):
        from roam.db.connection import open_db

        proj = project_factory({"rank.py": "def best(xs):\n    return sorted(xs)[-1]\n"})

        def query(*extra):
            result = invoke_cli(CliRunner(), ["algo", "--task", "sort-to-select", *extra], cwd=proj, json_mode=True)
            data = parse_json_output(result, "algo")
            assert not data["summary"]["partial_success"]
            return data["findings"]

        (cold,) = query()
        with open_db(readonly=False, project_root=proj) as conn:
            conn.execute(
                "INSERT INTO runtime_stats (symbol_id, symbol_name, trace_source, call_count, p99_latency_ms) "
                "SELECT id, name, 'generic', 6000, 900 FROM symbols WHERE name='best'"
            )
            conn.commit()
        (hot,) = query()
        assert hot["impact_score"] > cold["impact_score"]
        assert cold["confidence"] == hot["confidence"] != "high"
        assert hot["tip"] == cold["tip"]
        assert query("--confidence", "high") == []


class TestCatalog:
    """Validate the universal catalog data structure."""

    def test_catalog_has_entries(self):
        from roam.catalog.tasks import CATALOG

        # T3 added serial-await-loop; X1-X5 added async-blocking-sleep,
        # broad-except-swallow, spread-accumulator, defer-in-loop;
        # X13 added chained-collection-walk; Z1/Z2/Z5 added useeffect-
        # missing-deps, dangerous-eval, unremoved-event-listener → 32.
        # added async-fire-and-forget-task,
        # async-nested-run → 34.
        # The shared CATALOG now also hosts super-optimizer families
        # (agent-opt, observability-opt, ...) tagged with a ``family`` key; the
        # math invariant counts only the algorithm-family tasks — those with NO
        # ``family`` tag. Generic so each new family is excluded for free.
        math_tasks = {tid for tid, t in CATALOG.items() if not t.get("family")}
        # Includes both opt-in cross-language collection reviews.
        assert len(math_tasks) == 36, f"Expected 36 algorithm-family tasks, got {len(math_tasks)}"

    def test_detector_registry_covers_catalog(self):
        from roam.catalog.detectors import _MATH_DETECTORS
        from roam.catalog.tasks import CATALOG

        # Super-optimizer family tasks (agent-opt, observability-opt, ...) have
        # their own family-local detectors and are not run by ``_MATH_DETECTORS``.
        # Every non-family catalog task has exactly one built-in detector wired
        # in ``_MATH_DETECTORS`` (the 11 detectors dropped by the dead-code
        # autopilot removals were re-wired alongside their restored bodies).
        math_task_keys = {tid for tid, t in CATALOG.items() if not t.get("family")}
        detector_tasks = {task_id for task_id, _way_id, _fn in _MATH_DETECTORS}
        assert detector_tasks == math_task_keys

    def test_all_tasks_have_required_fields(self):
        from roam.catalog.tasks import CATALOG

        for task_id, task in CATALOG.items():
            assert "name" in task, f"{task_id} missing name"
            assert "category" in task, f"{task_id} missing category"
            assert "ways" in task, f"{task_id} missing ways"
            assert len(task["ways"]) >= 2, f"{task_id} has fewer than 2 ways"

    def test_all_ways_have_required_fields(self):
        from roam.catalog.tasks import CATALOG

        for task_id, task in CATALOG.items():
            for way in task["ways"]:
                for key in ("id", "name", "time", "space", "rank", "tip"):
                    assert key in way, f"{task_id}/{way.get('id', '?')} missing {key}"

    def test_each_task_has_rank_1(self):
        from roam.catalog.tasks import CATALOG

        for task_id, task in CATALOG.items():
            ranks = [w["rank"] for w in task["ways"]]
            assert 1 in ranks, f"{task_id} has no rank-1 way"

    def test_categories_are_valid(self):
        from roam.catalog.tasks import CATALOG

        # X2 added "error-handling" category (broad-except-swallow).
        # agent-opt super-optimizer family added "agent-contract";
        # observability-opt added "observability".
        valid = {
            "searching",
            "ordering",
            "collections",
            "string",
            "math",
            "concurrency",
            "error-handling",
            "agent-contract",
            "observability",
            "reliability",
        }
        for task_id, task in CATALOG.items():
            assert task["category"] in valid, f"{task_id} has invalid category: {task['category']}"

    def test_kinds_are_valid(self):
        from roam.catalog.tasks import CATALOG

        # agent-opt added "envelope-contract"; observability-opt added
        # "diagnosability"; resilience added "reliability".
        valid_kinds = {"algorithm", "idiom", "envelope-contract", "diagnosability", "reliability"}
        for task_id, task in CATALOG.items():
            assert "kind" in task, f"{task_id} missing kind"
            assert task["kind"] in valid_kinds, f"{task_id} has invalid kind: {task['kind']}"

    def test_get_task(self):
        from roam.catalog.tasks import get_task

        task = get_task("sorting")
        assert task is not None
        assert task["name"] == "Sorting"

    def test_get_task_missing(self):
        from roam.catalog.tasks import get_task

        assert get_task("nonexistent") is None

    def test_get_way(self):
        from roam.catalog.tasks import get_way

        way = get_way("sorting", "builtin-sort")
        assert way is not None
        assert way["rank"] == 1

    def test_best_way(self):
        from roam.catalog.tasks import best_way

        bw = best_way("sorting")
        assert bw is not None
        assert bw["rank"] == 1
        assert bw["id"] == "builtin-sort"


# ============================================================================
# AST signal extraction tests
# ============================================================================


class TestMathSignals:
    """Test _extract_math_signals on known AST patterns."""

    def _parse_python(self, code):
        """Parse Python code and return (tree, source_bytes)."""
        try:
            import tree_sitter_language_pack as pack
        except ImportError:
            pytest.skip("tree-sitter-language-pack not installed")
        parser = pack.get_parser("python")
        source = code.encode("utf-8")
        tree = parser.parse(source)
        return tree, source

    def _find_func(self, tree, source, name):
        """Find a function node by name."""
        from roam.index.complexity import _FUNCTION_NODES

        root = tree.root_node

        def _search(node):
            if node.type in _FUNCTION_NODES:
                for child in node.children:
                    if child.type == "identifier":
                        fname = source[child.start_byte : child.end_byte].decode()
                        if fname == name:
                            return node
            for child in node.children:
                found = _search(child)
                if found:
                    return found
            return None

        return _search(root)

    def test_simple_loop(self):
        from roam.index.complexity import _extract_math_signals

        code = "def foo(items):\n    for x in items:\n        print(x)\n"
        tree, src = self._parse_python(code)
        func = self._find_func(tree, src, "foo")
        assert func is not None
        sig = _extract_math_signals(func, src, "foo")
        assert sig["loop_depth"] == 1
        assert sig["has_nested_loops"] == 0

    def test_nested_loops(self):
        from roam.index.complexity import _extract_math_signals

        code = (
            "def bubble_sort(arr):\n"
            "    for i in range(len(arr)):\n"
            "        for j in range(len(arr) - 1):\n"
            "            if arr[j] > arr[j+1]:\n"
            "                arr[j], arr[j+1] = arr[j+1], arr[j]\n"
        )
        tree, src = self._parse_python(code)
        func = self._find_func(tree, src, "bubble_sort")
        assert func is not None
        sig = _extract_math_signals(func, src, "bubble_sort")
        assert sig["loop_depth"] >= 2
        assert sig["has_nested_loops"] == 1
        assert sig["subscript_in_loops"] == 1
        assert sig["loop_with_compare"] == 1

    def test_self_call(self):
        from roam.index.complexity import _extract_math_signals

        code = "def fib(n):\n    if n <= 1:\n        return n\n    return fib(n-1) + fib(n-2)\n"
        tree, src = self._parse_python(code)
        func = self._find_func(tree, src, "fib")
        assert func is not None
        sig = _extract_math_signals(func, src, "fib")
        assert sig["has_self_call"] == 1

    def test_accumulator_in_loop(self):
        from roam.index.complexity import _extract_math_signals

        code = "def manual_sum(items):\n    total = 0\n    for x in items:\n        total += x\n    return total\n"
        tree, src = self._parse_python(code)
        func = self._find_func(tree, src, "manual_sum")
        assert func is not None
        sig = _extract_math_signals(func, src, "manual_sum")
        assert sig["loop_with_accumulator"] == 1
        assert sig["loop_depth"] >= 1

    def test_calls_in_loops(self):
        from roam.index.complexity import _extract_math_signals

        code = "def poll(event):\n    while True:\n        sleep(1)\n        if event.is_set():\n            break\n"
        tree, src = self._parse_python(code)
        func = self._find_func(tree, src, "poll")
        assert func is not None
        sig = _extract_math_signals(func, src, "poll")
        assert "sleep" in sig["calls_in_loops"]

    def test_no_loops(self):
        from roam.index.complexity import _extract_math_signals

        code = "def add(a, b):\n    return a + b\n"
        tree, src = self._parse_python(code)
        func = self._find_func(tree, src, "add")
        assert func is not None
        sig = _extract_math_signals(func, src, "add")
        assert sig["loop_depth"] == 0
        assert sig["has_nested_loops"] == 0
        assert sig["calls_in_loops"] == []


# ============================================================================
# Integration: math_signals stored in DB after indexing
# ============================================================================


class TestMathSignalsDB:
    """Verify math_signals table is populated after indexing."""

    def test_math_signals_populated(self, project_factory):
        """After indexing a project with loops, math_signals should have rows."""
        proj = project_factory(
            {
                "algo.py": (
                    "def bubble_sort(arr):\n"
                    "    for i in range(len(arr)):\n"
                    "        for j in range(len(arr) - 1):\n"
                    "            if arr[j] > arr[j+1]:\n"
                    "                arr[j], arr[j+1] = arr[j+1], arr[j]\n"
                ),
            }
        )
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            rows = conn.execute(
                "SELECT ms.* FROM math_signals ms JOIN symbols s ON ms.symbol_id = s.id WHERE s.name = 'bubble_sort'"
            ).fetchall()
            assert len(rows) >= 1
            row = rows[0]
            assert row["has_nested_loops"] == 1
            assert row["loop_depth"] >= 2

    def test_math_signals_self_call(self, project_factory):
        """Recursive function should have has_self_call = 1."""
        proj = project_factory(
            {
                "fib.py": ("def fib(n):\n    if n <= 1:\n        return n\n    return fib(n-1) + fib(n-2)\n"),
            }
        )
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            rows = conn.execute(
                "SELECT ms.* FROM math_signals ms JOIN symbols s ON ms.symbol_id = s.id WHERE s.name = 'fib'"
            ).fetchall()
            assert len(rows) >= 1
            assert rows[0]["has_self_call"] == 1


# ============================================================================
# CLI command tests
# ============================================================================


class TestAlgoCLI:
    """Tests for `roam algo` CLI output."""

    def test_algo_runs(self, cli_runner, indexed_project, monkeypatch):
        """roam algo should run without error on indexed project."""
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["algo"], cwd=indexed_project)
        assert result.exit_code == 0, f"algo failed: {result.output}"

    def test_algo_verdict(self, cli_runner, indexed_project, monkeypatch):
        """roam algo should output a VERDICT line."""
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["algo"], cwd=indexed_project)
        assert result.exit_code == 0
        assert "VERDICT:" in result.output

    def test_algo_json_envelope(self, cli_runner, indexed_project, monkeypatch):
        """roam --json algo should return valid envelope."""
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["algo"], cwd=indexed_project, json_mode=True)
        data = parse_json_output(result, "algo")
        assert_json_envelope(data, "algo")
        assert "verdict" in data["summary"]
        assert "total" in data["summary"]
        assert "findings" in data

    def test_algo_json_findings_structure(self, cli_runner, indexed_project, monkeypatch):
        """Each finding in JSON should have required fields."""
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["algo"], cwd=indexed_project, json_mode=True)
        data = parse_json_output(result, "algo")
        for f in data.get("findings", []):
            for key in (
                "task_id",
                "detected_way",
                "suggested_way",
                "symbol_name",
                "kind",
                "location",
                "confidence",
                "reason",
            ):
                assert key in f, f"Finding missing {key}: {f}"

    def test_algo_with_algorithmic_code(self, project_factory, monkeypatch):
        """roam algo should detect patterns in code with known anti-patterns."""
        proj = project_factory(
            {
                "algo.py": (
                    "def bubble_sort(arr):\n"
                    "    for i in range(len(arr)):\n"
                    "        for j in range(len(arr) - 1):\n"
                    "            if arr[j] > arr[j+1]:\n"
                    "                arr[j], arr[j+1] = arr[j+1], arr[j]\n"
                    "    return arr\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        runner = CliRunner()
        result = invoke_cli(runner, ["algo"], cwd=proj, json_mode=True)
        data = parse_json_output(result, "algo")
        # Should detect the manual sort
        findings = data.get("findings", [])
        sort_findings = [f for f in findings if f["task_id"] == "sorting"]
        assert len(sort_findings) >= 1, f"Expected sorting finding, got: {[f['task_id'] for f in findings]}"

    def test_algo_filter_task(self, cli_runner, indexed_project, monkeypatch):
        """--task filter should limit to a specific task."""
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["algo", "--task", "sorting"], cwd=indexed_project, json_mode=True)
        data = parse_json_output(result, "algo")
        for f in data.get("findings", []):
            assert f["task_id"] == "sorting"

    def test_algo_filter_confidence(self, cli_runner, indexed_project, monkeypatch):
        """--confidence filter should limit to a specific level."""
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["algo", "--confidence", "high"], cwd=indexed_project, json_mode=True)
        data = parse_json_output(result, "algo")
        for f in data.get("findings", []):
            assert f["confidence"] == "high"

    def test_algo_limit(self, project_factory, monkeypatch):
        """--limit should cap the number of findings."""
        proj = project_factory(
            {
                "algo.py": (
                    "def bubble_sort_a(arr):\n"
                    "    for i in range(len(arr)):\n"
                    "        for j in range(len(arr) - 1):\n"
                    "            if arr[j] > arr[j+1]:\n"
                    "                arr[j], arr[j+1] = arr[j+1], arr[j]\n"
                    "\n"
                    "def bubble_sort_b(arr):\n"
                    "    for i in range(len(arr)):\n"
                    "        for j in range(len(arr) - 1):\n"
                    "            if arr[j] > arr[j+1]:\n"
                    "                arr[j], arr[j+1] = arr[j+1], arr[j]\n"
                    "\n"
                    "def bubble_sort_c(arr):\n"
                    "    for i in range(len(arr)):\n"
                    "        for j in range(len(arr) - 1):\n"
                    "            if arr[j] > arr[j+1]:\n"
                    "                arr[j], arr[j+1] = arr[j+1], arr[j]\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        runner = CliRunner()
        result = invoke_cli(runner, ["algo", "--limit", "1"], cwd=proj, json_mode=True)
        data = parse_json_output(result, "algo")
        assert len(data.get("findings", [])) <= 1

    def test_algo_max_per_task_diversifies_first_page(self, project_factory, monkeypatch):
        """--max-per-task should prevent one detector from dominating top results."""
        io_funcs = []
        for i in range(1, 8):
            io_funcs.append(
                f"def fetch_{i}(urls):\n"
                f"    out = []\n"
                f"    for url in urls:\n"
                f"        out.append(requests.get(url))\n"
                f"    return out\n"
            )
        proj = project_factory(
            {
                "algo.py": (
                    "import requests\n" + "\n".join(io_funcs) + "\n"
                    "def bubble_sort(arr):\n"
                    "    for i in range(len(arr)):\n"
                    "        for j in range(len(arr) - 1):\n"
                    "            if arr[j] > arr[j+1]:\n"
                    "                arr[j], arr[j+1] = arr[j+1], arr[j]\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        runner = CliRunner()
        result = invoke_cli(
            runner,
            ["algo", "--limit", "6", "--max-per-task", "2"],
            cwd=proj,
            json_mode=True,
        )
        data = parse_json_output(result, "algo")
        findings = data.get("findings", [])
        assert len(findings) <= 6

        by_task = {}
        for f in findings:
            by_task[f["task_id"]] = by_task.get(f["task_id"], 0) + 1
        assert by_task, "Expected findings for diversity check"
        assert len(by_task.keys()) >= 2
        first_page_tasks = {f["task_id"] for f in findings[:3]}
        assert len(first_page_tasks) >= 2
        assert data["summary"].get("max_per_task") == 2
        assert data["summary"].get("deferred_by_task_cap", 0) > 0

    def test_math_alias_still_works(self, cli_runner, indexed_project, monkeypatch):
        """roam math should still work as a backward compat alias for algo."""
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["math"], cwd=indexed_project)
        assert result.exit_code == 0, f"math alias failed: {result.output}"
        assert "VERDICT:" in result.output

    def test_math_alias_json_envelope(self, cli_runner, indexed_project, monkeypatch):
        """roam --json math should return envelope with command='algo'."""
        monkeypatch.chdir(indexed_project)
        result = invoke_cli(cli_runner, ["math"], cwd=indexed_project, json_mode=True)
        data = parse_json_output(result, "algo")
        assert_json_envelope(data, "algo")


# ============================================================================
# Detector-level tests
# ============================================================================


class TestDetectors:
    """Test individual detector functions against fixture DBs."""

    def test_detect_manual_sort(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "algo.py": (
                    "def bubble_sort(arr):\n"
                    "    for i in range(len(arr)):\n"
                    "        for j in range(len(arr) - 1):\n"
                    "            if arr[j] > arr[j+1]:\n"
                    "                arr[j], arr[j+1] = arr[j+1], arr[j]\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_manual_sort
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_manual_sort(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "sorting"
            assert hits[0]["confidence"] == "high"

    def test_detect_naive_fibonacci(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "math_funcs.py": ("def fib(n):\n    if n <= 1:\n        return n\n    return fib(n-1) + fib(n-2)\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_naive_fibonacci
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_naive_fibonacci(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "fibonacci"

    def test_detect_busy_wait(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "waiter.py": (
                    "import time\n"
                    # keep the function name free of poll
                    # keywords (poll, wait, watch, _loop, retry, etc.) so the
                    # busy-wait detector isn't suppressed by the name guard.
                    # Sub-second sleep is the actual busy-wait pattern;
                    # `sleep(1)` is now treated as operator-paced polling.
                    "def consume_flag(flag):\n"
                    "    while not flag.value:\n"
                    "        time.sleep(0.01)\n"
                    "    return True\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_busy_wait
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_busy_wait(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "busy-wait"

    def test_busy_wait_suppresses_polling(self, project_factory, monkeypatch):
        """Functions named *poll*/*retry*/*health_check* should be suppressed."""
        proj = project_factory(
            {
                "poller.py": (
                    "import time\n"
                    "def poll_status(url):\n"
                    "    while True:\n"
                    "        sleep(1)\n"
                    "        result = check(url)\n"
                    "        if result:\n"
                    "            return result\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_busy_wait
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_busy_wait(conn)
            # poll_status should be suppressed as intentional polling
            assert len(hits) == 0

    def test_detect_nested_lookup(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "matcher.py": (
                    "def match_items(list_a, list_b):\n"
                    "    results = []\n"
                    "    for a in list_a:\n"
                    "        for b in list_b:\n"
                    "            if a['id'] == b['id']:\n"
                    "                if a['type'] != 'skip':\n"
                    "                    results.append((a, b))\n"
                    "                else:\n"
                    "                    continue\n"
                    "    return results\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_nested_lookup
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_nested_lookup(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "nested-lookup"

    def test_nested_lookup_suppresses_matrix(self, project_factory, monkeypatch):
        """Nested-lookup detector should suppress matrix/grid traversal."""
        proj = project_factory(
            {
                "grid.py": (
                    "def matrix_multiply(a, b, n):\n"
                    "    result = [[0]*n for _ in range(n)]\n"
                    "    for i in range(n):\n"
                    "        for j in range(n):\n"
                    "            if a[i][j] > b[i][j]:\n"
                    "                result[i][j] = a[i][j]\n"
                    "            else:\n"
                    "                result[i][j] = b[i][j]\n"
                    "    return result\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_nested_lookup
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_nested_lookup(conn)
            # matrix_multiply should be suppressed due to "matrix" in name
            assert len(hits) == 0

    def test_nested_lookup_suppresses_format_table(self, project_factory, monkeypatch):
        """Cell-formatting loops over a 2D structure are intrinsically
        O(rows*cols); a hash-map join cannot apply to layout work.
        format_table / render_grid / similar names should be suppressed.
        """
        proj = project_factory(
            {
                "render.py": (
                    "def format_table(headers, rows):\n"
                    "    widths = [len(h) for h in headers]\n"
                    "    for row in rows:\n"
                    "        for i in range(len(headers)):\n"
                    "            if row[i] is not None:\n"
                    "                cell = str(row[i])\n"
                    "                if len(cell) > widths[i]:\n"
                    "                    widths[i] = len(cell)\n"
                    "    return widths\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_nested_lookup
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_nested_lookup(conn)
            assert len(hits) == 0, f"format_table is a rendering loop, should not flag nested-lookup: {hits}"

    def test_nested_lookup_cell_formatting_structural_discriminator(self, project_factory, monkeypatch):
        """Regression sentinel: the W36.4 ``loop_eq_with_dependent_write``
        signal must independently exclude cell-formatting nested loops,
        even when the function name is NOT in the bounded-nested skip list.

        Pairs with ``test_nested_lookup_suppresses_format_table`` (name-based
        skip). This test deliberately uses a non-suppressed name
        (``compute_column_widths``) so the only thing standing between
        the body and a finding is the structural discriminator: the body
        has no equality comparison on per-iter loop variables, therefore
        ``loop_eq_with_dependent_write = 0`` and ``detect_nested_lookup``
        must return zero hits.
        """
        proj = project_factory(
            {
                "layout.py": (
                    "def compute_column_widths(headers, rows):\n"
                    "    widths = [len(h) for h in headers]\n"
                    "    for row in rows:\n"
                    "        for i in range(len(headers)):\n"
                    "            if row[i] is not None:\n"
                    "                cell = str(row[i])\n"
                    "                if len(cell) > widths[i]:\n"
                    "                    widths[i] = len(cell)\n"
                    "    return widths\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_nested_lookup
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            # Sanity-check the underlying signal: no per-iter equality
            # check means no dependent-write fingerprint.
            sig_row = conn.execute(
                "SELECT ms.loop_eq_with_dependent_write "
                "FROM math_signals ms "
                "JOIN symbols s ON s.id = ms.symbol_id "
                "WHERE s.name = 'compute_column_widths'"
            ).fetchone()
            assert sig_row is not None, "math_signals row missing for symbol"
            assert sig_row["loop_eq_with_dependent_write"] == 0, (
                "Cell-formatting body should not match the hash-joinable "
                "lookup fingerprint (loop_eq_with_dependent_write must be 0)"
            )

            hits = detect_nested_lookup(conn)
            assert len(hits) == 0, (
                f"Cell-formatting loop must be excluded by the structural "
                f"discriminator even without name-based suppression: {hits}"
            )

    def test_nested_loop_with_real_inefficiency_still_flagged(self, project_factory, monkeypatch):
        """Skip-list must not suppress genuine n*m cross-product bugs.
        A user-lookup function with nested loops over two unrelated lists
        is the canonical case for a hash-map join.
        """
        proj = project_factory(
            {
                "lookup.py": (
                    "def find_matching_users(users, orders):\n"
                    "    matches = []\n"
                    "    for user in users:\n"
                    "        for order in orders:\n"
                    "            if user['id'] == order['user_id']:\n"
                    "                if user['active']:\n"
                    "                    matches.append((user, order))\n"
                    "                else:\n"
                    "                    continue\n"
                    "    return matches\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_nested_lookup
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_nested_lookup(conn)
            assert len(hits) >= 1, "Genuine O(n*m) cross-product join must still be flagged"
            assert hits[0]["task_id"] == "nested-lookup"

    def test_detect_list_membership_scan(self, project_factory, monkeypatch):
        """Real O(n) membership scans (contains_user / has_pair style) must flag:
        strict equality in a boolean-returning / early-exit position."""
        proj = project_factory(
            {
                "members.py": (
                    "def contains_user(groups, target):\n"
                    "    for group in groups:\n"
                    "        for j in range(len(group)):\n"
                    "            if group[j] == target:\n"
                    "                return True\n"
                    "    return False\n"
                    "\n"
                    "def has_pair(items, target):\n"
                    "    found = False\n"
                    "    for i in range(len(items)):\n"
                    "        for j in range(i):\n"
                    "            if items[i] + items[j] == target:\n"
                    "                found = True\n"
                    "                break\n"
                    "    return found\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_list_membership
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_list_membership(conn)
            names = {h["symbol_name"] for h in hits}
            assert "contains_user" in names, "return-True membership scan must flag"
            assert "has_pair" in names, "flag-set + break membership scan must flag"
            assert all(h["task_id"] == "membership" for h in hits)

    def test_list_membership_skips_ne_filter_loop(self, project_factory, monkeypatch):
        """NEGATIVE (revise of parked #32): a `!=` filter loop (append) is
        not a membership scan — non-strict equality never qualifies."""
        proj = project_factory(
            {
                "filt.py": (
                    "def check_filter_rows(rows, bad):\n"
                    "    out = []\n"
                    "    for row in rows:\n"
                    "        for j in range(len(row)):\n"
                    "            if row[j] != bad:\n"
                    "                out.append(row[j])\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_list_membership
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert detect_list_membership(conn) == []

    def test_list_membership_skips_dispatch_loop(self, project_factory, monkeypatch):
        """NEGATIVE (revise of parked #32): `if x == mode: continue` /
        `handle()` dispatch loops have in-loop equality but no
        boolean-returning / early-exit shape."""
        proj = project_factory(
            {
                "dispatch.py": (
                    "def check_dispatch(rows, mode):\n"
                    "    for row in rows:\n"
                    "        for j in range(len(row)):\n"
                    "            if row[j] == mode:\n"
                    "                continue\n"
                    "            process(row[j])\n"
                    "\n"
                    "def check_route(rows, mode):\n"
                    "    for row in rows:\n"
                    "        for j in range(len(row)):\n"
                    "            if row[j] == mode:\n"
                    "                handle(row[j])\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_list_membership
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert detect_list_membership(conn) == []

    def test_list_membership_skips_identity_is_loop(self, project_factory, monkeypatch):
        """NEGATIVE (revise of parked #32): an identity `is` guard inside a
        prune loop (continue / append body) is not a membership scan."""
        proj = project_factory(
            {
                "prune.py": (
                    "def check_prune_none(rows):\n"
                    "    kept = []\n"
                    "    for row in rows:\n"
                    "        j = 0\n"
                    "        while j < len(row):\n"
                    "            if row[j] is None:\n"
                    "                j += 1\n"
                    "                continue\n"
                    "            kept.append(row[j])\n"
                    "            j += 1\n"
                    "    return kept\n"
                    "\n"
                    "def check_keep_set(rows):\n"
                    "    kept = []\n"
                    "    for row in rows:\n"
                    "        for j in range(len(row)):\n"
                    "            if row[j] is not None:\n"
                    "                kept.append(row[j])\n"
                    "    return kept\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_list_membership
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert detect_list_membership(conn) == []

    def test_skips_test_files(self, project_factory, monkeypatch):
        """Detectors should skip test files."""
        proj = project_factory(
            {
                "tests/test_algo.py": (
                    "def test_bubble_sort(arr):\n"
                    "    for i in range(len(arr)):\n"
                    "        for j in range(len(arr) - 1):\n"
                    "            if arr[j] > arr[j+1]:\n"
                    "                arr[j], arr[j+1] = arr[j+1], arr[j]\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_manual_sort
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_manual_sort(conn)
            # test_bubble_sort is in tests/ so should be skipped
            assert len(hits) == 0

    def test_detect_regex_in_loop(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "parser.py": (
                    "import re\n"
                    "def parse_lines(lines, pattern):\n"
                    "    results = []\n"
                    "    for line in lines:\n"
                    "        pat = re.compile(pattern)\n"
                    "        m = pat.match(line)\n"
                    "        if m:\n"
                    "            results.append(m.group())\n"
                    "    return results\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_regex_in_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_regex_in_loop(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "regex-in-loop"
            assert hits[0]["confidence"] == "high"

    def test_detect_io_in_loop(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.py": (
                    "def fetch_users(ids):\n"
                    "    users = []\n"
                    "    for uid in ids:\n"
                    "        user = query(uid)\n"
                    "        users.append(user)\n"
                    "    return users\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_io_in_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_io_in_loop(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "io-in-loop"

    def test_detect_io_in_loop_skips_batch_flush_but_flags_per_row_execute(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "batch_writer.py": (
                    "def flush_users(conn, rows):\n"
                    "    batch = []\n"
                    "    for row in rows:\n"
                    "        batch.append((row['id'], row['name']))\n"
                    "        if len(batch) == 100:\n"
                    "            conn.executemany(\n"
                    "                'INSERT INTO users (id, name) VALUES (?, ?)',\n"
                    "                batch,\n"
                    "            )\n"
                    "            batch.clear()\n"
                    "    if batch:\n"
                    "        conn.executemany(\n"
                    "            'INSERT INTO users (id, name) VALUES (?, ?)',\n"
                    "            batch,\n"
                    "        )\n"
                    "    return len(rows)\n"
                ),
                "row_writer.py": (
                    "def write_users(conn, rows):\n"
                    "    for row in rows:\n"
                    "        conn.execute(\n"
                    "            'INSERT INTO users (id, name) VALUES (?, ?)',\n"
                    "            (row['id'], row['name']),\n"
                    "        )\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_io_in_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_io_in_loop(conn)

        locations = {Path(hit["location"].rsplit(":", 1)[0]).name for hit in hits}
        assert "row_writer.py" in locations
        assert "batch_writer.py" not in locations

    def test_detect_io_in_loop_requests_get(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.py": (
                    "import requests\n"
                    "def fetch_users(urls):\n"
                    "    users = []\n"
                    "    for url in urls:\n"
                    "        users.append(requests.get(url))\n"
                    "    return users\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_io_in_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_io_in_loop(conn)
            assert len(hits) >= 1
            assert any("requests.get" in h["reason"] for h in hits)

    def test_detect_io_in_loop_ignores_local_query_helper(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.py": (
                    "def query(user_id):\n"
                    "    return user_id\n"
                    "def fetch_users(ids):\n"
                    "    users = []\n"
                    "    for uid in ids:\n"
                    "        users.append(query(uid))\n"
                    "    return users\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_io_in_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_io_in_loop(conn)
            assert len(hits) == 0

    def test_io_uses_qualified_receivers_without_inventing_bare_calls(self, project_factory):
        proj = project_factory(
            {
                "lookup.ts": """export function byCode(keys: string[]) {
  const idByCode = new Map<string, number>();
  for (const id of keys) {
    consume(idByCode.get(id));
  }
}
export function byFilter(keys: number[], rows: Item[]) {
  for (const id of keys) {
    consume(rows.find(x => x.id === id));
  }
}
export async function remote(keys: string[]) {
  for (const id of keys) {
    consume(await api.get(id));
  }
}
""",
                "entries.py": """def offsets(keys):
    path_offsets = {}
    for key in keys:
        consume(path_offsets.get(key))

def both(keys, data):
    for key in keys:
        consume(data.get(key), get(key))

def load(keys, db_client):
    for key in keys:
        consume(db_client.get(key))

async def remote_value(keys, store):
    for key in keys:
        consume(await store.get(key))
""",
            }
        )
        result = invoke_cli(CliRunner(), ["algo", "--task", "io-in-loop", "--limit", "0"], cwd=proj, json_mode=True)
        data = parse_json_output(result, "algo")
        assert not data["summary"]["partial_success"]
        hits = {f["symbol_name"]: f["evidence"] for f in data["findings"]}
        assert set(hits) == {"both", "remote", "load", "remote_value"}
        assert hits["both"]["ambiguous_io_calls"] == ["get"]
        assert hits["remote"]["io_calls"] == ["api.get"]
        assert hits["load"]["io_calls"] == ["db_client.get"]
        assert hits["remote_value"]["io_calls"] == ["store.get"]

    def test_detect_io_in_loop_ambiguous_bare_get_low_confidence(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.py": (
                    "def fetch_users(ids):\n"
                    "    users = []\n"
                    "    for uid in ids:\n"
                    "        users.append(get(uid))\n"
                    "    return users\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_io_in_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_io_in_loop(conn)
            assert len(hits) >= 1
            hit = hits[0]
            assert hit["confidence"] == "low"
            evidence = hit.get("evidence", {})
            assert evidence.get("ambiguous_io_only") is True
            assert "get" in evidence.get("ambiguous_io_calls", [])

    def test_ambiguous_io_runtime_raises_priority_without_resolving_receiver(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.py": (
                    "def fetch_users(ids):\n"
                    "    users = []\n"
                    "    for uid in ids:\n"
                    "        users.append(get(uid))\n"
                    "    return users\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import run_detectors
        from roam.db.connection import open_db

        with open_db(readonly=False, project_root=proj) as conn:
            sym = conn.execute("SELECT id FROM symbols WHERE name = 'fetch_users' LIMIT 1").fetchone()
            assert sym is not None
            (cold,) = run_detectors(conn, task_filter="io-in-loop")
            conn.execute(
                "INSERT INTO runtime_stats "
                "(symbol_id, symbol_name, trace_source, call_count, p99_latency_ms, error_rate) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sym["id"], "fetch_users", "generic", 5000, 450.0, 0.01),
            )
            conn.commit()

            hits = run_detectors(conn, task_filter="io-in-loop")
            assert len(hits) >= 1
            hit = next((h for h in hits if "fetch_users" in h.get("symbol_name", "")), None)
            assert hit is not None
            assert hit["impact_score"] > cold["impact_score"]
            assert hit["confidence"] == cold["confidence"] == "low"
            assert hit["review_only"] and not hit["suggested_way"]
            assert "runtime:" in hit.get("reason", "")

    def test_detect_io_in_loop_httpx_framework_pack(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.py": (
                    "import httpx\n"
                    "def fetch_users(urls):\n"
                    "    users = []\n"
                    "    for url in urls:\n"
                    "        users.append(httpx.get(url))\n"
                    "    return users\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_io_in_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_io_in_loop(conn)
            assert len(hits) >= 1
            hit = hits[0]
            assert "python-http-client" in hit.get("evidence", {}).get("frameworks", [])
            assert "bounded async batches" in (hit.get("fix") or "")

    def test_detect_loop_lookup(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "checker.py": (
                    "def find_dupes(items, blacklist):\n"
                    "    dupes = []\n"
                    "    for item in items:\n"
                    "        if blacklist.index(item) >= 0:\n"
                    "            dupes.append(item)\n"
                    "    return dupes\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_loop_lookup
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_loop_lookup(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "loop-lookup"

    def test_loop_lookup_avoids_string_find_false_positive(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "checker.py": (
                    "def grep_lines(lines):\n"
                    "    out = []\n"
                    "    for line in lines:\n"
                    "        if line.find('ERR') >= 0:\n"
                    "            out.append(line)\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_loop_lookup
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_loop_lookup(conn)
            assert len(hits) == 0

    def test_list_prepend_avoids_set_add_false_positive(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "dedup.py": (
                    "def dedup(values):\n    seen = set()\n    for v in values:\n        seen.add(v)\n    return seen\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_list_prepend
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_list_prepend(conn)
            assert len(hits) == 0

    def test_detect_sort_to_select_sorted_index(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "ranker.py": ("def top_one(items):\n    return sorted(items)[0]\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_sort_to_select
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_sort_to_select(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "sort-to-select"

    def test_detect_manual_power(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "math_ops.py": (
                    "def power(base, exp):\n"
                    "    out = 1\n"
                    "    for _ in range(exp):\n"
                    "        out *= base\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_manual_power
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_manual_power(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "manual-power"

    def test_detect_manual_gcd(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "math_ops.py": ("def gcd(a, b):\n    while b != 0:\n        a, b = b, a % b\n    return a\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_manual_gcd
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_manual_gcd(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "manual-gcd"

    def test_detect_string_reverse(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "strings.py": (
                    "def reverse_string(s):\n    out = ''\n    for ch in s:\n        out = ch + out\n    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_string_reverse
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_string_reverse(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "string-reverse"

    def test_detect_matrix_mult(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "matrix.py": (
                    "def matrix_multiply(a, b):\n"
                    "    n = len(a)\n"
                    "    out = [[0] * n for _ in range(n)]\n"
                    "    for i in range(n):\n"
                    "        for j in range(n):\n"
                    "            for k in range(n):\n"
                    "                out[i][j] += a[i][k] * b[k][j]\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_matrix_mult
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_matrix_mult(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "matrix-mult"

    def test_run_detectors_combined(self, project_factory, monkeypatch):
        """run_detectors should combine results from all detectors."""
        proj = project_factory(
            {
                "algo.py": (
                    "def bubble_sort(arr):\n"
                    "    for i in range(len(arr)):\n"
                    "        for j in range(len(arr) - 1):\n"
                    "            if arr[j] > arr[j+1]:\n"
                    "                arr[j], arr[j+1] = arr[j+1], arr[j]\n"
                    "\n"
                    "def fib(n):\n"
                    "    if n <= 1:\n"
                    "        return n\n"
                    "    return fib(n-1) + fib(n-2)\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import run_detectors
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            findings = run_detectors(conn)
            task_ids = {f["task_id"] for f in findings}
            assert "sorting" in task_ids
            assert "fibonacci" in task_ids

    def test_run_detectors_meta(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "algo.py": (
                    "def bubble_sort(arr):\n"
                    "    for i in range(len(arr)):\n"
                    "        for j in range(len(arr) - 1):\n"
                    "            if arr[j] > arr[j+1]:\n"
                    "                arr[j], arr[j+1] = arr[j+1], arr[j]\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import run_detectors
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            findings, meta = run_detectors(conn, return_meta=True)
            assert len(findings) >= 1
            assert meta["detectors_executed"] >= 1
            assert "detectors_failed" in meta


# ============================================================================
# T3 / DF2 / U3 — newer detectors and FP guards
# ============================================================================


class TestSerialAwaitLoop:
    """serial-await-loop detector for JS/TS Promise.all opportunities."""

    @pytest.mark.parametrize("language", ["javascript", "typescript", "tsx", "jsx", "vue", "svelte"])
    def test_script_slice_keeps_source_lines(self, language):
        from roam.catalog.detectors import _serial_await_line

        snippet = (
            "async function run(xs) {\n"
            "  for (const x of xs) {\n"
            "    // await fake(x)\n"
            "    await Promise.all(x);\n"
            "    await λ(x);\n"
            "  }\n"
            "}"
        )
        assert _serial_await_line(snippet, language, method=False) == 4

    def test_only_calls_inside_ordinary_for_of(self, project_factory):
        proj = project_factory(
            {
                "jobs.js": """async function independent(xs) {
  const values = [];
  for (const x of xs) values.push(await compute(x));
  return values;
}
async function ordered(xs) {
  for (const x of xs) await publish(x);
}
async function separate(xs) {
  for (const x of xs) log(x);
  while (active()) await tick();
}
async function mixed(xs) {
  await Promise.all([warm()]);
  for (const x of xs) await compute(x);
}
async function stream(xs) {
  for await (const x of xs) await publish(x);
}
async function quoted(xs) {
  for (const x of xs) log("await publish(x)");
}
async function batched(xs) {
  for (const x of xs) await Promise.all(x);
}
class Jobs {
  async read(xs) {
    for (const x of xs) await compute(x);
  }
}
async function nested(xs) {
  for (const x of xs) queue(async () => { await compute(x); });
}
async function keys(xs) {
  for (const x in xs) await compute(x);
}
async function after(xs) {
  for (const x of xs) log(x);
  await compute(xs);
}
""",
            }
        )
        result = invoke_cli(
            CliRunner(),
            ["algo", "--only", "detect_serial_await_loop", "--max-per-task", "20"],
            cwd=proj,
            json_mode=True,
        )
        data = parse_json_output(result, "algo")
        assert not data["summary"]["partial_success"]
        assert sorted(f["location"] for f in data["findings"]) == sorted(
            ["jobs.js:3", "jobs.js:7", "jobs.js:15", "jobs.js:28"]
        )

    def test_parallelism_is_conditional_in_both_outputs(self, project_factory):
        proj = project_factory(
            {"save.ts": ("async function save(ids: string[]) {\n  for (const id of ids) await publish(id);\n}\n")}
        )
        args = ["algo", "--only", "detect_serial_await_loop"]
        result = invoke_cli(CliRunner(), args, cwd=proj, json_mode=True)
        data = parse_json_output(result, "algo")
        (finding,) = data["findings"]
        assert finding["location"] == "save.ts:2"
        assert "independent" in finding["tip"]
        assert "order" in finding["tip"]
        assert "failure" in finding["tip"]
        assert "replace `for-of-await`" not in " ".join(finding["evidence_path"])
        assert "review" in data["summary"]["verdict"].lower()
        text = invoke_cli(CliRunner(), args, cwd=proj)
        assert text.exit_code == 0
        assert finding["tip"] in text.output
        assert "O(1) wall" not in text.output and "Better:" not in text.output

    def test_detects_for_of_with_await(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.ts": (
                    "async function fetchAll(ids: string[]): Promise<User[]> {\n"
                    "  const out: User[] = [];\n"
                    "  for (const id of ids) {\n"
                    "    const u = await getUser(id);\n"
                    "    out.push(u);\n"
                    "  }\n"
                    "  return out;\n"
                    "}\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_serial_await_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_serial_await_loop(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "serial-await-loop"
            mp = (hits[0].get("evidence") or {}).get("matched_patterns") or []
            assert "for-of header" in mp

    def test_skipped_when_promise_all_used(self, project_factory, monkeypatch):
        """Body that already uses Promise.all is correctly batched — no finding."""
        proj = project_factory(
            {
                "fetcher.ts": (
                    "async function fetchAll(ids: string[]) {\n"
                    "  return await Promise.all(ids.map(id => getUser(id)));\n"
                    "}\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_serial_await_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_serial_await_loop(conn)
            assert hits == []

    def test_pure_python_files_not_scanned(self, project_factory, monkeypatch):
        """Detector is JS/TS-only — Python for-loops with await must not trigger."""
        proj = project_factory(
            {
                "loop.py": "async def f(ids):\n    for i in ids:\n        await get_one(i)\n",
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_serial_await_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_serial_await_loop(conn)
            assert hits == []


class TestAsyncBlockingSleep:
    """blocking calls inside async function (event-loop stall)."""

    def test_detects_time_sleep_in_async(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "svc.py": ("import time\nasync def do_work():\n    time.sleep(0.5)\n    return 42\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_async_blocking_sleep
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_async_blocking_sleep(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "async-blocking-sleep"

    def test_skips_when_using_asyncio_sleep(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "svc.py": ("import asyncio\nasync def do_work():\n    await asyncio.sleep(0.5)\n    return 42\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_async_blocking_sleep
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_async_blocking_sleep(conn)
            assert hits == []

    def test_pure_sync_function_not_flagged(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "svc.py": ("import time\ndef do_work():\n    time.sleep(0.5)\n    return 42\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_async_blocking_sleep
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_async_blocking_sleep(conn)
            assert hits == []


class TestBroadExceptSwallow:
    """bare `except Exception:` without re-raise is a swallow."""

    def test_detects_swallow(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "svc.py": ("def fragile():\n    try:\n        do_thing()\n    except Exception:\n        pass\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_broad_except_swallow
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_broad_except_swallow(conn)
            assert len(hits) >= 1

    def test_skips_when_reraises(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "svc.py": (
                    "def thoughtful():\n"
                    "    try:\n"
                    "        do_thing()\n"
                    "    except Exception:\n"
                    "        log_it()\n"
                    "        raise\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_broad_except_swallow
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_broad_except_swallow(conn)
            assert hits == []

    def test_skips_when_function_name_signals_recovery(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "svc.py": (
                    "def safe_int(x):\n    try:\n        return int(x)\n    except Exception:\n        return 0\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_broad_except_swallow
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_broad_except_swallow(conn)
            assert hits == []

    def test_skips_when_handler_records_error_in_result(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "svc.py": (
                    "def collect(items):\n"
                    "    result = {'errors': []}\n"
                    "    for item in items:\n"
                    "        try:\n"
                    "            process(item)\n"
                    "        except Exception as exc:\n"
                    "            result['errors'].append(str(exc))\n"
                    "    return result\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_broad_except_swallow
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert detect_broad_except_swallow(conn) == []


class TestUseEffectMissingDeps:
    """React useEffect without deps array."""

    def test_detects_missing_deps(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "Comp.tsx": (
                    "import { useEffect } from 'react';\n"
                    "export function Comp() {\n"
                    "  useEffect(() => { console.log('hi'); });\n"
                    "  return null;\n"
                    "}\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_useeffect_missing_deps
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_useeffect_missing_deps(conn)
            assert len(hits) >= 1

    def test_skips_when_deps_present(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "Comp.tsx": (
                    "import { useEffect } from 'react';\n"
                    "export function Comp(props: { id: string }) {\n"
                    "  useEffect(() => { fetch(props.id); }, [props.id]);\n"
                    "  return null;\n"
                    "}\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_useeffect_missing_deps
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_useeffect_missing_deps(conn)
            assert hits == []


class TestDangerousEval:
    """eval / exec / new Function in production source."""

    def test_detects_eval(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "service.py": ("def evaluate(expr):\n    return eval(expr)\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_dangerous_eval
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_dangerous_eval(conn)
            assert len(hits) >= 1

    def test_skips_test_paths(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "tests/test_eval.py": ("def test_eval():\n    return eval('1+1')\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_dangerous_eval
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_dangerous_eval(conn)
            assert hits == []

    def test_skips_regexp_exec_js(self, project_factory, monkeypatch):
        """RegExp.prototype.exec() is the safe JS regex API, not a sink (union FP)."""
        proj = project_factory(
            {
                "print-period-options.ts": (
                    "export function ddMmYyyyToIso(s: string) {\n"
                    "  const m = /^(\\d{1,2})\\/(\\d{1,2})\\/(\\d{4})$/.exec(s)\n"
                    "  return m ? m[3] : null\n"
                    "}\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_dangerous_eval
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert detect_dangerous_eval(conn) == []

    def test_skips_exec_declaration_line(self, project_factory, monkeypatch):
        """`function exec(...)` is a definition, not a dynamic-exec call (deploy.js:60 FP)."""
        proj = project_factory(
            {
                "deploy_helpers.js": ("function exec(command, description = '') {\n  return runShell(command)\n}\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_dangerous_eval
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert detect_dangerous_eval(conn) == []

    def test_skips_def_exec_python(self, project_factory, monkeypatch):
        """`def exec(self, c):` is a Python sink-named wrapper definition, not a call."""
        proj = project_factory(
            {
                "shell.py": ("class Runner:\n    def exec(self, c):\n        return self.run(c)\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_dangerous_eval
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert detect_dangerous_eval(conn) == []

    def test_still_detects_new_function(self, project_factory, monkeypatch):
        """No precision loss: new Function(userInput) MUST still fire."""
        proj = project_factory(
            {
                "renderer.js": ("function build(spec) {\n  const f = new Function('ctx', spec)\n  return f\n}\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_dangerous_eval
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert len(detect_dangerous_eval(conn)) >= 1

    def test_still_detects_bare_exec(self, project_factory, monkeypatch):
        """No precision loss: a bare exec(code) call MUST still fire."""
        proj = project_factory(
            {
                "runner.py": ("def run(code):\n    exec(code)\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_dangerous_eval
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert len(detect_dangerous_eval(conn)) >= 1

    def test_still_detects_child_process_exec(self, project_factory, monkeypatch):
        """No precision loss: child_process.exec(cmd) is a genuine shell-exec sink."""
        proj = project_factory(
            {
                "ops.js": ("function deploy(cmd) {\n  child_process.exec(cmd)\n}\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_dangerous_eval
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert len(detect_dangerous_eval(conn)) >= 1


class TestBatchIterationGuard:
    """D `for chunk in _chunked(ids):` is not N+1."""

    def test_has_batch_iteration_recognises_chunked(self):
        from roam.catalog.detectors import _has_batch_iteration

        snippet = (
            "for chunk in _chunked(symbol_ids):\n"
            "    ph = ','.join('?' for _ in chunk)\n"
            "    rows = conn.execute(f'SELECT * FROM x WHERE id IN ({ph})', chunk)\n"
        )
        assert _has_batch_iteration(snippet) is True

    def test_has_batch_iteration_recognises_where_in_placeholder(self):
        from roam.catalog.detectors import _has_batch_iteration

        snippet = "rows = conn.execute(f'SELECT * FROM symbols WHERE id IN ({ph})', ids).fetchall()\n"
        assert _has_batch_iteration(snippet) is True

    def test_has_batch_iteration_negative_per_item_loop(self):
        from roam.catalog.detectors import _has_batch_iteration

        snippet = (
            "for fp in test_files:\n    row = conn.execute('SELECT COUNT(*) FROM x WHERE f = ?', (fp,)).fetchone()\n"
        )
        assert _has_batch_iteration(snippet) is False


# ============================================================================
# Tier 2 catalog tests
# ============================================================================


class TestCatalogTier2:
    """Validate new catalog entries added in tier 2."""

    def test_branching_recursion_entry(self):
        from roam.catalog.tasks import best_way, get_task

        task = get_task("branching-recursion")
        assert task is not None
        assert task["kind"] == "algorithm"
        bw = best_way("branching-recursion")
        assert bw["id"] == "memoized"

    def test_quadratic_string_entry(self):
        from roam.catalog.tasks import best_way, get_task

        task = get_task("quadratic-string")
        assert task is not None
        assert task["kind"] == "algorithm"
        bw = best_way("quadratic-string")
        assert bw["id"] == "join-parts"

    def test_loop_invariant_call_entry(self):
        from roam.catalog.tasks import best_way, get_task

        task = get_task("loop-invariant-call")
        assert task is not None
        assert task["kind"] == "algorithm"
        bw = best_way("loop-invariant-call")
        assert bw["id"] == "hoisted"


# ============================================================================
# Tier 2 signal extraction tests
# ============================================================================


class TestMathSignalsTier2:
    """Test new signal extraction: self_call_count, str_concat, loop_invariant."""

    def test_self_call_count(self):
        import tree_sitter_language_pack as tslp

        from roam.index.complexity import _extract_math_signals, _find_function_node

        parser = tslp.get_parser("python")
        code = (
            "def tree_sum(node):\n"
            "    if node is None:\n"
            "        return 0\n"
            "    return node.val + tree_sum(node.left) + tree_sum(node.right)\n"
        )
        tree = parser.parse(code.encode())
        fn = _find_function_node(tree, 1, 4)
        assert fn is not None
        sig = _extract_math_signals(fn, code.encode(), "tree_sum")
        assert sig["self_call_count"] == 2
        assert sig["has_self_call"] == 1

    def test_str_concat_in_loop(self):
        import tree_sitter_language_pack as tslp

        from roam.index.complexity import _extract_math_signals, _find_function_node

        parser = tslp.get_parser("python")
        code = (
            "def build_csv(rows):\n"
            "    result = ''\n"
            "    for row in rows:\n"
            "        result += ','.join(row) + '\\n'\n"
            "    return result\n"
        )
        tree = parser.parse(code.encode())
        fn = _find_function_node(tree, 1, 5)
        assert fn is not None
        sig = _extract_math_signals(fn, code.encode(), "build_csv")
        assert sig["str_concat_in_loop"] == 1

    def test_str_concat_not_flagged_for_int(self):
        import tree_sitter_language_pack as tslp

        from roam.index.complexity import _extract_math_signals, _find_function_node

        parser = tslp.get_parser("python")
        code = "def sum_values(items):\n    total = 0\n    for x in items:\n        total += x\n    return total\n"
        tree = parser.parse(code.encode())
        fn = _find_function_node(tree, 1, 5)
        assert fn is not None
        sig = _extract_math_signals(fn, code.encode(), "sum_values")
        assert sig["str_concat_in_loop"] == 0

    def test_loop_invariant_calls(self):
        import tree_sitter_language_pack as tslp

        from roam.index.complexity import _extract_math_signals, _find_function_node

        parser = tslp.get_parser("python")
        code = (
            "def process(items):\n"
            "    for item in items:\n"
            "        config = load_config()\n"
            "        handle(item, config)\n"
        )
        tree = parser.parse(code.encode())
        fn = _find_function_node(tree, 1, 4)
        assert fn is not None
        sig = _extract_math_signals(fn, code.encode(), "process")
        assert "load_config" in sig["loop_invariant_calls"]
        # handle(item, ...) uses loop var, so not invariant
        assert "handle" not in sig["loop_invariant_calls"]

    def test_bounded_loop_detection(self):
        import tree_sitter_language_pack as tslp

        from roam.index.complexity import _extract_math_signals, _find_function_node

        parser = tslp.get_parser("python")
        code = "def small_matrix():\n    for i in range(3):\n        for j in range(3):\n            print(i, j)\n"
        tree = parser.parse(code.encode())
        fn = _find_function_node(tree, 1, 4)
        assert fn is not None
        sig = _extract_math_signals(fn, code.encode(), "small_matrix")
        assert sig["loop_bound_small"] == 1

    def test_calls_in_loops_qualified(self):
        import tree_sitter_language_pack as tslp

        from roam.index.complexity import _extract_math_signals, _find_function_node

        parser = tslp.get_parser("python")
        code = "import requests\ndef fetch_all(urls):\n    for u in urls:\n        requests.get(u)\n"
        tree = parser.parse(code.encode())
        fn = _find_function_node(tree, 2, 4)
        assert fn is not None
        sig = _extract_math_signals(fn, code.encode(), "fetch_all")
        assert "requests.get" in sig["calls_in_loops_qualified"]

    def test_front_ops_in_loop_signal(self):
        import tree_sitter_language_pack as tslp

        from roam.index.complexity import _extract_math_signals, _find_function_node

        parser = tslp.get_parser("python")
        code = "def build(vals):\n    out = []\n    for v in vals:\n        out.insert(0, v)\n    return out\n"
        tree = parser.parse(code.encode())
        fn = _find_function_node(tree, 1, 5)
        assert fn is not None
        sig = _extract_math_signals(fn, code.encode(), "build")
        assert sig["front_ops_in_loop"] == 1

    def test_loop_lookup_calls_signal(self):
        import tree_sitter_language_pack as tslp

        from roam.index.complexity import _extract_math_signals, _find_function_node

        parser = tslp.get_parser("python")
        code = "def find_dupes(items, blacklist):\n    for item in items:\n        blacklist.index(item)\n"
        tree = parser.parse(code.encode())
        fn = _find_function_node(tree, 1, 3)
        assert fn is not None
        sig = _extract_math_signals(fn, code.encode(), "find_dupes")
        assert any("index" in c for c in sig["loop_lookup_calls"])


# ============================================================================
# Tier 2 detector tests
# ============================================================================


class TestDetectorsTier2:
    """Test new detectors: branching recursion, quadratic string, loop invariant."""

    def test_detect_branching_recursion(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "tree.py": (
                    "def tree_size(node):\n"
                    "    if node is None:\n"
                    "        return 0\n"
                    "    return 1 + tree_size(node.left) + tree_size(node.right)\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_branching_recursion
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_branching_recursion(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "branching-recursion"

    def test_recursion_requires_review_before_reuse(self, project_factory):
        proj = project_factory(
            {
                "rates.py": """import functools

def cost(n):
    # @functools.cache would be stale after a rate change.
    if n < 2:
        return rate
    return cost(n-1) + cost(n-2)

def leaves(n):
    if n >= 8:
        return 1
    return leaves(2*n) + leaves(2*n+1)

@functools.cache
def paths(n):
    if n < 2:
        return 1
    return paths(n-1) + paths(n-2)

@functools.lru_cache(maxsize=32)
def bounded(n):
    return 1 if n < 2 else bounded(n-1) + bounded(n-2)
"""
            }
        )
        args = ["algo", "--only", "detect_branching_recursion"]
        report = parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")
        assert not report["summary"]["partial_success"]
        assert {f["symbol_name"] for f in report["findings"]} == {"cost", "leaves"}
        assert {f["location"] for f in report["findings"]} == {"rates.py:7", "rates.py:12"}
        for finding in report["findings"]:
            assert "repeat" in finding["tip"].lower()
            assert "effect" in finding["tip"].lower()
            assert "maxsize=None" not in finding["fix"]
            assert "replace `naive-branching`" not in " ".join(finding["evidence_path"])
            assert "early-return" not in finding["evidence"]["to_suppress"]
        text = invoke_cli(CliRunner(), args, cwd=proj)
        assert text.exit_code == 0
        assert "O(2^n)" not in text.output and "Better:" not in text.output
        assert "Review" in text.output

    def test_recursion_anchor_skips_declaration_and_other_receivers(self, project_factory):
        proj = project_factory(
            {
                "counts.ts": (
                    "export function paths(n: number): number {\n"
                    "  if (n < 2) return 1;\n"
                    "  return paths(n - 1) + paths(n - 2);\n"
                    "}\n"
                    "class Shape {\n"
                    "  size(n: number): number {\n"
                    "    if (n < 2) return other.size(n);\n"
                    "    return this.size(n-1) + this.size(n-2);\n"
                    "  }\n"
                    "}\n"
                )
            }
        )
        result = invoke_cli(CliRunner(), ["algo", "--only", "detect_branching_recursion"], cwd=proj, json_mode=True)
        report = parse_json_output(result, "algo")
        assert not report["summary"]["partial_success"]
        assert sorted(f["location"] for f in report["findings"]) == ["counts.ts:3", "counts.ts:8"]

    def test_branching_recursion_skips_fib(self, project_factory, monkeypatch):
        """Fibonacci is handled by its own detector — skip here."""
        proj = project_factory(
            {
                "math.py": ("def fib(n):\n    if n <= 1:\n        return n\n    return fib(n - 1) + fib(n - 2)\n"),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_branching_recursion
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_branching_recursion(conn)
            assert len(hits) == 0

    def test_branching_recursion_skips_explicit_depth_guard(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "src/case.ts": (
                    "export function findSnakeCaseKeysDeep(value: any, path = ''): string[] {\n"
                    "  if (!value || typeof value !== 'object') return []\n"
                    "  let keys: string[] = []\n"
                    "  for (const key of Object.keys(value)) {\n"
                    "    const nextPath = path ? `${path}.${key}` : key\n"
                    "    if (path.split('.').length < 5) {\n"
                    "      keys = keys.concat(findSnakeCaseKeysDeep(value[key], nextPath))\n"
                    "      keys = keys.concat(findSnakeCaseKeysDeep({ nested: value[key] }, nextPath))\n"
                    "    }\n"
                    "  }\n"
                    "  return keys\n"
                    "}\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_branching_recursion
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_branching_recursion(conn)
            assert len(hits) == 0

    def test_io_in_loop_skips_tanstack_query_cache_updates(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "src/query.ts": (
                    "export function updateCache(items: any[], qc: any) {\n"
                    "  for (const item of items) {\n"
                    "    qc.setQueryData(['resource', item.id], item)\n"
                    "  }\n"
                    "}\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_io_in_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_io_in_loop(conn)
            assert len(hits) == 0

    def test_detect_quadratic_string(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "builder.py": (
                    "def build_report(lines):\n"
                    "    output = ''\n"
                    "    for line in lines:\n"
                    "        output += line + '\\n'\n"
                    "    return output\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_quadratic_string
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_quadratic_string(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "quadratic-string"
            assert hits[0]["confidence"] == "high"

    def test_detect_loop_invariant_call(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "work.py": (
                    "def process_all(items):\n"
                    "    for item in items:\n"
                    "        cfg = get_config()\n"
                    "        do_work(item, cfg)\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_loop_invariant_call
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_loop_invariant_call(conn)
            assert len(hits) >= 1
            assert hits[0]["task_id"] == "loop-invariant-call"
            assert "get_config" in hits[0]["reason"]

    def test_loop_invariant_suppresses_logging(self, project_factory, monkeypatch):
        """print/log calls are intentionally per-iteration — don't flag."""
        proj = project_factory(
            {
                "work.py": (
                    "def process_all(items):\n    for item in items:\n        print(item)\n        log(item)\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_loop_invariant_call
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_loop_invariant_call(conn)
            assert len(hits) == 0

    def test_loop_invariant_suppresses_qualified_append(self, project_factory, monkeypatch):
        """Qualified intentional calls like out.append(...) should be suppressed."""
        proj = project_factory(
            {
                "work.py": (
                    "def collect(items):\n"
                    "    out = []\n"
                    "    for item in items:\n"
                    "        out.append(item)\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_loop_invariant_call
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_loop_invariant_call(conn)
            assert len(hits) == 0

    @pytest.mark.parametrize("clock", ["time.monotonic", "time.time"])
    def test_loop_invariant_suppresses_clock_reads(self, project_factory, monkeypatch, clock):
        proj = project_factory(
            {
                "work.py": (
                    "import time\n"
                    "def collect(items):\n"
                    "    stamps = []\n"
                    "    for item in items:\n"
                    f"        stamps.append({clock}())\n"
                    "    return stamps\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_loop_invariant_call
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert detect_loop_invariant_call(conn) == []

    def test_exception_constructor_on_raise_path_is_not_hoistable(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "work.py": (
                    "def require_all(items):\n"
                    "    for item in items:\n"
                    "        if item is None:\n"
                    "            raise ValueError('missing item')\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_loop_invariant_call
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert detect_loop_invariant_call(conn) == []

    def test_real_hoistable_call_remains_positive(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "work.py": "def work(items):\n    for item in items:\n        cfg = load_config()\n        use(item, cfg)\n"
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_loop_invariant_call
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            assert detect_loop_invariant_call(conn)

    def test_bounded_loop_lowers_confidence(self, project_factory, monkeypatch):
        """Nested loops over range(3) should get confidence lowered."""
        proj = project_factory(
            {
                "grid.py": (
                    "def check_grid(data):\n"
                    "    for i in range(3):\n"
                    "        for j in range(3):\n"
                    "            if data[i] > data[j]:\n"
                    "                data[i], data[j] = data[j], data[i]\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import run_detectors
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            findings = run_detectors(conn)
            # Any findings on this small bounded grid should have lowered confidence
            for f in findings:
                if f["symbol_name"] == "check_grid" or "check_grid" in f.get("symbol_name", ""):
                    assert f["confidence"] != "high", f"Bounded loop finding should not be high confidence: {f}"


def test_append_then_join_is_not_loop_concat(project_factory, monkeypatch):
    proj = project_factory(
        {
            "builder.py": (
                "def render(items):\n"
                "    parts = []\n"
                "    for item in items:\n"
                "        parts.append(str(item))\n"
                "    return ''.join(parts)\n"
            ),
        }
    )
    monkeypatch.chdir(proj)
    from roam.catalog.detectors import detect_string_concat_loop
    from roam.db.connection import open_db

    with open_db(readonly=True, project_root=proj) as conn:
        assert detect_string_concat_loop(conn) == []


def test_deadline_bounded_sleep_loop_is_not_busy_wait(project_factory, monkeypatch):
    proj = project_factory(
        {
            "waiter.py": (
                "import time\n"
                "def consume(flag, timeout):\n"
                "    deadline = time.monotonic() + timeout\n"
                "    while not flag.value and time.monotonic() < deadline:\n"
                "        time.sleep(0.01)\n"
                "    return flag.value\n"
            ),
        }
    )
    monkeypatch.chdir(proj)
    from roam.catalog.detectors import detect_busy_wait
    from roam.db.connection import open_db

    with open_db(readonly=True, project_root=proj) as conn:
        assert detect_busy_wait(conn) == []


# ============================================================================
# Rich evidence / profile tests
# ============================================================================


class TestAlgoRicher:
    """Coverage for richer evidence, framework packs, runtime fusion, and profiles."""

    def test_io_in_loop_framework_fix_hint(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "service.py": (
                    "class User:\n"
                    "    objects = None\n"
                    "\n"
                    "def load_users(ids):\n"
                    "    out = []\n"
                    "    for uid in ids:\n"
                    "        out.append(User.objects.get(uid))\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_io_in_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_io_in_loop(conn)
            assert len(hits) >= 1
            assert any("django-orm" in (h.get("reason") or "") for h in hits)
            assert any("select_related" in (h.get("fix") or "") for h in hits)

    def test_runtime_evidence_is_attached(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.py": (
                    "def fetch_users(ids):\n"
                    "    out = []\n"
                    "    for uid in ids:\n"
                    "        out.append(query(uid))\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import run_detectors
        from roam.db.connection import open_db

        with open_db(readonly=False, project_root=proj) as conn:
            sym = conn.execute("SELECT id FROM symbols WHERE name = 'fetch_users' LIMIT 1").fetchone()
            assert sym is not None
            conn.execute(
                "INSERT INTO runtime_stats "
                "(symbol_id, symbol_name, trace_source, call_count, p99_latency_ms, error_rate) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sym["id"], "fetch_users", "generic", 5000, 450.0, 0.01),
            )
            conn.commit()

            hits = run_detectors(conn, task_filter="io-in-loop")
            assert len(hits) >= 1
            hit = hits[0]
            runtime = hit.get("evidence", {}).get("runtime", {})
            assert runtime.get("call_count", 0) >= 5000
            assert "runtime:" in hit.get("reason", "")

    def test_runtime_db_semantics_raise_impact_score(self, project_factory, monkeypatch):
        """OTel DB semantic attributes should increase runtime impact signal quality."""
        proj = project_factory(
            {
                "fetcher.py": (
                    "def fetch_users(ids):\n"
                    "    out = []\n"
                    "    for uid in ids:\n"
                    "        out.append(query(uid))\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import run_detectors
        from roam.db.connection import open_db

        with open_db(readonly=False, project_root=proj) as conn:
            sym = conn.execute("SELECT id FROM symbols WHERE name = 'fetch_users' LIMIT 1").fetchone()
            assert sym is not None

            conn.execute("DELETE FROM runtime_stats")
            conn.execute(
                "INSERT INTO runtime_stats "
                "(symbol_id, symbol_name, trace_source, call_count, p99_latency_ms, error_rate) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sym["id"], "fetch_users", "generic", 1200, 160.0, 0.0),
            )
            generic_hits = run_detectors(conn, task_filter="io-in-loop")
            generic_hit = next(
                (h for h in generic_hits if "fetch_users" in h.get("symbol_name", "")),
                None,
            )
            assert generic_hit is not None

            conn.execute("DELETE FROM runtime_stats")
            conn.execute(
                "INSERT INTO runtime_stats "
                "(symbol_id, symbol_name, trace_source, call_count, p99_latency_ms, error_rate, "
                "otel_db_system, otel_db_operation, otel_db_statement_type) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sym["id"],
                    "fetch_users",
                    "otel",
                    1200,
                    160.0,
                    0.0,
                    "postgresql",
                    "DELETE",
                    "DELETE",
                ),
            )
            otel_hits = run_detectors(conn, task_filter="io-in-loop")
            otel_hit = next(
                (h for h in otel_hits if "fetch_users" in h.get("symbol_name", "")),
                None,
            )
            assert otel_hit is not None
            assert otel_hit["impact_score"] > generic_hit["impact_score"]

            runtime = otel_hit.get("evidence", {}).get("runtime", {})
            assert runtime.get("db_system") == "postgresql"
            assert runtime.get("db_operation") == "DELETE"

    def test_strict_profile_filters_low_confidence(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "search.py": (
                    "def search_sorted(items, target):\n"
                    "    for i, x in enumerate(items):\n"
                    "        if x == target:\n"
                    "            return i\n"
                    "    return -1\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import run_detectors
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            balanced = run_detectors(conn, task_filter="search-sorted", profile="balanced")
            strict = run_detectors(conn, task_filter="search-sorted", profile="strict")
            assert len(balanced) >= 1
            assert len(strict) == 0

    def test_algo_json_includes_profile_evidence_and_fix(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.py": (
                    "import requests\n"
                    "def fetch_users(urls):\n"
                    "    out = []\n"
                    "    for url in urls:\n"
                    "        out.append(requests.get(url))\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        runner = CliRunner()
        result = invoke_cli(
            runner,
            ["algo", "--task", "io-in-loop", "--profile", "aggressive"],
            cwd=proj,
            json_mode=True,
        )
        data = parse_json_output(result, "algo")
        assert data["summary"]["profile"] == "aggressive"
        findings = data.get("findings", [])
        assert len(findings) >= 1
        finding = findings[0]
        assert "evidence" in finding
        assert "evidence_path" in finding
        assert finding.get("fix", "") != ""

    def test_detector_metadata_and_impact_score(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.py": (
                    "import requests\n"
                    "def fetch_users(urls):\n"
                    "    out = []\n"
                    "    for url in urls:\n"
                    "        out.append(requests.get(url))\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import run_detectors
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            findings, meta = run_detectors(conn, task_filter="io-in-loop", return_meta=True)
            assert len(findings) >= 1
            f = findings[0]
            assert f.get("precision") in {"high", "medium", "low"}
            assert f.get("impact") in {"high", "medium", "low"}
            assert isinstance(f.get("impact_score"), float)
            assert f.get("impact_band") in {"high", "medium", "low"}
            assert "io-in-loop" in meta.get("detector_metadata", {})

    def test_complexity_pressure_raises_impact_score(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.py": (
                    "import requests\n"
                    "def fetch_simple(urls):\n"
                    "    out = []\n"
                    "    for u in urls:\n"
                    "        out.append(requests.get(u))\n"
                    "    return out\n"
                    "\n"
                    "def fetch_complex(urls, a, b, c, d):\n"
                    "    out = []\n"
                    "    if a:\n"
                    "        mode = 'x'\n"
                    "    else:\n"
                    "        mode = 'y'\n"
                    "    if b:\n"
                    "        mode = mode + '1'\n"
                    "    if c:\n"
                    "        mode = mode + '2'\n"
                    "    if d:\n"
                    "        mode = mode + '3'\n"
                    "    for u in urls:\n"
                    "        out.append(requests.get(u))\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import run_detectors
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = run_detectors(conn, task_filter="io-in-loop")
            simple_hit = next((h for h in hits if "fetch_simple" in h.get("symbol_name", "")), None)
            complex_hit = next((h for h in hits if "fetch_complex" in h.get("symbol_name", "")), None)
            assert simple_hit is not None
            assert complex_hit is not None
            assert "complexity" in complex_hit.get("evidence", {})
            assert complex_hit["impact_score"] > simple_hit["impact_score"]

    def test_io_in_loop_guard_hints_reduce_confidence(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "service.py": (
                    "class User:\n"
                    "    objects = None\n"
                    "\n"
                    "def load_users(ids):\n"
                    "    users = User.objects.select_related('team').all()\n"
                    "    out = []\n"
                    "    for uid in ids:\n"
                    "        out.append(User.objects.get(uid))\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        from roam.catalog.detectors import detect_io_in_loop
        from roam.db.connection import open_db

        with open_db(readonly=True, project_root=proj) as conn:
            hits = detect_io_in_loop(conn)
            assert len(hits) >= 1
            hit = hits[0]
            assert hit["confidence"] != "high"
            assert "guard_hints" in hit.get("evidence", {})

    def test_algo_sarif_contains_fingerprint_codeflow_and_fix(self, project_factory, monkeypatch):
        proj = project_factory(
            {
                "fetcher.py": (
                    "import requests\n"
                    "def fetch_users(urls):\n"
                    "    out = []\n"
                    "    for url in urls:\n"
                    "        out.append(requests.get(url))\n"
                    "    return out\n"
                ),
            }
        )
        monkeypatch.chdir(proj)
        runner = CliRunner()
        result = invoke_cli(
            runner,
            ["--sarif", "algo", "--task", "io-in-loop"],
            cwd=proj,
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data.get("version") == "2.1.0"
        runs = data.get("runs", [])
        assert runs
        results = runs[0].get("results", [])
        assert results
        res = results[0]
        assert "partialFingerprints" in res
        assert "primaryLocationLineHash" in res["partialFingerprints"]
        assert "codeFlows" in res
        assert "fixes" in res
