"""Keep algorithm guidance on the canonical CLI name and real MCP presets."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from roam.cli import cli
from roam.commands.cmd_math import math_cmd
from roam.surface_counts import mcp_preset_members
from tests._helpers.repo_root import repo_root

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


ROOT = repo_root()


def test_algo_mcp_can_request_the_remaining_sites(monkeypatch):
    import inspect

    pytest.importorskip("mcp")
    from roam import mcp_server

    calls = []

    def fake_run(args, root):
        calls.append((args, root))
        return {"summary": {"verdict": "fixture"}}

    monkeypatch.setattr(mcp_server, "_run_roam", fake_run)
    dispatch = inspect.unwrap(mcp_server.algo)
    dispatch("repeated-lookup", "", ".")
    dispatch("repeated-lookup", "", ".", limit=0)
    assert calls == [
        (["algo", "--task", "repeated-lookup"], "."),
        (["algo", "--task", "repeated-lookup", "--limit", "0"], "."),
    ]


def test_algo_capability_presets_match_registered_membership():
    # Use the canonical AST-derived registry, not a second handwritten tool list.
    from roam.capability import REGISTRY

    cap = REGISTRY.get("algo")
    assert cap is not None
    actual = {name for name, tools in mcp_preset_members().items() if "roam_algo" in tools}
    assert actual, "An empty inventory cannot establish correct exposure"
    assert "core" not in actual  # This correction must not widen the default preset.
    assert set(cap.mcp_preset) == actual
    catalog = json.loads(json.dumps(REGISTRY.as_registry_catalog()))
    emitted = next(item for item in catalog["capabilities"] if item["name"] == "algo")
    assert set(emitted["mcp_preset"]) == actual


def test_algo_help_uses_canonical_followup_commands():
    result = CliRunner().invoke(cli, ["algo", "--help"], terminal_width=160)
    assert result.exit_code == 0, result.output
    help_text = " ".join(result.output.split())
    assert "Primary name: algo. Alias: math" in help_text
    assert "roam algo --list-frameworks" in help_text
    assert "roam algo --list-detectors" in help_text
    assert "roam --json algo" in help_text
    assert "roam math" not in help_text


def test_llms_algorithm_guidance_names_primary_before_legacy_alias():
    text = (ROOT / "templates/distribution/landing-page/llms.txt").read_text(encoding="utf-8")
    assert "roam algo (legacy alias: roam math)" in text
    assert "roam math (alias roam algo)" not in text
    assert "-> math/algo" not in text
    assert "`ROAM_MCP_PRESET=review`" in text
    assert "roam_algo" in mcp_preset_members()["review"]


@pytest.mark.parametrize("name", ["algo", "math"])
def test_canonical_and_legacy_alias_retain_index_free_task_listing(name, monkeypatch, tmp_path):
    # Temporary cwd prevents depending on this checkout's index; forbid auto-index.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ROAM_NO_AUTO_INDEX", "1")
    result = CliRunner().invoke(cli, ["--json", "--budget", "0", name, "--list-tasks"])
    assert result.exit_code == 0, result.output
    # Click's combined output includes the alias deprecation on stderr.
    data = json.loads(result.stdout)
    assert data["command"] == "algo"
    assert data["summary"]["partial_success"] is False
    assert data["summary"]["task_count"] == len(data["tasks"]) > 0
    assert not (tmp_path / ".roam").exists()


def test_catalog_cases_detect_lost_order_and_line_offsets(review_cases):
    from collections import deque

    loses_duplicate = merges_types = False
    for case in review_cases("repeated-lookup"):
        buckets = {}
        for index, key in enumerate(case["keys"]):
            buckets.setdefault((type(key), key), []).append(index)
        matches = [buckets.get((type(q), q), []) for q in case["queries"]]
        assert matches == case["all"]
        assert [next(iter(group), None) for group in matches] == case["first"]
        loses_duplicate |= [group[-1] if group else None for group in matches] != case["first"]
        merges_types |= [
            [i for i, key in enumerate(case["keys"]) if str(key) == str(q)] for q in case["queries"]
        ] != case["all"]
    assert loses_duplicate and merges_types

    missed_tail = wrong_winner = False
    for case in review_cases("py-first-result"):
        scores = case["scores"]
        rows = list(range(len(scores)))
        for variant in ("sorted", "min", "skip-tail"):
            visits = []

            def score(i):
                visits.append(i)
                if scores[i] is None:
                    raise ValueError(i)
                return scores[i]

            try:
                if variant == "sorted":
                    ranking = sorted(rows, key=score)
                    assert ranking == case["order"]
                    winner = ranking[0] if ranking else None
                else:
                    winner = min(rows[:1] if variant == "skip-tail" else rows, key=score, default=None)
            except ValueError as exc:
                assert exc.args == (case["error_at"],)
            else:
                if variant == "skip-tail":
                    missed_tail |= "error_at" in case
                    wrong_winner |= bool(case.get("order")) and winner != case["order"][0]
                    continue
                assert "error_at" not in case
                assert winner == next(iter(case["order"]), None)
            assert visits == case["visits"]
    assert missed_tail and wrong_winner
    with pytest.raises(IndexError):
        sorted([])[0]
    with pytest.raises(ValueError):
        min([])

    lost_reset = previous_end = 0
    for case in review_cases("py-prefix-recount"):
        text = case["text"]
        base = case["start_line"]
        expected = case["expected_lines"]
        assert expected == [base + text[:i].count("\n") for spans in case["passes"] for i, _ in spans]
        for variant in ("cursor", "missing-reset", "previous-end"):
            result = []
            offset, line = 0, base
            for spans in case["passes"]:
                if variant != "missing-reset":
                    offset, line = 0, base
                for start, end in spans:
                    assert 0 <= start <= end <= len(text)
                    line += text.count("\n", offset, start)
                    result.append(line)
                    offset = end if variant == "previous-end" else start
            if variant == "cursor":
                assert result == expected
            elif variant == "missing-reset":
                lost_reset += result != expected
            else:
                previous_end += result != expected
    assert lost_reset and previous_end

    stack_errors = 0
    for case in review_cases("py-pop0-queue"):
        for variant in ("list", "deque", "stack"):
            work = (deque if variant == "deque" else list)(case["initial"])
            result = []
            while work:
                result.append(work.popleft() if variant == "deque" else work.pop(0 if variant == "list" else -1))
                if len(result) == 1:
                    work.extend(case["append_after_first"])
            if variant == "stack":
                stack_errors += result != case["expected"]
            else:
                assert result == case["expected"]
    assert stack_errors


@pytest.fixture
def review_cases(tmp_path, monkeypatch):
    """Read the actual public examples without indexing a project."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ROAM_NO_AUTO_INDEX", "1")

    def get(task_id):
        args = ["algo", "--list-tasks", "--task", task_id]
        result = CliRunner().invoke(cli, ["--json", *args])
        assert result.exit_code == 0, result.output
        (task,) = json.loads(result.stdout)["tasks"]
        assert task["task_id"] == task_id
        review = task["review"]
        assert review.get("cases"), task_id
        text = CliRunner().invoke(cli, args)
        assert text.exit_code == 0, text.output
        assert f"Measure: {review['cost']}" in text.output
        assert text.output.count("  Cost:") <= 1
        assert not (tmp_path / ".roam").exists()
        return review["cases"]

    return get


def test_accumulation_examples_expose_rounding_stage_and_cancellation(review_cases):
    import math
    from decimal import ROUND_HALF_UP, Decimal

    def nearest(tenths):
        return int((Decimal(tenths) / 10).to_integral_value(rounding=ROUND_HALF_UP))

    differences, folds = set(), set()
    for case in review_cases("accumulation"):
        if case["kind"] == "round":
            values = case["tenths"]
            per_term, on_total = sum(map(nearest, values)), nearest(sum(values))
            assert (per_term, on_total) == (case["per_term"], case["on_total"])
            differences.add(per_term - on_total)
        else:
            assert case["kind"] == "binary64"
            # sum() can vary across Python versions. The example uses explicit left-to-right additions.
            running = 0.0
            for term in case["terms"]:
                running += float(term)
            assert running == case["left_fold"]
            assert math.fsum(map(float, case["terms"])) == case["exact"] == sum(map(int, case["terms"]))
            folds.add((running, case["exact"]))
    assert {-1, 0, 1} <= differences and {(0, 1), (1, 1)} <= folds


def test_extrema_examples_check_identity_and_empty_inputs(review_cases):
    tied = empty = sentinel_wrong = False
    for case in review_cases("max-min"):
        scores = case["scores"]
        empty |= not scores
        for direction, choose in (("min", min), ("max", max)):
            first = choose(range(len(scores)), key=scores.__getitem__, default=None)
            last = choose(reversed(range(len(scores))), key=scores.__getitem__, default=None)
            assert (first, last) == (case[direction + "_first"], case[direction + "_last"])
            tied |= first != last
            sentinel_wrong |= bool(scores) and choose([0, *scores]) != choose(scores)
    assert tied and empty and sentinel_wrong


def test_grouping_examples_preserve_non_adjacent_rows_and_zero_groups(review_cases):
    from itertools import groupby

    splits = loses_zero = merges_keys = False
    for case in review_cases("groupby"):
        buckets = {}
        for i, key in enumerate(case["keys"]):
            buckets.setdefault((type(key), key), []).append(i)
        groups = list(buckets.values())
        totals = [sum(case["amounts"][i] for i in rows) for rows in groups]
        assert groups == case["groups"] and totals == case["totals"]
        splits |= len(list(groupby(case["keys"]))) > len(groups)
        loses_zero |= 0 in totals
        merges_keys |= len(set(map(str, case["keys"]))) < len(groups)
    assert splits and loses_zero and merges_keys


def test_unique_examples_keep_order_multiplicity_and_payload_conflicts(review_cases):
    from collections import Counter

    equal = conflict = reordered = merges_types = unhashable = False
    for case in review_cases("unique"):
        keys, values = case["keys"], case["payloads"]
        assert len(keys) == len(values)
        # Compare by type and value without assuming the keys support hashing.
        groups = [[j for j, other in enumerate(keys) if type(other) is type(key) and other == key] for key in keys]
        first = [i for i, group in enumerate(groups) if i == group[0]]
        last = [i for i, group in enumerate(groups) if i == group[-1]]
        counts = [len(groups[i]) for i in first]
        conflicts = [i for i, group in enumerate(groups) if values[i] != values[group[0]]]
        assert (first, last) == (case["first"], case["last"])
        assert (counts, conflicts) == (case["counts"], case["conflicts"])
        assert sum(counts) == len(keys)
        equal |= any(len(group) > 1 for group in groups) and not conflicts
        conflict |= bool(conflicts)
        first_keys, last_keys = ([groups[i][0] for i in positions] for positions in (first, last))
        reordered |= first_keys != last_keys and Counter(first_keys) == Counter(last_keys)
        try:
            merges_types |= len(dict.fromkeys(keys)) != len(first)
        except TypeError:
            unhashable = True
    assert equal and conflict and reordered and merges_types and unhashable


def test_power_examples_identify_precision_and_exponent_domain(review_cases):
    from fractions import Fraction

    loses_precision = reciprocal = zero_exponent = refused = False
    for case in review_cases("manual-power"):
        base, exponent = case["base"], case["exponent"]
        if "error" in case:
            assert base == 0 and exponent < 0 and case["error"] == "division_by_zero"
            with pytest.raises(ZeroDivisionError):
                Fraction(base) ** exponent
            refused = True
            continue
        exact = Fraction(base) ** exponent
        assert str(exact) == case["exact"]
        loses_precision |= exponent > 0 and float(base) ** exponent != exact
        reciprocal |= exponent < 0 and exact.denominator > 1
        zero_exponent |= exponent == 0 and exact == 1
    assert loses_precision and reciprocal and zero_exponent and refused


def test_gcd_examples_include_zero_and_unrepresentable_magnitude(review_cases):
    from math import gcd

    both_zero = negative = wider = False
    for case in review_cases("manual-gcd"):
        a, b = case["inputs"]
        result = case["gcd"]
        assert result == gcd(a, b) == gcd(b, a) == gcd(abs(a), abs(b))
        both_zero |= a == b == result == 0
        negative |= min(a, b) < 0 < result
        wider |= -(2**31) <= min(a, b) and max(a, b) < 2**31 <= result
    assert both_zero and negative and wider


def test_reverse_examples_separate_encoding_damage_from_combining_marks(review_cases):
    invalid_utf8 = invalid_utf16 = split_cluster = ascii_control = False
    for case in review_cases("string-reverse"):
        clusters = ["".join(map(chr, group)) for group in case["clusters"]]
        text = "".join(clusters)
        reversed_points, reversed_clusters = text[::-1], "".join(reversed(clusters))
        assert list(map(ord, reversed_points)) == case["by_point"]
        assert list(map(ord, reversed_clusters)) == case["by_cluster"]
        for encoding, width, field in (("utf-8", 1, "utf8_valid"), ("utf-16-le", 2, "utf16_valid")):
            raw = text.encode(encoding)
            units = [raw[i : i + width] for i in range(0, len(raw), width)]
            try:
                decoded = b"".join(reversed(units)).decode(encoding)
            except UnicodeDecodeError:
                assert not case[field]
            else:
                assert case[field] and decoded == reversed_points
        invalid_utf8 |= not case["utf8_valid"]
        invalid_utf16 |= not case["utf16_valid"]
        split_cluster |= case["utf16_valid"] and reversed_points != reversed_clusters
        ascii_control |= text.isascii() and reversed_points == reversed_clusters
    assert invalid_utf8 and invalid_utf16 and split_cluster and ascii_control


def test_sorting_examples_distinguish_ties_comparators_and_mutation(review_cases):
    lexical_changes = tie_changes = mutates_alias = False
    for case in review_cases("sorting"):
        keys = case["keys"]
        rows = list(range(len(keys)))
        alias = rows

        def numeric(i):
            return int(keys[i])

        ordered = sorted(rows, key=numeric)
        assert ordered == case["numeric"]
        assert sorted(rows, key=keys.__getitem__) == case["lexical"]
        assert alias == list(range(len(keys)))
        lexical_changes |= ordered != case["lexical"]
        tie_changes |= ordered != sorted(reversed(rows), key=numeric)
        rows.sort(key=numeric)
        assert alias == ordered
        mutates_alias |= alias != list(range(len(keys)))
    assert lexical_changes and tie_changes and mutates_alias


@pytest.mark.parametrize("task", ["string-concat", "quadratic-string"])
def test_string_building_examples_expose_prefixes_and_late_errors(task, review_cases):
    final_only = hides_prefixes = extra_reads = loses_seed = False
    for case in review_cases(task):
        seed, parts = case["seed"], case["parts"]
        visits, prefixes = [], []

        def source():
            for i, part in enumerate(parts):
                visits.append(i)
                yield part

        current = seed
        try:
            for part in source():
                current += part
                if "prefixes" in case:
                    prefixes.append(current)
        except TypeError:
            assert visits[-1] == case["error_at"]
        else:
            assert current == case["result"]
        assert visits == case["visits"] and prefixes == case.get("prefixes", [])

        visits.clear()
        if "error_at" in case:
            with pytest.raises(TypeError):
                "".join([seed, *source()])
            extra_reads |= len(visits) > len(case["visits"])
        else:
            assert "".join([seed, *source()]) == current
            final_only |= bool(parts) and "prefixes" not in case
            hides_prefixes |= len(prefixes) > 1 and prefixes[-1] == current
            loses_seed |= not parts and "".join(parts) != current
    assert final_only and hides_prefixes and extra_reads and loses_seed


@pytest.mark.parametrize(
    ("task", "original", "language", "condition"),
    [
        ("string-concat", "loop-concat", "python", "prefix"),
        ("quadratic-string", "augment-concat", "go", "seed"),
        ("manual-power", "loop-multiply", "python", "negative"),
        ("manual-gcd", "manual-gcd", "c", "unsigned"),
        ("string-reverse", "manual-reverse", "js", "grapheme"),
        ("sorting", "manual-sort", "python", "stable"),
        ("accumulation", "manual-sum", "cpp", "initial"),
        ("max-min", "manual-loop", "ts", "empty"),
        ("groupby", "manual-check", "python", "adjacent"),
        ("unique", "nested-dedup", "python", "hashable"),
    ],
)
def test_conditional_rewrites_reach_sarif_as_review_only(task, original, language, condition):
    from roam.catalog.tasks import best_way, get_tip
    from roam.output.sarif import algo_to_sarif

    option = best_way(task)["id"]
    tip = get_tip(task, option, language)
    assert condition in tip.lower() and tip == get_tip(task, original, language)
    if task == "manual-gcd":
        assert "__gcd" not in tip and "__gcd" not in best_way(task)["tip"]
    finding = dict(
        task_id=task, detected_way=original, suggested_way=option, tip=tip, location="sample.py:2", fix="return 0"
    )
    (result,) = algo_to_sarif([finding])["runs"][0]["results"]
    assert result["properties"]["review_only"] is True
    assert "fixes" not in result


def test_materialization_cases_preserve_counts_and_fields(review_cases):
    seen = set()
    for case in review_cases("avoid-materialization"):
        seen.add(case["kind"])
        if case["kind"] == "union_size":
            a, b = set(case["a"]), set(case["b"])
            assert len(a | b) == case["size"] == len(a) + len(b) - len(a & b)
        else:
            text, sep = case["text"], case["sep"]
            assert text.split(sep)[0] == case["first"] == text.split(sep, 1)[0]
    assert seen == {"first_field", "union_size"}


def test_clone_examples_distinguish_serialization_and_identity(review_cases):
    import shutil
    import subprocess

    cases = review_cases("js-json-deepclone")
    assert {case["input"] for case in cases} == {"plain", "date", "undefined", "shared", "proxy", "nested-proxy"}
    node = shutil.which("node")
    if not node:
        pytest.skip("Node with structuredClone required to replay the JS examples")
    script = """
        if (typeof structuredClone !== 'function') process.exit(77)
        const shared = {code: 1}, wrapped = new Proxy(shared, {})
        const inputs = {
            plain: {code: 1}, date: {d: new Date(0)}, undefined: {optional: undefined},
            shared: [shared, shared], proxy: wrapped, 'nested-proxy': {row: wrapped}
        }
        function observe(kind, clone) {
            try {
                const value = clone(inputs[kind])
                if (kind === 'date') return value.d instanceof Date ? 'Date' : value.d
                if (kind === 'undefined') return Object.hasOwn(value, 'optional') ? 'present' : 'absent'
                if (kind === 'shared') return value[0] === value[1] ? 'shared' : 'distinct'
                return value
            } catch (error) { return error.name }
        }
        const jsonCopy = x => JSON.parse(JSON.stringify(x))
        console.log(JSON.stringify(Object.keys(inputs).map(input => ({
            input, json: observe(input, jsonCopy), structured: observe(input, structuredClone)
        }))))
    """
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=15)
    if result.returncode == 77:
        pytest.skip("Node lacks structuredClone")
    assert result.returncode == 0, result.stderr
    assert {c["input"]: c for c in cases} == {c["input"]: c for c in json.loads(result.stdout)}


def test_selection_examples_separate_eight_strategies(review_cases):
    observations = []
    for case in review_cases("sort-to-select"):
        scores = case["scores"]
        positions = range(len(scores))
        if not scores:
            with pytest.raises(IndexError):
                sorted(positions, key=scores.__getitem__)[-1]
            assert case["error"] == "IndexError"
            observations.append(["IndexError"] * 6 + [None, "IndexError"])
            continue
        ranked = sorted(positions, key=scores.__getitem__)
        last = ranked[-1]
        assert case["winner"] == last
        observations.append(
            [
                last,
                max(positions, key=scores.__getitem__),
                min(reversed(positions), key=scores.__getitem__),
                ranked[0],
                0,
                len(scores) - 1,
                last,
                sorted(positions[:-1] or positions, key=scores.__getitem__)[-1],
            ]
        )
    assert len(set(zip(*observations))) == 8


def test_guard_examples_expose_eager_and_cached_reads(review_cases):
    eager = cached = False
    for case in review_cases("loop-invariant-call"):
        calls = [i for i, take in enumerate(case["guards"]) if take]
        assert calls == case["read_at"]
        assert case["values"] == case["stream"][: len(calls)]
        eager |= not calls
        cached |= len(set(case["values"])) > 1
    assert eager and cached


def test_join_examples_expose_duplicate_and_order_loss(review_cases):
    missing = duplicates = reordered = False
    for case in review_cases("nested-lookup"):
        left, right = case["left"], case["right"]
        pairs = [[i, j] for i, x in enumerate(left) for j, y in enumerate(right) if x == y]
        assert pairs == case["pairs"]
        missing |= any(x not in right for x in left)
        duplicates |= len({i for i, _ in pairs}) < len(pairs)
        reordered |= pairs != sorted(pairs, key=lambda p: p[1])
    assert missing and duplicates and reordered


def test_io_examples_expose_stale_cache_and_extra_reads(review_cases):
    stale = continued = False
    for case in review_cases("io-in-loop"):
        seen, reads, values = {}, [], []
        for path, value in case["events"]:
            reads.append(path)
            if value is None:
                break
            stale |= seen.setdefault(path, value) != value
            values.append(value)
        assert reads == case["reads"] and values == case["values"]
        continued |= len(reads) < len(case["events"])
    assert stale and continued


def test_recursion_examples_require_full_state(review_cases):
    reused = invalidated = False
    for case in review_cases("branching-recursion"):
        full, by_node = {}, {}
        values = []
        for node, version in case["visits"]:
            value = full.setdefault((node, version), case["versions"][version][node])
            invalidated |= by_node.setdefault(node, value) != value
            values.append(value)
        assert values == case["values"]
        assert len(full) == case["evaluations"]
        reused |= len(full) < len(values)
    assert reused and invalidated


def test_await_examples_expose_early_launch_and_completion_order(review_cases):
    early = unordered = False
    for case in review_cases("serial-await-loop"):
        starts, commits = [], []
        for i, (_, succeeds) in enumerate(case["jobs"]):
            starts.append(i)
            if not succeeds:
                break
            commits.append(i)
        assert starts == case["starts"] and commits == case["commits"]
        early |= len(starts) < len(case["jobs"])
        unordered |= commits != sorted(commits, key=lambda i: case["jobs"][i][0])
    assert early and unordered


def test_alias_remains_the_same_registered_command():
    from roam.cli import _COMMANDS, _DEPRECATED_COMMANDS

    assert _COMMANDS["algo"] == _COMMANDS["math"]
    assert "math" in _DEPRECATED_COMMANDS
    assert cli.get_command(None, "algo") is math_cmd


@pytest.mark.parametrize("name", ["math", "algo"])
def test_task_review_is_available_without_an_index(name, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ROAM_NO_AUTO_INDEX", "1")
    args = [name, "--list-tasks", "--task", "nested-lookup"]
    result = CliRunner().invoke(cli, ["--json", *args])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    (task,) = data["tasks"]
    assert data["summary"]["detector_count"] == task["detector_count"]
    assert task["task_id"] == "nested-lookup"
    assert "z" in task["best_time"] and "duplicate" in task["review"]["observe"]
    text = CliRunner().invoke(cli, args)
    assert task["review"]["example"] in text.output
    assert task["review"]["observe"] in text.output
    bad_args = [name, "--list-tasks", "--task", "no-such-method"]
    invalid = CliRunner().invoke(cli, ["--json", *bad_args])
    plain = CliRunner().invoke(cli, bad_args)
    sarif = CliRunner().invoke(cli, ["--sarif", *bad_args])
    assert invalid.exit_code == plain.exit_code == sarif.exit_code == 2
    summary = json.loads(invalid.stdout)["summary"]
    assert summary["partial_success"] and summary["unknown_task"] == "no-such-method"
    assert summary["verdict"] in plain.output
    run = json.loads(sarif.stdout)["runs"][0]
    assert not run.get("results")
    invocation = run["invocations"][0]
    assert invocation["executionSuccessful"] is False
    assert invocation["toolExecutionNotifications"][0]["message"]["text"] == summary["verdict"]
    assert not (tmp_path / ".roam").exists()
