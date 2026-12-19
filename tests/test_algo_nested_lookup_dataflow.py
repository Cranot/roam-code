"""Dataflow tightening for ``detect_nested_lookup`` (W36 dogfood #7).

The detector historically fired on the triplet
``has_nested_loops + subscript_in_loops + loop_with_compare`` which
matches both real O(n*m) hash-joinable lookups AND streaming output
(row*col CSV emission) AND matrix render. The 2026-05 PHP dogfood
clocked ~85% false positives.

The fix adds a fourth required signal — ``loop_eq_with_dependent_write``
— set only when the inner loop body contains BOTH

  1. an equality comparison between two different per-iteration variables
     (``$e->code === $t->code`` / ``a['k'] == b['k']``), AND
  2. an accumulator write (assignment or call) gated by that equality.

Streaming output (no equality), bare equality with no write, and writes
without per-iteration equality all return signal=0 and are no longer
flagged.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from tests.conftest import invoke_cli, parse_json_output


def test_repeated_lookup_baseline_rechecks_field_and_missing_policy(project_factory, tmp_path):
    query = "def pick(keys, rows):\n    for key in keys:\n        yield next(r for r in rows if r['id'] == key)\n"
    files = {f"{name}.py": query for name in ("field", "missing", "same", "moved")}
    before = project_factory(files)
    after = project_factory(
        {
            **files,
            "field.py": query.replace("'id'", "'sku'"),
            "missing.py": query.replace("next(r", "next((r").replace("key)", "key), None)"),
            "moved.py": "\n" + query,
        }
    )
    args = ["algo", "--task", "repeated-lookup", "--limit", "0"]

    def scan(repo, *extra):
        result = invoke_cli(CliRunner(), [*args, *extra], cwd=repo, json_mode=True)
        data = parse_json_output(result, "algo")
        assert not data["summary"]["partial_success"]
        return data["findings"]

    old = scan(before)
    assert len(old) == 4
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"findings": old}), encoding="utf-8")
    assert not scan(before, "--since", str(baseline))
    changed = scan(after, "--since", str(baseline))
    assert {f["location"] for f in changed} == {"field.py:3", "missing.py:3", "moved.py:4"}

    def fingerprints(repo):
        result = invoke_cli(CliRunner(), ["--sarif", *args], cwd=repo)
        rows = json.loads(result.stdout)["runs"][0]["results"]
        assert len(rows) == 4
        return [r["partialFingerprints"] for r in rows]

    prev, current = fingerprints(before), fingerprints(after)
    for key in ("primaryLocationLineHash", "roamFindingFingerprint/v1"):
        assert len({r[key] for r in prev} & {r[key] for r in current}) == 1
    old[0]["evidence"]["lookup"].pop("missing")
    baseline.write_text(json.dumps({"findings": old}), encoding="utf-8")
    assert len(scan(before, "--since", str(baseline))) == 1


def test_repeated_lookup_preserves_consumer_semantics(project_factory, monkeypatch):
    proj = project_factory(
        {
            "Groups.php": """<?php
class Groups {
    public function build($ids, $rows) {
        $cards = Card::query()->whereKey($ids)->get(['id']);
        foreach (keysFor($rows) as $id) {
            $first = $cards->firstWhere('id', $id);
            $all = array_values(array_filter($rows, static fn ($row) => $row['id'] === $id));
            emit($first, $all);
        }
    }

    public function different($ids, $rows, $builder, $groups, $fixed) {
        foreach ($ids as $id) {
            $builder->firstWhere('id', $id);
            $local = $groups->get($id);
            $local->firstWhere('id', $id);
            array_filter($rows, fn ($row) => $row['id'] === $fixed);
            array_filter($rows, fn ($row) => $row['id'] == $id);
            array_filter($rows, fn ($row) => $row['id'] === $id, ARRAY_FILTER_USE_KEY);
        }
    }

    public function growing($ids, $rows) {
        foreach ($ids as $id) {
            $rows[] = make($id);
            array_filter($rows, fn ($r) => $r['id'] === $id);
        }
    }
}
""",
            "pick.py": "def pick(keys, rows):\n    for key in keys:\n        yield next(r for r in rows if r['id'] == key)\n",
            "pick.ts": """export function pick(keys: number[], rows: Item[]) {
  for (const key of keys) {
    const first = rows.find(row => row.id === key)
    emit(first)
  }
}
""",
            "Pick.vue": """<script setup lang="ts">
watch(keys, keys => {
    for (const key of keys) {
        emit(rows.find(row => row.id === key))
    }
})
</script>
""",
        }
    )
    monkeypatch.chdir(proj)

    def scan(*extra):
        args = ["algo", "--task", "repeated-lookup", "--limit", "0", *extra]
        return parse_json_output(invoke_cli(CliRunner(), args, cwd=proj, json_mode=True), "algo")

    data = scan()
    assert not data["summary"]["partial_success"]
    assert data["summary"]["lookup_scan"]["files_checked"] == 4
    hits = data["findings"]
    assert len(hits) == 5
    assert all(f["review_only"] and not f["suggested_way"] for f in hits)
    lookup = {f["location"]: f["evidence"]["lookup"] for f in hits}
    assert set(lookup) == {"Groups.php:6", "Groups.php:7", "pick.py:3", "pick.ts:3", "Pick.vue:4"}
    assert lookup["Groups.php:7"]["demand"] == "all"
    assert lookup["Groups.php:7"]["missing"] == "empty"
    assert lookup["Groups.php:6"]["demand"] == "first"
    assert lookup["Groups.php:6"]["missing"] == "null"
    assert lookup["pick.py:3"]["missing"] == "raises"
    assert lookup["pick.ts:3"]["missing"] == "undefined"
    assert all(d["field"] == "id" for d in lookup.values())
    group = data["summary"]["lookup_patterns"][0]
    assert group == {
        "field": "id",
        "demand": "first",
        "missing": "undefined",
        "equality": "strict",
        "sites": 2,
        "files": 2,
    }
    page = parse_json_output(
        invoke_cli(CliRunner(), ["algo", "--task", "repeated-lookup", "--limit", "1"], cwd=proj, json_mode=True), "algo"
    )
    assert len(page["findings"]) == 1 and page["summary"]["lookup_patterns"] == [group]
    from roam.catalog.detectors import run_detectors
    from roam.db.connection import open_db

    with open_db(readonly=True, project_root=proj) as conn:
        assert "repeated-lookup" not in run_detectors(conn, return_meta=True)[1]["detector_metadata"]
    scoped = scan("--path", "Groups.php")
    assert scoped["summary"]["lookup_scan"]["files_checked"] == 1
    assert len(scoped["findings"]) == 2
    args = ["--sarif", "algo", "--task", "repeated-lookup"]
    results = json.loads(invoke_cli(CliRunner(), args, cwd=proj).output)["runs"][0]["results"]
    assert len(results) == 5 and all(r["properties"]["lookup"] and "fixes" not in r for r in results)
    from roam.catalog import python_idioms

    read = python_idioms._file_text

    def fail_one(conn, fid, **kwargs):
        text = read(conn, fid, **kwargs)
        return None if text and "def pick" in text else text

    monkeypatch.setattr(python_idioms, "_file_text", fail_one)
    degraded = scan()
    assert degraded["summary"]["partial_success"] and len(degraded["findings"]) == 4
    assert degraded["summary"]["lookup_scan"]["unreadable"] == 1
    assert "incomplete" in degraded["summary"]["verdict"].lower()


# Shape of the real PHP smell named in the dogfood:
# ``InsuranceReportController::annualFundSummary``. Per-iteration
# equality + a write gated by that equality.
_PHP_TRUE_FILTERED_LOOKUP = """<?php
class InsuranceReportController {
    public function annualFundSummary($templates, $existing, $skipCodes) {
        $matched = [];
        foreach ($templates as $t) {
            if (in_array($t->code, $skipCodes)) {
                continue;
            }
            foreach ($existing as $e) {
                if ($e->code === $t->code) {
                    if ($e->active) {
                        $matched[$t->id] = $e;
                    } else {
                        $matched[$t->id] = null;
                    }
                }
            }
        }
        return $matched;
    }
}
"""

# Streaming output: nested foreach * column emission. Pre-fix this would
# have flagged because the triplet (nested loops + subscript + compare
# from the ``!== null`` / ``> 0`` checks) all evaluate to 1. The new
# signal returns 0 because the if-condition is not an equality between
# two per-iter vars.
_PHP_STREAMING_OUTPUT = """<?php
class CsvExporter {
    public function emitCsv($rows, $columns, $delim) {
        $csv = [];
        foreach ($rows as $row) {
            foreach ($columns as $col) {
                if ($row[$col] !== null) {
                    if (strlen($row[$col]) > 0) {
                        $csv[] = $row[$col];
                    } else {
                        $csv[] = $delim;
                    }
                }
            }
        }
        return implode($delim, $csv);
    }
}
"""

# Equality on per-iteration keys but no dependent write — side-effect
# only. Not a lookup pattern.
_PHP_EQUALITY_ONLY = """<?php
class MatchPrinter {
    public function reportMatches($a, $b, $logger) {
        foreach ($a as $x) {
            foreach ($b as $y) {
                if ($x === $y) {
                    if ($logger) {
                        $logger->info("match");
                    } else {
                        echo "match";
                    }
                }
            }
        }
    }
}
"""

# Write inside conditional but the condition isn't a per-iteration
# equality — it's a unary threshold check. Not a lookup pattern.
_PHP_WRITE_WITHOUT_EQUALITY = """<?php
class Filter {
    public function filterAndCollect($a, $b, $threshold) {
        $out = [];
        foreach ($a as $x) {
            foreach ($b as $y) {
                if ($y > 0) {
                    if ($y > $threshold) {
                        $out[] = $y;
                    } else {
                        $out[] = $threshold;
                    }
                }
            }
        }
        return $out;
    }
}
"""


def _matches_name(hit: dict, target: str) -> bool:
    """Detector hits store the symbol under ``symbol_name`` (qualified or
    bare). Match by suffix so both ``InsuranceReportController\\annualFundSummary``
    and ``annualFundSummary`` pass.
    """
    sym = hit.get("symbol_name") or hit.get("symbol") or hit.get("name") or ""
    if not sym:
        return False
    tail = sym.rsplit("\\", 1)[-1].rsplit(".", 1)[-1].rsplit("::", 1)[-1]
    return tail == target


def test_true_filtered_lookup_flagged(project_factory, monkeypatch):
    """Real PHP filtered lookup (annualFundSummary shape): equality on
    per-iteration keys + a dependent write inside the conditional.
    Must be flagged."""
    proj = project_factory({"src/InsuranceReportController.php": _PHP_TRUE_FILTERED_LOOKUP})
    monkeypatch.chdir(proj)
    from roam.catalog.detectors import detect_nested_lookup
    from roam.db.connection import open_db

    with open_db(readonly=True, project_root=proj) as conn:
        hits = detect_nested_lookup(conn)
        flagged = [h for h in hits if _matches_name(h, "annualFundSummary")]
        assert flagged, (
            "annualFundSummary is the canonical real-world hash-join "
            f"candidate; detector must flag it. Got hits: {hits}"
        )
        assert flagged[0]["task_id"] == "nested-lookup"


def test_streaming_output_not_flagged(project_factory, monkeypatch):
    """Streaming row*col output: pre-fix the triplet matched, but there's
    no per-iteration equality. New signal returns 0 — must NOT flag."""
    proj = project_factory({"src/CsvExporter.php": _PHP_STREAMING_OUTPUT})
    monkeypatch.chdir(proj)
    from roam.catalog.detectors import detect_nested_lookup
    from roam.db.connection import open_db

    with open_db(readonly=True, project_root=proj) as conn:
        hits = detect_nested_lookup(conn)
        flagged = [h for h in hits if _matches_name(h, "emitCsv")]
        assert not flagged, (
            "emitCsv is a streaming output loop; intrinsically O(n*m) "
            f"but not hash-joinable. Must NOT be flagged. Got: {flagged}"
        )


def test_equality_alone_not_flagged(project_factory, monkeypatch):
    """Equality test on per-iteration keys without a dependent write
    (side-effect only) — not a lookup pattern. Must NOT be flagged."""
    proj = project_factory({"src/MatchPrinter.php": _PHP_EQUALITY_ONLY})
    monkeypatch.chdir(proj)
    from roam.catalog.detectors import detect_nested_lookup
    from roam.db.connection import open_db

    with open_db(readonly=True, project_root=proj) as conn:
        hits = detect_nested_lookup(conn)
        flagged = [h for h in hits if _matches_name(h, "reportMatches")]
        assert not flagged, (
            f"reportMatches has equality but only side-effect output — not a join. Must NOT be flagged. Got: {flagged}"
        )


def test_write_without_equality_not_flagged(project_factory, monkeypatch):
    """Write inside a conditional whose predicate isn't a per-iteration
    equality — not a lookup pattern. Must NOT be flagged."""
    proj = project_factory({"src/Filter.php": _PHP_WRITE_WITHOUT_EQUALITY})
    monkeypatch.chdir(proj)
    from roam.catalog.detectors import detect_nested_lookup
    from roam.db.connection import open_db

    with open_db(readonly=True, project_root=proj) as conn:
        hits = detect_nested_lookup(conn)
        flagged = [h for h in hits if _matches_name(h, "filterAndCollect")]
        assert not flagged, (
            "filterAndCollect writes inside a threshold check, not a "
            f"per-iter equality. Must NOT be flagged. Got: {flagged}"
        )


@pytest.mark.parametrize("old_version", [None, "0.9.0"], ids=["missing", "outdated"])
def test_incremental_rebuilds_stale_math_signals(project_factory, cli_runner, monkeypatch, old_version):
    """Same sum, different owner. Neither mtime nor an extractor stamp catches this."""
    from roam.cli import cli
    from roam.db.connection import open_db
    from roam.index.indexer import Indexer

    negative = (
        _PHP_TRUE_FILTERED_LOOKUP.replace("===", "!==")
        .replace("annualFundSummary", "annualNegative")
        .replace("InsuranceReportController", "OtherController")
    )
    project = project_factory({"eq.php": _PHP_TRUE_FILTERED_LOOKUP, "ne.php": negative, "config.py": "VALUE = 1\n"})
    monkeypatch.chdir(project)

    def query(command="algo"):
        result = cli_runner.invoke(cli, ["--json", command, "--task", "nested-lookup", "--limit", "0"])
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    def locations():
        return [row["location"] for row in query()["findings"]]

    assert locations() == ["eq.php:3"]
    with open_db() as conn:
        notes = json.loads(conn.execute("SELECT notes FROM index_manifest ORDER BY id DESC LIMIT 1").fetchone()[0])
        notes.pop("math_signals_version", None)
        if old_version is not None:
            notes["math_signals_version"] = old_version
        conn.execute("UPDATE index_manifest SET notes = ?", (json.dumps(notes),))
        swapped = conn.execute("UPDATE math_signals SET loop_eq_with_dependent_write=1-loop_eq_with_dependent_write")
        assert swapped.rowcount == 2

    assert locations() == ["ne.php:3"]
    stale = query("math")
    parsed = []
    original = Indexer._process_single_file

    def trace(self, conn, rel_path, *args, **kwargs):
        parsed.append(rel_path)
        return original(self, conn, rel_path, *args, **kwargs)

    monkeypatch.setattr(Indexer, "_process_single_file", trace)
    result = cli_runner.invoke(cli, ["--json", "index"])
    assert result.exit_code == 0, result.output
    assert locations() == ["eq.php:3"]
    assert sorted(parsed) == ["eq.php", "ne.php"]
    assert stale["summary"]["partial_success"]
    assert "math signals" in stale["_meta"]["index_state_reason"]
    assert "roam index" in stale["_meta"]["index_state_reason"]
    assert "math signals" in stale["summary"]["verdict"]
    assert "roam index" in stale["summary"]["verdict"]
    assert not query()["summary"]["partial_success"]
    parsed.clear()
    result = cli_runner.invoke(cli, ["--json", "index"])
    assert result.exit_code == 0, result.output
    assert not parsed
    assert locations() == ["eq.php:3"]


def test_math_signal_version_controls_doctor_and_queries(project_factory, cli_runner, monkeypatch):
    """A stamped zero can be correct. A nonzero on an old generation is still unverified."""
    from roam.cli import cli
    from roam.commands.cmd_doctor import _check_stale_math_signal_column
    from roam.db.connection import open_db

    project = project_factory({"app.py": "def simple():\n    return 0\n"})
    monkeypatch.chdir(project)
    assert _check_stale_math_signal_column()["passed"]
    with open_db() as conn:
        conn.execute("UPDATE math_signals SET loop_eq_with_dependent_write=1")
        conn.execute("UPDATE index_manifest SET notes = '{}'")
    check = _check_stale_math_signal_column()
    assert not check["passed"]
    assert "roam index" in check["detail"]
    assert "version" in check["detail"]
    for command in ["algo", "math"]:
        result = cli_runner.invoke(cli, ["--json", command, "--task", "nested-lookup"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["summary"]["partial_success"]
        assert "math signals" in data["_meta"]["index_state_reason"]
        assert "math signals" in data["summary"]["verdict"]
        assert "ran cleanly" not in data["summary"]["verdict"]
        text = cli_runner.invoke(cli, [command, "--task", "nested-lookup"])
        assert text.exit_code == 0, text.output
        assert f"VERDICT: {data['summary']['verdict']}" in text.stdout
        sarif = cli_runner.invoke(cli, ["--sarif", command, "--task", "nested-lookup"])
        assert sarif.exit_code == 0, sarif.output
        assert "math signals" in json.dumps(json.loads(sarif.stdout)["runs"][0]["invocations"])
    result = cli_runner.invoke(cli, ["--json", "search", "simple"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["_meta"]["index_state"] == "fresh"

    # Signal drift must never mask actual source edits or bypass strict refusal.
    (project / "app.py").write_text("def renamed():\n    return 1\n")
    monkeypatch.setenv("ROAM_REFUSE_STALE_INDEX", "1")
    result = cli_runner.invoke(cli, ["--json", "algo", "--task", "nested-lookup"])
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error_code"] == "INDEX_STALE"


def test_math_signal_failure_retries_only_the_incomplete_file(project_factory, cli_runner, monkeypatch):
    from roam.cli import cli
    from roam.commands.cmd_doctor import _check_stale_math_signal_column
    from roam.index import complexity

    project = project_factory({"eq.php": _PHP_TRUE_FILTERED_LOOKUP, "good.py": "def simple(): pass\n"}, index=False)
    monkeypatch.chdir(project)
    visits = []
    original = complexity.compute_and_store

    def flaky(conn, file_id, tree, source):
        visits.append(source)
        if b"<?php" in source and visits.count(source) == 1:
            raise RuntimeError("signal failure")
        return original(conn, file_id, tree, source)

    monkeypatch.setattr(complexity, "compute_and_store", flaky)
    result = cli_runner.invoke(cli, ["--json", "index"])
    assert result.exit_code == 0, result.output
    assert len(visits) == 2
    assert not _check_stale_math_signal_column()["passed"]
    result = cli_runner.invoke(cli, ["--json", "algo", "--task", "nested-lookup"])
    assert result.exit_code == 0, result.output
    assert "incomplete" in json.loads(result.stdout)["_meta"]["index_state_reason"]
    result = cli_runner.invoke(cli, ["--json", "index"])
    assert result.exit_code == 0, result.output
    assert len(visits) == 3
    assert _check_stale_math_signal_column()["passed"]
    result = cli_runner.invoke(cli, ["--json", "algo", "--task", "nested-lookup"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert not data["summary"]["partial_success"]
    assert [row["location"] for row in data["findings"]] == ["eq.php:3"]
