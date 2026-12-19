"""Compound pre-change safety check.

Combines blast radius, affected tests, complexity, coupling, conventions,
and fitness violations into a single call -- reducing round-trips for AI
agents from 5-6 calls to 1.

Naming-conventions detection delegates to the canonical helper in
``roam.commands.conventions_helper`` so preflight, describe, understand,
minimap, and the standalone conventions command all agree on what
violates a convention.

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because preflight findings are invocation-scoped verdicts
(CRITICAL/HIGH/MEDIUM/LOW) tied to a single target at invocation time --
not per-location violations. The gate is informational-only (preflight
does not block PRs; ``health`` is the gate-failing signal). Multi-file
location expansion would distort SARIF semantics ("target has HIGH risk"
is not a per-location rule violation). See action.yml line 401
_SUPPORTED_SARIF allowlist and W1149 audit memo.
"""

from __future__ import annotations

import re
import sqlite3

import click

from roam.capability import roam_capability
from roam.commands.changed_files import (
    GIT_ERROR,
    get_changed_files_status,
    resolve_exact_changed_files,
)
from roam.commands.cmd_affected_tests import (
    DISPATCH_CACHE_DEFINITION,
    _exact_symbol_in_file,
    _gather_affected_tests,
    _looks_like_file,
    _qualified_file_target,
    _report_dispatch_cache_errors,
    _resolve_file_symbols,
    count_kinds,
)
from roam.commands.cmd_conventions import classify_case

# ``_CHECKERS`` is re-exported (same dict object as cmd_fitness's) so a
# ``monkeypatch.setitem(cmd_preflight._CHECKERS, ...)`` registers a checker
# that ``_resolve_checker`` immediately sees — the shared-registry property
# W1450 installed and W1453 now depends on. Dispatch goes through
# ``_resolve_checker``, never through this name directly.
from roam.commands.cmd_fitness import (  # noqa: F401 — _CHECKERS re-exported for monkeypatching
    _CHECKERS,
    _load_rules,
    _resolve_checker,
    _unevaluable_rule_entry,
)
from roam.commands.conventions_helper import compute_conventions
from roam.commands.next_steps import format_next_steps_text, suggest_next_steps
from roam.commands.resolve import ensure_index, find_symbol
from roam.db.connection import batched_in, find_project_root, open_db
from roam.output.formatter import (
    echo_text_warnings,
    json_envelope,
    loc,
    resolution_disclosure,
    to_json,
)
from roam.output.metric_definitions import (
    BLAST_RADIUS_AFFECTED_FILES,
    BLAST_RADIUS_AFFECTED_SYMBOLS,
    COGNITIVE_COMPLEXITY_DEFINITION,
    PREFLIGHT_RISK_LEVEL_DEFINITION,
)
from roam.output.test_commands import affected_test_commands, test_run_lines, unknown_runner_message
from roam.runs.helpers import auto_log

# ---------------------------------------------------------------------------
# Risk-level helpers
# ---------------------------------------------------------------------------
#
# W847 — every UPPER-case string in this section is INTERNAL VOCABULARY
# (agent-facing risk-tier display: CRITICAL/HIGH/MEDIUM/LOW/WARNING/OK),
# NOT envelope severity-slot vocabulary. The W762 drift-guard already
# scopes itself narrowly (dict-value under a literal "severity" key);
# helper returns, rank-table keys, and risk-comparison branches are out
# of scope by design and STAY UPPER-case. The W759 cleanup wave (when it
# lands) only touches the four envelope-slot sites pinned in
# tests/test_w762_severity_upper_drift.py::_PRE_W762_PENDING. Do NOT
# lowercase the helper-return / rank-table / verdict-comparison sites in
# this section — that would degrade the agent-facing display contract.


def _blast_severity(affected_syms: int, affected_files: int) -> str:
    if affected_syms >= 50 or affected_files >= 15:
        return "CRITICAL"
    if affected_syms >= 20 or affected_files >= 8:
        return "HIGH"
    if affected_syms >= 5 or affected_files >= 3:
        return "MEDIUM"
    return "LOW"


def _test_severity(direct: int, transitive: int, colocated: int, *file_level: int) -> str:
    total = direct + transitive + colocated + sum(file_level)
    if total == 0:
        return "WARNING"
    return "OK"


def _complexity_severity(cc: float, nesting: int) -> str:
    if cc >= 25:
        return "CRITICAL"
    if cc >= 15 or nesting >= 5:
        return "HIGH"
    if cc >= 8 or nesting >= 4:
        return "MEDIUM"
    return "LOW"


def _coupling_severity(missing_count: int) -> str:
    if missing_count >= 5:
        return "HIGH"
    if missing_count >= 2:
        return "MEDIUM"
    if missing_count >= 1:
        return "LOW"
    return "OK"


def _convention_severity(violation_count: int) -> str:
    if violation_count >= 5:
        return "HIGH"
    if violation_count >= 1:
        return "WARNING"
    return "OK"


def _fitness_severity(failed_rules: int) -> str:
    if failed_rules >= 3:
        return "CRITICAL"
    if failed_rules >= 1:
        return "WARNING"
    return "OK"


# W1088 — rank-table keys are lowercase to align with the W547 / W762
# canonical-severity discipline. UPPER-cased aliases are preserved so
# the W847 INTERNAL-VOCAB call-sites (helper returns + ``_risk_driver``
# upper-cased compare) keep resolving without a forced rewrite. Both
# cases route through ``.lower()`` at the ``_overall_risk`` callsite so
# the W759 envelope-slot lowercase values (``"low"`` / ``"warning"``)
# no longer silently miss the lookup and resolve to 0 by default.
_SEVERITY_ORDER = {
    "critical": 4,
    "high": 3,
    "warning": 2,
    "medium": 2,
    "low": 1,
    "ok": 0,
    # UPPER aliases — kept for the W847 INTERNAL-VOCAB sites
    # (helper-classifier returns like ``return "HIGH"`` and
    # ``_risk_driver``'s ``sev.upper()`` precondition) so existing
    # callers stay byte-identical.
    "CRITICAL": 4,
    "HIGH": 3,
    "WARNING": 2,
    "MEDIUM": 2,
    "LOW": 1,
    "OK": 0,
}


def _overall_risk(*severities: str) -> str:
    """Compute overall risk from individual severity labels."""
    # W1088 — normalize case at the lookup site so envelope-slot
    # lowercase values (W759: ``"low"`` / ``"warning"``) and INTERNAL
    # VOCAB UPPER values (W847: ``"HIGH"`` / ``"CRITICAL"``) both
    # resolve to their intended rank. Pre-W1088 the lowercase forms
    # silently defaulted to 0 — Pattern-2 silent-fallback territory.
    max_val = max(_SEVERITY_ORDER.get(s.lower() if isinstance(s, str) else s, 0) for s in severities)
    if max_val >= 4:
        return "CRITICAL"
    if max_val >= 3:
        return "HIGH"
    if max_val >= 2:
        return "MEDIUM"
    return "LOW"


def _risk_driver(blast, tests, compl, coupl, convs, fitns) -> str:
    """Identify the row driving the overall risk verdict.

    Returns a one-line summary like ``complexity (cc=17, HIGH)`` so
    an agent reading the preflight output knows *why* the overall
    verdict is what it is — it doesn't have to scan all six rows
    looking for the worst severity.

    Tie-break by actionability: complexity > fitness > tests > coupling
    > blast > conventions. A complexity warning is more actionable than
    a convention warning even at equal severity.
    """
    # W1449 — when the fitness row is only WARNING because rules could not
    # be EVALUATED, saying "0 rules currently fail" names a driver that
    # reads clean. Name the unevaluated count instead. Byte-identical
    # detail string when nothing errored.
    _fit_errored = fitns.get("rules_errored", 0) or 0
    _fit_detail = f"{fitns.get('rules_failed', 0)} rules currently fail"
    if _fit_errored:
        _fit_detail = f"{_fit_detail}, {_fit_errored} could not be evaluated"

    rows = [
        ("complexity", compl, f"cc={compl['max_cognitive_complexity']:.0f}"),
        ("fitness", fitns, _fit_detail),
        ("tests", tests, f"{tests.get('direct', 0)} direct, {tests.get('transitive', 0)} transitive"),
        ("coupling", coupl, f"{coupl.get('coupled_files', 0)} coupled files"),
        (
            "blast radius",
            blast,
            f"{blast.get('affected_symbols', 0)} symbols in {blast.get('affected_files', 0)} files",
        ),
        ("conventions", convs, f"{convs.get('violation_count', 0)} violations"),
    ]
    # Find max severity
    worst: tuple[int, str, str] | None = None
    for label, row, detail in rows:
        sev = row.get("severity", "OK").upper()
        order = _SEVERITY_ORDER.get(sev, 0)
        if order <= 1:  # OK / LOW — not driving the verdict
            continue
        if worst is None or order > worst[0]:
            worst = (order, label, f"{label} ({detail}, {sev})")
    return worst[2] if worst else ""


def _severity_tag(sev: str) -> str:
    return f"[{sev}]"


# ---------------------------------------------------------------------------
# 1. Blast radius
# ---------------------------------------------------------------------------


def _check_blast_radius(conn, sym_ids, file_paths):
    """Compute blast radius: affected symbols and files via reverse edges."""
    from roam.commands.graph_helpers import affected_symbols
    from roam.graph.builder import build_symbol_graph

    # A caller shared by many changed symbols needs at most two visits.
    # Preserve strict ancestors: a cycle back to the same seed does not
    # count the seed, but reaching a different seed does.
    graph = build_symbol_graph(conn)
    all_affected_syms = affected_symbols(graph, sym_ids)
    all_affected_files = {
        path for sid in all_affected_syms if (path := graph.nodes[sid].get("file_path")) and path not in file_paths
    }

    severity = _blast_severity(len(all_affected_syms), len(all_affected_files))

    _blast_result: dict = {
        "affected_symbols": len(all_affected_syms),
        "affected_files": len(all_affected_files),
        "affected_file_list": sorted(all_affected_files)[:20],
        "severity": severity,
    }
    # W805-L Bug 5: 0 callers must disclose the no-callers state.
    if len(all_affected_syms) == 0 and len(all_affected_files) == 0:
        _blast_result["state"] = "no_callers"
    return _blast_result


# ---------------------------------------------------------------------------
# 2. Affected tests
# ---------------------------------------------------------------------------


# Once the blast radius dumps every test file in the repo, the
# "Suggested tests:" line stops being a suggestion and becomes a wall
# of text. This cap is the boundary between actionable and unactionable.
_MAX_SUGGESTED_TEST_FILES = 15


def _check_affected_tests(conn, sym_ids, file_paths):
    """Find tests that need to run."""
    dispatch_cache = {}
    results = _gather_affected_tests(conn, sym_ids, file_paths, dispatch_cache=dispatch_cache)

    # W847 — DIRECT/TRANSITIVE/COLOCATED are upstream kind tags from
    # ``_gather_affected_tests`` (internal vocabulary), not envelope
    # severity slots. They flow into the count fields below, never into
    # a ``"severity"`` key — out of W762 scope by design.
    kind_counts = count_kinds(results)
    direct = kind_counts["direct"]
    transitive = kind_counts["transitive"]
    colocated = kind_counts["colocated"]
    cli_invoke = kind_counts["cli_invoke"]
    module_import = kind_counts["module_import"]
    cli_possible = kind_counts["cli_possible"]

    # Unique test files
    seen = set()
    test_files = []
    for r in results:
        if r["file"] not in seen:
            seen.add(r["file"])
            test_files.append(r["file"])

    truncated_files = len(test_files) > _MAX_SUGGESTED_TEST_FILES
    suggested = test_files[:_MAX_SUGGESTED_TEST_FILES]
    commands, unknown_runners = affected_test_commands(find_project_root(), suggested)
    suffix = f"  # (+{len(test_files) - len(suggested)} more)" if truncated_files else ""
    # Despite its name, this preflight field has always held the detected runner.
    pytest_cmd = "\n".join(entry["command"] for entry in commands)
    if pytest_cmd:
        pytest_cmd += suffix
    severity = _test_severity(direct, transitive, colocated, cli_invoke, module_import)

    _tests_result: dict = {
        "direct": direct,
        "transitive": transitive,
        "colocated": colocated,
        "cli_invoke": cli_invoke,
        "module_import": module_import,
        "cli_possible": cli_possible,
        "total": len(results),
        "test_files": test_files,
        "pytest_command": pytest_cmd,
        "test_commands": commands,
        "unknown_runner_files": unknown_runners,
        "pytest_command_truncated": truncated_files,
        "dispatch_cache": dispatch_cache,
        "severity": severity,
    }
    # W805-L Bug 2: disclose when no tests are indexed at all.
    if len(results) == 0:
        _tests_result["state"] = "no_tests_indexed"
    return _tests_result


# ---------------------------------------------------------------------------
# 3. Complexity
# ---------------------------------------------------------------------------


def _check_complexity(conn, sym_ids):
    """Check complexity for target symbols."""
    if not sym_ids:
        return {
            "max_cognitive_complexity": 0,
            "max_nesting_depth": 0,
            "high_complexity_symbols": [],
            "severity": "low",
        }

    from heapq import nlargest

    # Keep ties in symbol ID order across batches. Rank once across the
    # complete selection so a later batch can supply the highest score.
    rows = batched_in(
        conn,
        """SELECT sm.cognitive_complexity, sm.nesting_depth,
                  s.name, s.kind, s.line_start, f.path as file_path
           FROM symbol_metrics sm
           JOIN symbols s ON sm.symbol_id = s.id
           JOIN files f ON s.file_id = f.id
           WHERE sm.symbol_id IN ({ph})
           ORDER BY sm.symbol_id""",
        sorted(sym_ids),
        batch_size=400,
    )

    if not rows:
        return {
            "max_cognitive_complexity": 0,
            "max_nesting_depth": 0,
            "high_complexity_symbols": [],
            "severity": "low",
            # W805-L Bug 3: no metrics rows — unknown, not low complexity.
            "state": "no_complexity_data",
        }

    max_cc = max(r["cognitive_complexity"] for r in rows)
    max_nest = max(r["nesting_depth"] for r in rows)

    high = [
        {
            "name": r["name"],
            "kind": r["kind"],
            "file": r["file_path"],
            "line": r["line_start"],
            "cognitive_complexity": r["cognitive_complexity"],
            "nesting_depth": r["nesting_depth"],
        }
        for r in nlargest(
            10, (r for r in rows if r["cognitive_complexity"] >= 8), key=lambda r: r["cognitive_complexity"]
        )
    ]

    severity = _complexity_severity(max_cc, max_nest)

    _compl_result: dict = {
        "symbols_measured": len(rows),
        "max_cognitive_complexity": round(max_cc, 1),
        "max_nesting_depth": max_nest,
        "high_complexity_symbols": high,
        "severity": severity,
    }
    # W805-L Bug 3: cc=0 with no high-complexity symbols is no-data, not low.
    if round(max_cc, 1) == 0.0 and not high:
        _compl_result["state"] = "no_complexity_data"
    return _compl_result


# ---------------------------------------------------------------------------
# 4. Coupling (temporal co-change)
# ---------------------------------------------------------------------------


def _check_coupling(conn, file_ids, file_paths):
    """Find temporally-coupled files that should change together."""
    if not file_ids:
        return {
            "coupled_files": 0,
            "missing_partners": [],
            "severity": "OK",
            "state": "no_coupling_data",
        }

    change_set = set(file_ids)

    # A per-file OR query can repeat a full co-change scan for each
    # staged path. Read both endpoints in batches, then replay in input
    # order to preserve tie breaking for equal-strength partners.
    pairs = batched_in(
        conn,
        """SELECT file_id_a, file_id_b, cochange_count
           FROM git_cochange
           WHERE cochange_count >= 2 AND (file_id_a IN ({ph}) OR file_id_b IN ({ph}))""",
        list(change_set),
        batch_size=400,
    )
    partners = {}
    relevant = set()
    for a, b, count in pairs:
        if a in change_set and b in change_set:
            continue
        fid, partner = (a, b) if a in change_set else (b, a)
        # SQLite can switch from two index probes to a table scan as
        # the batch grows. Reproduce the indexed ordering for strength ties:
        # forward partners first, then reverse, both by partner ID.
        partners.setdefault(fid, []).append((a != fid, partner, count))
        relevant.update((fid, partner))

    ids = list(relevant)
    id_to_path = {
        row["id"]: row["path"]
        for row in batched_in(conn, "SELECT id, path FROM files WHERE id IN ({ph})", ids, batch_size=400)
    }
    file_commits = {
        row["file_id"]: row["commit_count"] or 1
        for row in batched_in(
            conn, "SELECT file_id, commit_count FROM file_stats WHERE file_id IN ({ph})", ids, batch_size=400
        )
    }

    missing = []
    min_strength = 0.3
    for fid in file_ids:
        for _, partner_fid, cochanges in sorted(partners.get(fid, ())):
            avg = (file_commits.get(fid, 1) + file_commits.get(partner_fid, 1)) / 2
            strength = cochanges / avg if avg > 0 else 0
            if strength < min_strength:
                continue

            partner_path = id_to_path.get(partner_fid, f"file_id={partner_fid}")
            source_path = id_to_path.get(fid, f"file_id={fid}")
            missing.append(
                {
                    "path": partner_path,
                    "strength": round(strength, 2),
                    "cochanges": cochanges,
                    "partner_of": source_path,
                }
            )

    # Deduplicate by path (keep highest strength)
    seen = {}
    for m in missing:
        if m["path"] not in seen or m["strength"] > seen[m["path"]]["strength"]:
            seen[m["path"]] = m
    missing = sorted(seen.values(), key=lambda x: -x["strength"])

    severity = _coupling_severity(len(missing))

    _coupl_result: dict = {
        "coupled_files": len(missing),
        "missing_partners": missing[:10],
        "severity": severity,
    }
    # W805-L Bug 6: no coupling partners found — disclose explicitly.
    if len(missing) == 0:
        _coupl_result["state"] = "no_coupling_data"
    return _coupl_result


# ---------------------------------------------------------------------------
# 5. Convention compliance
# ---------------------------------------------------------------------------


def _check_conventions(conn, sym_ids, min_majority_pct: float = 70.0):
    """Check if target symbols follow codebase naming conventions.

    Uses the canonical detector in ``roam.commands.conventions_helper``
    so this gate agrees with what ``roam describe`` / ``roam understand``
    / ``roam minimap`` / ``roam conventions`` say about the same codebase.

    Pattern 4 of the dogfood corpus called out that preflight produced
    "45 violations, many false positives" because it flagged any symbol
    whose case differed from the codebase-wide mode for its kind-group —
    even on kinds where no convention had a real majority (51/49 splits
    treated as "violations"). The fix: only flag a symbol when its
    *kind* has a >70% majority convention AND the symbol violates that
    convention. The threshold is the ``min_majority_pct`` argument.
    """
    if not sym_ids:
        return {
            "violations": [],
            "violation_count": 0,
            "severity": "OK",
            "majority_threshold_pct": min_majority_pct,
            "kinds_with_majority": 0,
        }

    # Canonical detector — single source of truth across all roam
    # commands. Applies the default exclusion list (.github, docs, etc.)
    # so a YAML constant in a workflow file doesn't get treated as a
    # naming violation.
    result = compute_conventions(conn, min_majority_pct=min_majority_pct)
    by_kind = result["by_kind"]

    # Build a {kind -> expected_style} map, but ONLY for kinds whose
    # majority crosses the threshold. Kinds without a strong majority
    # (e.g. 55% methods snake_case) don't contribute violations — there
    # is no real convention to violate.
    expected_by_kind: dict[str, str] = {kind: info["style"] for kind, info in by_kind.items() if info["has_majority"]}

    target_syms = batched_in(
        conn,
        """SELECT s.name, s.kind, s.line_start, f.path as file_path
           FROM symbols s
           JOIN files f ON s.file_id = f.id
           WHERE s.id IN ({ph})
           ORDER BY s.id""",
        sorted(sym_ids),
        batch_size=400,
    )

    violations = []
    for sym in target_syms:
        kind = sym["kind"]
        expected = expected_by_kind.get(kind)
        if not expected:
            continue
        style = classify_case(sym["name"])
        if not style or style == expected:
            continue
        violations.append(
            {
                "name": sym["name"],
                "kind": kind,
                "actual_style": style,
                "expected_style": expected,
                "majority_pct": by_kind[kind]["pct"],
                "file": sym["file_path"],
                "line": sym["line_start"],
            }
        )

    severity = _convention_severity(len(violations))

    _conv_result: dict = {
        "violations": violations,
        "violation_count": len(violations),
        "severity": severity,
        "majority_threshold_pct": min_majority_pct,
        "kinds_with_majority": len(expected_by_kind),
    }
    # W805-L Bug 7: disclose OK sub-state so agents can distinguish
    # "all symbols pass" from "no majority convention exists to violate".
    if len(violations) == 0:
        if len(expected_by_kind) == 0:
            _conv_result["state"] = "no_majority_convention"
        else:
            _conv_result["state"] = "all_conventions_passed"
    return _conv_result


# ---------------------------------------------------------------------------
# 6. Fitness rule violations
# ---------------------------------------------------------------------------


def _check_fitness(conn, root, target_paths: set[str] | None = None, *, warnings_out=None):
    """Run fitness rules and split target failures from sibling failures.

    Round 4 #11: when ``target_paths`` is provided, every rule's
    violations are bucketed by whether they touch a target file. The
    return now distinguishes ``rules_failing_on_target`` (the question
    the user actually asked) from ``rules_failing_on_siblings`` (other
    code in the same files — context, not blame).

    W1449 — a checker that RAISED is reported, never floored to PASS.
    ``warnings_out`` is the caller's marker bucket (the W1332 idiom: a
    signal that could not be COMPUTED is not a signal that came back
    CLEAN). Rules whose checker raised land in ``rule_details`` with
    ``status="ERROR"`` and ``violations=None`` — no measurement, so no
    floored zero — and are counted in ``rules_errored`` /
    ``errored_rules`` with the section severity floored off ``OK``.
    """
    rules = _load_rules(root)
    if not rules:
        return {
            "rules_checked": 0,
            "rules_failed": 0,
            "rules_currently_failing": 0,
            "rules_failing_on_target": 0,
            "rules_failing_on_siblings": 0,
            "rules_evaluated": 0,
            "rules_errored": 0,
            "total_violations": 0,
            "failed_rules": [],
            "failed_rules_on_siblings": [],
            "errored_rules": [],
            "rule_details": [],
            "severity": "OK",
            # W805-L Bug 1: disclose that no rules were configured vs all rules passing.
            "state": "no_rules_configured",
        }

    target_set = {p.replace("\\", "/").lower() for p in (target_paths or set())}

    def _violation_touches_target(violation: dict) -> bool:
        if not target_set:
            return True
        src = (violation.get("source") or "").replace("\\", "/").lower()
        if not src:
            return False
        path = src.split(":", 1)[0]
        return path in target_set

    all_violations = []
    rule_results = []
    target_fail_count = 0
    sibling_fail_count = 0
    errored_rules: list[str] = []

    for rule in rules:
        rtype = rule.get("type", "")
        rule_name = rule.get("name", "unnamed")
        # W1453 -- THE shared membership test (cmd_fitness._resolve_checker),
        # the same one the fitness loader and dispatcher call. The local
        # ``_CHECKERS.get(rtype)`` this replaces was a second dialect of
        # the same question, and its ``continue`` deleted the rule from
        # ``rule_details`` AND from ``rules_checked`` -- so a typo'd type
        # left ``rules_errored: 0``, ``severity: "OK"`` and the text line
        # "all 1 rules pass  [OK]" over a rule that was never run.
        checker = _resolve_checker(rule)
        if checker is None:
            # W1449 built exactly the right bucket for "this rule produced
            # no measurement"; an unknown ``type`` is the same class of
            # event as a checker that raised, so it routes there rather
            # than inventing a parallel channel. The severity floor below
            # (``errored_rules and severity == "OK"`` -> WARNING) and the
            # ``warnings_out`` -> ``partial_success`` flip both apply
            # unchanged.
            unevaluable = _unevaluable_rule_entry(rule)
            # Preflight's ERROR convention is ``violations: None`` -- no
            # floored zero, since zero locations were INSPECTED, not found
            # clean. Overrides the shared row's ``0`` for this consumer.
            unevaluable["violations"] = None
            unevaluable["violations_on_target"] = None
            unevaluable["violations_on_siblings"] = None
            errored_rules.append(rule_name)
            if warnings_out is not None:
                warnings_out.append(
                    f"preflight_fitness_rule_unevaluable:{rule_name}:{unevaluable.get('error', 'unknown rule type')}"
                )
            rule_results.append(unevaluable)
            continue

        try:
            violations = checker(rule, conn)
        except (ImportError, re.error, sqlite3.DatabaseError) as exc:
            # W1449 — the checker RAISED, so this rule produced no
            # measurement at all. The old floor (``violations = []``)
            # made that indistinguishable from a rule that ran and found
            # nothing: the row landed in ``rule_details`` as PASS, it was
            # still counted in ``rules_checked``, and the text renderer
            # printed "all N rules pass  [OK]". ``roam fitness`` on the
            # SAME rule file fails loudly (``re.compile`` on a malformed
            # user pattern is unguarded there) — two commands, one
            # checker, opposite verdicts.
            #
            # W1332 doctrine: an uncomputable signal is not a clean one.
            # Record the rule as ERROR with ``violations=None`` (no
            # floored zero, mirroring cmd_db_check's ``count: None``),
            # and hand the caller a marker so the envelope discloses it
            # via ``warnings_out`` + ``partial_success``.
            errored_rules.append(rule_name)
            if warnings_out is not None:
                warnings_out.append(f"preflight_fitness_rule_failed:{rule_name}:{type(exc).__name__}:{exc}")
            rule_results.append(
                {
                    "name": rule_name,
                    "type": rtype,
                    # W847 — rule-status vocabulary, same slot as
                    # PASS / FAIL below. ERROR is the third member:
                    # "the rule could not be evaluated".
                    "status": "ERROR",
                    "violations": None,
                    "violations_on_target": None,
                    "violations_on_siblings": None,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue

        on_target = [v for v in violations if _violation_touches_target(v)]
        on_siblings = [v for v in violations if v not in on_target]
        # W847 — PASS/FAIL is rule-status vocabulary (per-rule outcome),
        # not envelope-severity vocabulary. Stays UPPER to match the
        # ``status`` field convention used by fitness consumers (e.g.
        # ``rule_details[*].status`` read by guard / next_steps).
        status = "PASS" if not violations else "FAIL"
        rule_results.append(
            {
                "name": rule_name,
                "type": rtype,
                "status": status,
                "violations": len(violations),
                "violations_on_target": len(on_target),
                "violations_on_siblings": len(on_siblings),
            }
        )
        if on_target:
            target_fail_count += 1
        elif on_siblings:
            sibling_fail_count += 1
        all_violations.extend(violations)

    failed = sum(1 for r in rule_results if r["status"] == "FAIL")
    failed_names = [r["name"] for r in rule_results if r["status"] == "FAIL"]
    # W-dogfood-K: target-only severity. When a target_paths scope is
    # provided (the normal preflight call shape), the user asked "is
    # editing THIS symbol risky?" — they did NOT ask "does the codebase
    # have any cycle anywhere?". Falling back to the global ``failed``
    # count when the target is clean is Pattern-2 silent-fallback
    # territory: it paints every probe with the same codebase-wide
    # severity, inflating MEDIUM symbols to CRITICAL and emitting an
    # identical fitness_violations list against every target.
    #
    # When target_paths is empty (no scope provided — gate-mode), keep
    # the legacy global rollup so the project-wide ``roam fitness``
    # verdict path stays byte-identical.
    if target_paths:
        severity = _fitness_severity(target_fail_count)
        # Names emitted as ``failed_rules`` describe what the TARGET
        # violates. Sibling-only failures are still preserved in
        # ``rules_failing_on_siblings`` + ``rule_details[*].violations_on_siblings``
        # for callers that want global codebase signal.
        failed_names_emit = [r["name"] for r in rule_results if r["status"] == "FAIL" and r["violations_on_target"] > 0]
    else:
        severity = _fitness_severity(target_fail_count or failed)
        failed_names_emit = failed_names

    # Sibling-only failures: rules that FAIL but touch ZERO target files.
    # ``failed_rules`` is target-attributed by design (W-dogfood-K) and is
    # legitimately empty when the target itself is clean — but the
    # sibling-failure text branch and JSON consumers still need the rule
    # NAMES that ``rules_failing_on_siblings`` is counting, so they agree
    # with ``rule_details``. Without this the preflight Fitness line printed
    # a hollow ``()`` and the envelope reported an empty list against a
    # non-zero count.
    failed_names_on_siblings = [
        r["name"]
        for r in rule_results
        if r["status"] == "FAIL" and r["violations_on_target"] == 0 and r["violations_on_siblings"] > 0
    ]

    # W1449 — an unevaluated rule must not be able to roll up as OK.
    # ``_fitness_severity`` only ever sees FAIL counts, so a section made
    # entirely of ERROR rows would score ``OK`` and the whole preflight
    # verdict would inherit a clean fitness signal it never measured.
    # Floor at WARNING (the same tier one failing rule produces) so
    # ``_overall_risk`` and the ``[OK]`` text tag both tell the truth.
    if errored_rules and severity == "OK":
        severity = "WARNING"

    return {
        "rules_checked": len(rule_results),
        "rules_failed": failed,
        "rules_currently_failing": failed,
        "rules_failing_on_target": target_fail_count,
        "rules_failing_on_siblings": sibling_fail_count,
        # ``rules_evaluated`` is the subset that actually RAN; the text
        # renderer counts passes off this, never off ``rules_checked``
        # (which stays the attempted count so it keeps agreeing with
        # ``len(rule_details)``).
        "rules_evaluated": len(rule_results) - len(errored_rules),
        "rules_errored": len(errored_rules),
        "total_violations": len(all_violations),
        "failed_rules": failed_names_emit,
        "failed_rules_on_siblings": failed_names_on_siblings,
        "errored_rules": errored_rules,
        "rule_details": rule_results,
        "severity": severity,
    }


# ---------------------------------------------------------------------------
# Target resolution
# ---------------------------------------------------------------------------


def _resolve_targets(conn, target, staged_paths):
    """Resolve CLI arguments into (sym_ids, file_paths, file_ids, label, resolution).

    Returns a tuple of:
    - sym_ids: set of symbol IDs
    - file_paths: set of file paths (str)
    - file_ids: list of file IDs (int)
    - label: human-readable label for the target
    - resolution: W1241 Pattern-2 variant-D state — one of
      ``{"symbol", "file", "file_substring", "fuzzy", "unresolved", "ambiguous", "staged"}``.
      The ``"staged"`` value is preflight-specific (not in the canonical
      ``_RESOLUTION_KINDS`` enum) and signals that the caller should
      omit the W1241 disclosure block — preflight on staged changes
      isn't a single-target resolution. Ambiguous scoped targets are disclosed
      as unresolved with a request to disambiguate. The other five pass through to
      ``resolution_disclosure()`` directly. Pattern-1 Variant D Wave B
      added the ``file_substring`` distinction so substring-LIKE
      fallback matches surface separately from exact-path resolutions
      instead of collapsing both into ``"file"`` (closes the audit
      MEDIUM-severity vocab-mismatch entry).
    """
    sym_ids = set()
    file_paths = set()
    file_ids = []
    label = target or "staged changes"

    if staged_paths is not None:
        file_map = resolve_exact_changed_files(conn, staged_paths)
        file_paths.update(file_map)
        file_ids.extend(file_map.values())
        symbols = batched_in(conn, "SELECT id FROM symbols WHERE file_id IN ({ph})", file_ids)
        sym_ids.update(row["id"] for row in symbols)
        label = f"staged changes ({len(staged_paths)} files)"
        return sym_ids, file_paths, file_ids, label, "staged"

    if target:
        target_norm = target.replace("\\", "/")
        path, name = _qualified_file_target(target_norm)
        if path is not None:
            sym, alternatives = _exact_symbol_in_file(conn, path, name)
            if alternatives:
                return sym_ids, file_paths, file_ids, target, "ambiguous"
        elif _looks_like_file(target_norm):
            sids, fpaths, file_tier = _resolve_file_symbols(conn, target_norm)
            # Pattern-1 Variant D Wave B: gate the not-found branch on
            # tier=None rather than ``not sids`` so a file indexed with
            # zero symbols stays tier-disclosable (the resolved-but-empty
            # ``file`` shape is valid; collapsing it into ``unresolved``
            # would mis-attribute the resolution state).
            if file_tier is None:
                return sym_ids, file_paths, file_ids, f"{target} (not found)", "unresolved"
            sym_ids.update(sids)
            file_paths.update(fpaths)
            # Get file IDs for the resolved paths
            for fp in fpaths:
                row = conn.execute("SELECT id FROM files WHERE path = ?", (fp,)).fetchone()
                if row:
                    file_ids.append(row["id"])
            label = target_norm
            return sym_ids, file_paths, file_ids, label, file_tier
        else:
            sym = find_symbol(conn, target)
        if sym is None:
            return sym_ids, file_paths, file_ids, f"{target} (not found)", "unresolved"
        sym_ids.add(sym["id"])
        file_paths.add(sym["file_path"])
        # Get file ID
        row = conn.execute("SELECT id FROM files WHERE path = ?", (sym["file_path"],)).fetchone()
        if row:
            file_ids.append(row["id"])
        label = f"{sym['name']} ({loc(sym['file_path'], sym['line_start'])})"
        # W1243 / W1249 — Pattern-2 variant-D resolution disclosure.
        # ``find_symbol`` stamps ``_resolution_tier`` on the returned row
        # (``"symbol"`` for exact-name rungs, ``"fuzzy"`` for the LIKE
        # fallback); read it straight off the row instead of re-deriving by
        # string-comparing name / qualified_name against the input.
        resolution = sym.get("_resolution_tier", "symbol")
        return sym_ids, file_paths, file_ids, label, resolution

    # No target and not staged — caller's preflight() function already
    # guards this case with a SystemExit(1) before we're called, so this
    # branch is unreachable in practice. Default to "unresolved" so the
    # tuple shape stays stable for any future caller.
    return sym_ids, file_paths, file_ids, label, "unresolved"


# ---------------------------------------------------------------------------
# CLI command
# ---------------------------------------------------------------------------


@roam_capability(
    category="review",
    summary="Run a pre-change safety checklist: blast, tests, complexity, coupling, conventions.",
    inputs=["target"],
    outputs=["checklist", "verdict"],
    examples=[
        "roam preflight handleSave",
        "roam preflight --staged",
        "roam preflight src/auth.py",
    ],
    tags=["review", "gate", "agent"],
    ai_safe=True,
    requires_index=True,
    maturity="stable",
    mcp_expose=True,
    mcp_preset=("core",),
    side_effect=False,
    task_required=True,
    destructive=False,
    stale_sensitive=True,
)
@click.command("preflight")
@click.argument("target", required=False, default=None)
@click.option("--staged", is_flag=True, help="Check staged changes")
@click.pass_context
def preflight(ctx, target, staged):
    """Run a pre-change safety checklist for a symbol, file, or staged changes.

    Combines blast radius, affected tests, complexity, coupling, conventions,
    and fitness checks into a single report. Ideal for AI agents that want
    one-call risk assessment before making changes.

    Unlike ``guard`` (which provides a deep 0-100 risk score for a single
    symbol with layer analysis and move-sensitive edges), this command
    handles files, staged changes, and multiple symbols at once, combining
    6 signal dimensions into a single CRITICAL/HIGH/MEDIUM/LOW verdict.

    \b
    Examples:
      roam preflight handle_login
      roam preflight src/auth.py
      roam preflight --staged          # checks anything git-staged

    See also ``critique`` (post-change clones-not-edited check),
    ``impact`` (blast radius alone), and ``guard`` (deep 0-100 risk
    for a single symbol).
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False

    if not target and not staged:
        if json_mode:
            click.echo(
                to_json(
                    json_envelope(
                        "preflight",
                        summary={
                            "verdict": "no TARGET symbol/file or --staged provided",
                            "target": "",
                            "risk_level": "UNKNOWN",
                            "state": "usage_error",
                            "partial_success": True,
                        },
                        status="usage_error",
                        isError=True,
                        error_code="USAGE_ERROR",
                        error="no TARGET symbol/file or --staged provided",
                        hint="Pass a TARGET symbol/file or use --staged.",
                    )
                )
            )
        else:
            click.echo("Provide a TARGET symbol/file or use --staged.")
        raise SystemExit(1)

    ensure_index()
    root = find_project_root()

    # W607-R — substrate-CALL marker accumulator (eighteenth-in-batch
    # W607 consumer-layer arc). cmd_preflight composes 6 substrate
    # helpers (resolve_targets / blast / tests / complexity / coupling
    # / conventions / fitness) into the 5-signal pre-change safety
    # envelope. Each helper has its own internal try/except returning a
    # safe floor, but a helper itself can still raise BEFORE reaching
    # that floor (downstream SQL-shape refactor, networkx blowing up
    # during build_symbol_graph, YAML loader surfacing an unexpected
    # raise from .roam-fitness.yml). The outer call sites previously had
    # no guards, so the envelope crashed whole. W607-R wraps each
    # substrate boundary with ``_run_check(phase, fn, *args)`` so the
    # raise becomes a ``preflight_<phase>_failed:<exc_class>:<detail>``
    # marker via ``_w607r_warnings_out`` and the envelope still emits
    # the remaining sections cleanly.
    #
    # Marker family ``preflight_*`` — distinct from W607-Q's ``pr_risk_*``,
    # W607-P's ``audit_*``, W607-O's ``dashboard_*``, W607-N's
    # ``doctor_*``, W607-M's ``health_*``, W607-L's ``minimap_*``,
    # W607-K's ``describe_*``. The marker-prefix discipline test pins
    # this closed-enum distinction.
    #
    # Empty bucket → byte-identical envelope (no warnings_out key in
    # either summary or top-level, no W607-R-driven partial_success flip;
    # the W1243 resolution-disclosure path still flips partial_success on
    # its own axis).
    _w607r_warnings_out: list[str] = []

    def _run_check(phase: str, fn, *args, default=None, **kwargs):
        """Run one substrate helper with W607-R marker emission.

        On a clean call the result is returned as-is. On an uncaught
        exception (the helper itself raised before producing its own
        floor value), surface a ``preflight_<phase>_failed:<exc_class>:<detail>``
        marker via ``_w607r_warnings_out`` and return *default* — the
        envelope still emits cleanly with the remaining substrates.
        """
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 — top-level disclosure
            _w607r_warnings_out.append(f"preflight_{phase}_failed:{type(exc).__name__}:{exc}")
            return default

    # W607-AW — ADDITIVE plumbing on top of the W607-R substrate-CALL
    # markers. W607-R already wrapped the seven helper boundaries
    # (resolve_targets / blast / tests / complexity / coupling /
    # conventions / fitness); W607-AW extends marker coverage to the
    # AGGREGATION-PHASE boundaries that W607-R left unguarded:
    #
    #   - ``overall_risk``       — ``_overall_risk(...)`` rollup compute
    #   - ``risk_driver``        — ``_risk_driver(...)`` row-picker
    #   - ``fitness_violations`` — flat list build for summary contract
    #   - ``auto_log``           — active-run ledger write (silent no-op
    #                              if no run is active, but the underlying
    #                              ``auto_log`` can still raise on HMAC
    #                              chain misshape or filesystem failures)
    #
    # cmd_preflight is the AGENT-OS PRE-EDIT SAFETY GATE per CLAUDE.md
    # LAW 1: agents are instructed to run ``roam preflight <symbol>``
    # BEFORE every code change. A silent failure or partial-success in
    # preflight is the highest-blast-radius bug class in the entire roam
    # surface. The 5-signal degradation discipline (blast / complexity /
    # conventions / coupling / fitness) is preserved by W607-R; W607-AW
    # adds the same plumbing to the *post-compute* boundaries so the
    # envelope still surfaces a marker even when the aggregation phase
    # itself raises.
    #
    # Marker family ``preflight_*`` — same family as W607-R (additive,
    # not a separate prefix). Empty bucket → byte-identical envelope.
    _w607aw_warnings_out: list[str] = []

    def _run_check_aw(phase: str, fn, *args, default=None, **kwargs):
        """Run one aggregation-phase boundary with W607-AW marker emission.

        Mirror of ``_run_check`` shape (same ``preflight_<phase>_failed:``
        marker family) but writes into ``_w607aw_warnings_out`` so the
        additive bucket stays distinguishable in tests + audits.
        """
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 — top-level disclosure
            _w607aw_warnings_out.append(f"preflight_{phase}_failed:{type(exc).__name__}:{exc}")
            return default

    # W607-EC: post-capture substrate-CALL plumbing LAYERED on top of
    # W607-R (substrate-CALL helper boundaries) and W607-AW
    # (aggregation-phase boundaries). cmd_preflight is the FLAGSHIP
    # gate command — its 5-signal envelope (blast / complexity /
    # conventions / coupling / fitness) is the canonical "dominant
    # variable" per CLAUDE.md LAW 1 for agent-decision speed. A raise
    # inside the POST-capture path (verdict-cascade f-strings, summary
    # dict assembly, envelope serialization, text formatting) would
    # silently torpedo the gate envelope WITHOUT lineage.
    #
    # W607-EC splits the post-capture boundary into 5 wrapped substrate
    # calls — DISJOINT phase-name sub-vocabulary from W607-R and
    # W607-AW so the shared ``preflight_*`` marker family carries no
    # collision:
    #
    #   compute_scores       — pre-verdict score-derivation + label normalization
    #   compose_verdict      — LAW 1+6 single-line verdict floor (THE
    #                          canonical agent-decision driver)
    #   assemble_sections    — summary_dict + envelope_kwargs build
    #                          (5-signal envelope shape)
    #   serialize_envelope   — to_json(json_envelope("preflight", ...)) projection
    #   format_text          — text-mode click.echo formatting
    #
    # Markers merge into BOTH ``summary.warnings_out`` and the
    # top-level ``warnings_out`` at output time. Empty bucket →
    # byte-identical 5-signal envelope. Helper template returns
    # ``default`` VERBATIM on raise (NOT
    # ``default if default is not None else {}``) so ``rendered is None``
    # guards work on the serialize_envelope degraded path.
    _w607ec_warnings_out: list[str] = []

    def _run_check_ec(phase: str, fn, *args, default=None, **kwargs):
        """Run one W607-EC post-capture substrate with marker emission.

        Clean call returns the result as-is. On an uncaught raise,
        surface ``preflight_<phase>_failed:<exc_class>:<detail>`` via
        ``_w607ec_warnings_out`` and substitute *default* — the envelope
        still emits the remaining substrates cleanly.

        ``default`` is returned VERBATIM on raise (including ``None``)
        so callers can distinguish a degraded-but-empty result (``{}``)
        from a degraded-no-output result (``None``). Critical for the
        ``serialize_envelope`` phase whose ``rendered is None`` guard
        precedes the minimal-fallback echo (W978 #6).
        """
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 — top-level disclosure
            _w607ec_warnings_out.append(f"preflight_{phase}_failed:{type(exc).__name__}:{exc}")
            return default

    # W1449 — INSIDE-substrate marker accumulator. The three W607 buckets
    # above catch a helper that raised OUT to its call site. This one
    # carries failures the helper survived: ``_check_fitness`` runs N
    # independent rule checkers, and one raising checker must not take
    # the other N-1 down — but it must not read as PASS either. Same
    # ``preflight_*`` family, distinct phase name
    # (``fitness_rule_failed``) so the marker-prefix discipline holds.
    # Empty bucket → byte-identical envelope.
    _w1449_warnings_out: list[str] = []

    def _all_warnings_out() -> list[str]:
        """Every degradation marker this invocation accumulated, in emission order.

        Single source of truth for the four merge sites (not-found return,
        success path, post-auto_log rebuild, serialize-failure fallback) so
        a new bucket cannot reach three of them and silently miss the fourth.
        """
        return (
            list(_w607r_warnings_out)
            + list(_w607aw_warnings_out)
            + list(_w607ec_warnings_out)
            + list(_w1449_warnings_out)
        )

    with open_db(readonly=True) as conn:
        staged_paths = None
        git_error = None
        if staged:
            staged_paths, git_error = _run_check(
                "staged_git", get_changed_files_status, root, staged=True, default=([], GIT_ERROR)
            )
        # Resolve targets
        _resolve_default = (set(), set(), [], target or "staged changes", "unresolved")
        sym_ids, file_paths, file_ids, label, resolution = _run_check(
            "resolve_targets",
            _resolve_targets,
            conn,
            target,
            staged_paths,
            default=_resolve_default,
        )

        staged_status = {}
        staged_message = ""
        unindexed_paths = []
        if staged_paths is not None:
            staged_status["staged_files"] = None if git_error else len(staged_paths)
            if git_error:
                staged_status.update(state="git_error", git_error=git_error)
                staged_message = f"Could not read staged changes ({git_error})."
            elif not staged_paths:
                staged_status["state"] = "no_staged_changes"
                staged_message = "No staged changes to assess."
            elif resolution == "staged":
                unindexed_paths = sorted(set(staged_paths) - file_paths)
                if unindexed_paths:
                    staged_status.update(state="staged_paths_unindexed", unindexed_staged_files=len(unindexed_paths))
                    staged_message = (
                        f"{len(unindexed_paths)} of {len(staged_paths)} staged paths absent from the index."
                    )
                elif not sym_ids:
                    staged_status["state"] = "no_staged_symbols"
                    staged_message = "The staged files contain no indexed symbols to assess."
        if not sym_ids:
            # Strip the "(not found)" suffix added by the symbol resolver
            # so the verdict / next-step hint show the bare query text.
            display_label = label.removesuffix(" (not found)")
            verdict = f"target not found — `{display_label}` is not in the index"
            ambiguous = resolution == "ambiguous"
            if ambiguous:
                resolution = "unresolved"
                verdict = f"Ambiguous target {display_label}. Use file:qualified_name to select one declaration."
            elif staged_message:
                verdict = staged_message
            # W1243 — Pattern-2 variant-D disclosure on the unresolved
            # path. ``_resolve_targets`` stamps ``"unresolved"`` for the
            # symbol-not-found and file-not-found branches, and
            # ``"staged"`` for the staged-but-empty branches; only emit
            # the canonical W1241 disclosure for the four enum kinds.
            disclosure = (
                resolution_disclosure("unresolved", target=display_label) if resolution == "unresolved" else None
            )
            not_found_summary = {
                "verdict": verdict,
                "target": display_label,
                # W847 — ``risk_level`` is preflight's canonical rollup
                # field (CRITICAL/HIGH/MEDIUM/LOW/UNKNOWN, defined by
                # PREFLIGHT_RISK_LEVEL_DEFINITION), distinct from the
                # W762-scoped ``severity`` envelope slot. Agent-facing
                # risk-tier vocabulary — STAYS UPPER.
                "risk_level": "UNKNOWN",
                "partial_success": True,
                "error": staged_message or "No symbols found",
                **staged_status,
            }
            if ambiguous:
                not_found_summary.update(error="Ambiguous target", state="ambiguous")
            if disclosure is not None:
                not_found_summary["resolution"] = disclosure["resolution"]
            not_found_envelope_kwargs: dict = {"summary": not_found_summary}
            if staged_status:
                not_found_envelope_kwargs["partial_success"] = True
            if unindexed_paths:
                not_found_envelope_kwargs["unindexed_staged_paths"] = unindexed_paths
            if disclosure is not None:
                not_found_envelope_kwargs["resolution"] = disclosure["resolution"]
                not_found_envelope_kwargs["partial_success"] = disclosure["partial_success"]
            # W607-R + W607-AW — surface substrate-CALL markers on the
            # not-found path. This branch is reached when
            # ``_resolve_targets`` returns an empty sym_ids set; if it
            # raised before that (W607-R wrapper floored to the
            # unresolved default), the marker lives in
            # ``_w607r_warnings_out`` and must reach the envelope.
            # W607-AW bucket is included for parity (empty here since
            # aggregation-phase boundaries fire AFTER the not-found
            # branch returns, but the field shape stays uniform across
            # paths). partial_success already True on this branch.
            # W607-R + W607-AW + W607-EC — surface substrate-CALL markers
            # on the not-found path. W607-EC bucket is included for
            # parity (empty here since post-capture phases haven't run
            # yet, but the field shape stays uniform across paths).
            _combined_warnings_out_nf = _all_warnings_out()
            if _combined_warnings_out_nf:
                not_found_summary["warnings_out"] = list(_combined_warnings_out_nf)
                not_found_envelope_kwargs["warnings_out"] = list(_combined_warnings_out_nf)
            not_found_envelope = json_envelope(
                "preflight",
                **not_found_envelope_kwargs,
            )
            auto_log(not_found_envelope, action="preflight", target=display_label, repo_root=root)
            if json_mode:
                click.echo(to_json(not_found_envelope))
            else:
                click.echo(f"VERDICT: {verdict}")
                if staged_message or ambiguous:
                    return
                click.echo()
                click.echo(f"  Try `roam search {display_label}` to find similar names,")
                click.echo("  or `roam index --force` if the symbol was just added.")
            return

        # Run all checks. W607-R — wrap each substrate boundary so an
        # unexpected raise surfaces as a marker via warnings_out rather
        # than crashing the whole envelope. Defaults mirror each
        # helper's own internal floor shape so downstream consumers
        # (severity helpers, _risk_driver, _overall_risk) keep reading
        # the same dict keys.
        blast = _run_check(
            "blast_radius",
            _check_blast_radius,
            conn,
            sym_ids,
            file_paths,
            default={
                "affected_symbols": 0,
                "affected_files": 0,
                "affected_file_list": [],
                "severity": "low",
            },
        )
        tests = _run_check(
            "affected_tests",
            _check_affected_tests,
            conn,
            sym_ids,
            file_paths,
            default={
                "direct": 0,
                "transitive": 0,
                "colocated": 0,
                "cli_invoke": 0,
                "module_import": 0,
                "cli_possible": 0,
                "total": 0,
                "test_files": [],
                "pytest_command": "",
                "pytest_command_truncated": False,
                # W759: envelope-slot ``severity`` is the W547 canonical
                # lowercase vocabulary. The helper ``_test_severity``
                # returns UPPER (``"WARNING"`` / ``"OK"``) under the
                # W847 internal-vocabulary carve-out, but ``_run_check``
                # defaults that surface to the SAME envelope slot must
                # use lowercase so the W762 drift-guard stays green.
                # ``_overall_risk`` does ``.lower()`` at lookup time
                # (W1088) so ``"warning"`` resolves to the same rank as
                # ``"WARNING"`` (both map to 2 in ``_SEVERITY_ORDER``).
                "severity": "warning",
            },
        )
        dispatch_cache = tests.get("dispatch_cache", {"state": "unusable", "reason": "test_analysis_unavailable"})
        if not json_mode:
            _report_dispatch_cache_errors(dispatch_cache)
        compl = _run_check(
            "complexity",
            _check_complexity,
            conn,
            sym_ids,
            default={
                "max_cognitive_complexity": 0,
                "max_nesting_depth": 0,
                "high_complexity_symbols": [],
                "severity": "low",
            },
        )
        coupl = _run_check(
            "coupling",
            _check_coupling,
            conn,
            file_ids,
            file_paths,
            default={
                "coupled_files": 0,
                "missing_partners": [],
                "severity": "OK",
            },
        )
        convs = _run_check(
            "conventions",
            _check_conventions,
            conn,
            sym_ids,
            default={
                "violations": [],
                "violation_count": 0,
                "severity": "OK",
                "majority_threshold_pct": 70.0,
                "kinds_with_majority": 0,
            },
        )
        fitns = _run_check(
            "fitness",
            _check_fitness,
            conn,
            root,
            target_paths=set(file_paths),
            # W1449 — per-RULE checker failures are disclosed through this
            # bucket. Without it a rule whose checker raised was floored to
            # zero violations and rendered PASS / [OK].
            warnings_out=_w1449_warnings_out,
            default={
                "rules_checked": 0,
                "rules_failed": 0,
                "rules_currently_failing": 0,
                "rules_failing_on_target": 0,
                "rules_failing_on_siblings": 0,
                "rules_evaluated": 0,
                "rules_errored": 0,
                "total_violations": 0,
                "failed_rules": [],
                "failed_rules_on_siblings": [],
                "errored_rules": [],
                "rule_details": [],
                "severity": "OK",
            },
        )

        # Overall risk
        # W607-AW — wrap the rollup compute so an unexpected raise in
        # ``_overall_risk`` (e.g. a future severity dict-lookup refactor)
        # surfaces as ``preflight_overall_risk_failed:...`` and the
        # envelope still emits with a safe "UNKNOWN" floor.
        risk = _run_check_aw(
            "overall_risk",
            _overall_risk,
            blast["severity"],
            tests["severity"],
            compl["severity"],
            coupl["severity"],
            convs["severity"],
            fitns["severity"],
            default="UNKNOWN",
        )

        # W607-EC ``compute_scores`` substrate: derive the verdict-input
        # tuple (risk-tier kind + interpolation args) from per-signal
        # capture results. A raise inside arithmetic / dict-lookups on a
        # degraded capture-result surfaces as
        # ``preflight_compute_scores_failed:...`` and the floor scores
        # produce the verdict floor downstream.
        def _compute_scores():
            return {
                "risk": risk,
                "blast_affected_symbols": blast["affected_symbols"],
                "label": label,
            }

        _scores = _run_check_ec(
            "compute_scores",
            _compute_scores,
            default={"risk": "UNKNOWN", "blast_affected_symbols": 0, "label": label},
        )

        # W607-EC ``compose_verdict`` substrate: LAW 1 + LAW 6 single-line
        # verdict floor — preflight's verdict is THE canonical
        # agent-decision driver. A raise inside the f-string composition
        # returns the literal floor verdict instead of crashing.
        # W847 — LOW/MEDIUM/HIGH branches compare against the canonical
        # ``risk_level`` rollup (agent-facing risk-tier display, NOT a
        # W762-scoped envelope severity slot). The interpolated ``{risk}``
        # also reads as UPPER in the human-facing verdict text on
        # purpose. Out of W759 scope — STAYS UPPER.
        def _compose_verdict():
            _risk = _scores.get("risk", "UNKNOWN") if isinstance(_scores, dict) else "UNKNOWN"
            _bs = _scores.get("blast_affected_symbols", 0) if isinstance(_scores, dict) else 0
            _label = _scores.get("label", label) if isinstance(_scores, dict) else label
            if _risk == "LOW":
                _v = f"Safe to proceed — {_risk} risk for {_label}"
            elif _risk == "MEDIUM":
                _v = f"Proceed with caution — {_risk} risk for {_label}"
            elif _risk == "HIGH":
                _v = f"Review carefully — {_risk} risk, {_bs} symbols affected"
            else:
                _v = f"Significant risk — {_risk}, {_bs} symbols in blast radius"

            # W1243 — Pattern-2 variant-D suffix on the verdict when the
            # resolver succeeded through a degraded tier. The underlying
            # check is still valid (the symbol set we built is real), but
            # the success verdict must reflect that the input string did
            # not exact-match a single symbol — agents need to know to
            # re-issue with a qualified name. Pattern-1 Variant D Wave B
            # adds the ``file_substring`` distinction so a substring
            # LIKE-fallback match surfaces separately from an exact-path
            # ``file`` resolution.
            if resolution == "fuzzy":
                _v = f"{_v} [fuzzy resolution]"
            elif resolution == "file_substring":
                _v = f"{_v} [file substring match]"
            elif resolution == "file":
                _v = f"{_v} [file fallback]"
            return _v

        # W978 #1: verdict floor is a non-empty literal string so a
        # degraded compose_verdict still satisfies LAW 6.
        verdict = _run_check_ec(
            "compose_verdict",
            _compose_verdict,
            default="preflight gate degraded",
        )

        if unindexed_paths:
            verdict = f"Incomplete staged preflight. {staged_message} Indexed subset risk: {risk}."

        # Build the W1241 disclosure block. ``staged`` resolutions are
        # multi-target and don't map onto the canonical enum — omit the
        # disclosure rather than lie about which tier fired. Pattern-1
        # Variant D Wave B added ``file_substring`` for the LIKE-fallback
        # substring-match path (distinct from exact-path ``file``).
        if resolution in {"symbol", "file", "file_substring", "fuzzy"}:
            target_for_disclosure = label if target else (target or "")
            disclosure = resolution_disclosure(
                resolution,  # type: ignore[arg-type]
                target=target_for_disclosure,
            )
        else:
            disclosure = None

        # Build a flat list of fitness violations for the summary so
        # downstream contracts (e.g. ``roam_validate_plan``'s
        # FITNESS_VIOLATIONS warning, which reads
        # ``summary['fitness_violations']`` as a *list*) can fire
        # without having to dig into ``r['fitness']['rule_details']``.
        # Additive: we keep ``r['fitness']['rule_details']`` and
        # ``r['fitness']['failed_rules']`` untouched for existing
        # consumers.
        target_label_for_fitness = label.split(" (", 1)[0] if isinstance(label, str) else ""

        # W-dogfood-K: surface ONLY rules the target actually violates.
        # When ``violations_on_target == 0`` the rule is failing on
        # sibling files (other code in the same files OR elsewhere in
        # the codebase) — the target itself is clean. Listing sibling-
        # only failures as if the target had broken them is the
        # Pattern-2 silent-fallback shape: every preflight against a
        # clean symbol emits the same global-codebase failures, training
        # agents to ignore the field.
        # Sibling-only failures remain visible in
        # ``r['fitness']['rule_details'][*].violations_on_siblings``
        # and ``r['fitness']['rules_failing_on_siblings']`` for callers
        # that explicitly want global codebase signal.
        # W607-AW — wrap the flat-list build so a malformed
        # ``rule_details`` row (e.g. a downstream contract change that
        # makes ``detail`` a non-dict, or a future ``rule_details``
        # producer that surfaces a None where a list was expected)
        # surfaces as ``preflight_fitness_violations_failed:...`` and
        # the envelope still emits a safe empty list instead of
        # crashing the whole command.
        def _build_fitness_violations_list():
            return [
                {
                    "symbol": target_label_for_fitness,
                    "rule": detail.get("name", "unnamed"),
                    "severity": fitns.get("severity", "warning"),
                }
                for detail in fitns.get("rule_details") or []
                if detail.get("status") == "FAIL" and detail.get("violations_on_target", 0) > 0
            ]

        fitness_violations_list = _run_check_aw(
            "fitness_violations",
            _build_fitness_violations_list,
            default=[],
        )

        # W607-EC ``assemble_sections`` substrate: build the
        # ``summary_dict`` + ``envelope_kwargs`` for the 5-signal
        # envelope in one wrapped call. A raise inside the dict
        # construction (e.g. ``.get`` on a degraded sub-envelope, an
        # f-string on a non-stringifiable value) surfaces the canonical
        # marker; the floor produces a minimal but structurally valid
        # ``{summary_dict, envelope_kwargs}`` pair so the serialize path
        # still composes.
        def _assemble_sections():
            # Build the envelope once — used for JSON output and auto-log.
            # W1243 — Pattern-2 variant-D disclosure: when ``resolution`` is
            # a degraded tier (file / fuzzy), the verdict already carries
            # the suffix; the structured ``resolution`` + ``partial_success``
            # fields go on both ``summary`` (so agents reading only the
            # summary see them) and at the envelope top level (so the
            # canonical envelope shape lives alongside risk_level).
            _summary_dict: dict = {
                "verdict": verdict,
                "target": label,
                # W847 — ``risk_level`` is preflight's canonical rollup field
                # (not the W762-scoped ``severity`` slot). UPPER values flow
                # from ``_overall_risk``'s agent-facing risk-tier vocabulary.
                "risk_level": risk,
                "symbols_checked": len(sym_ids),
                "files_checked": len(file_paths),
                "fitness_violations": fitness_violations_list,
                # W331: preflight aggregates 6 dimensions into one
                # CRITICAL/HIGH/MEDIUM/LOW verdict. Name the rollup so
                # agents don't conflate it with a per-dimension severity.
                "risk_level_definition": PREFLIGHT_RISK_LEVEL_DEFINITION,
            }
            _blast_envelope: dict = {
                "affected_symbols": blast["affected_symbols"],
                "affected_files": blast["affected_files"],
                "affected_file_list": blast["affected_file_list"],
                "severity": blast["severity"],
                # W331: same definition as cmd_impact so two commands
                # don't disagree on what "affected_symbols" means.
                "affected_symbols_definition": BLAST_RADIUS_AFFECTED_SYMBOLS,
                "affected_files_definition": BLAST_RADIUS_AFFECTED_FILES,
            }
            if blast.get("state") is not None:
                _blast_envelope["state"] = blast["state"]

            _tests_envelope: dict = {
                "direct": tests["direct"],
                "transitive": tests["transitive"],
                "colocated": tests["colocated"],
                "cli_invoke": tests["cli_invoke"],
                "module_import": tests["module_import"],
                "cli_possible": tests["cli_possible"],
                "total": tests["total"],
                "test_files": tests["test_files"],
                "pytest_command": tests["pytest_command"],
                "test_commands": tests.get("test_commands", []),
                "unknown_runner_files": tests.get("unknown_runner_files", []),
                "test_command_files_omitted": max(0, len(tests["test_files"]) - _MAX_SUGGESTED_TEST_FILES),
                "severity": tests["severity"],
            }
            if tests.get("state") is not None:
                _tests_envelope["state"] = tests["state"]

            _compl_envelope: dict = {
                "symbols_measured": compl.get("symbols_measured", 0),
                "max_cognitive_complexity": compl["max_cognitive_complexity"],
                "max_nesting_depth": compl["max_nesting_depth"],
                "high_complexity_symbols": compl["high_complexity_symbols"],
                "severity": compl["severity"],
                # W331: same canonical definition as cmd_complexity.
                "complexity_definition": COGNITIVE_COMPLEXITY_DEFINITION,
            }
            if compl.get("state") is not None:
                _compl_envelope["state"] = compl["state"]

            _coupl_envelope: dict = {
                "coupled_files": coupl["coupled_files"],
                "missing_partners": coupl["missing_partners"],
                "severity": coupl["severity"],
            }
            if coupl.get("state") is not None:
                _coupl_envelope["state"] = coupl["state"]

            _convs_envelope: dict = {
                "violation_count": convs["violation_count"],
                "violations": convs["violations"],
                "severity": convs["severity"],
                "majority_threshold_pct": convs.get("majority_threshold_pct"),
                "kinds_with_majority": convs.get("kinds_with_majority"),
            }
            if convs.get("state") is not None:
                _convs_envelope["state"] = convs["state"]

            _fitns_envelope: dict = {
                "rules_checked": fitns["rules_checked"],
                "rules_failed": fitns["rules_failed"],
                "rules_failing_on_target": fitns.get("rules_failing_on_target", 0),
                "rules_failing_on_siblings": fitns.get("rules_failing_on_siblings", 0),
                # W1449 — ``rules_checked`` counts rules ATTEMPTED.
                # A consumer that wants "how many rules actually
                # produced a verdict" must read ``rules_evaluated``,
                # and ``rules_errored`` / ``errored_rules`` name the
                # ones whose checker raised.
                "rules_evaluated": fitns.get("rules_evaluated", fitns["rules_checked"]),
                "rules_errored": fitns.get("rules_errored", 0),
                "errored_rules": fitns.get("errored_rules", []),
                "total_violations": fitns["total_violations"],
                "failed_rules": fitns["failed_rules"],
                "failed_rules_on_siblings": fitns.get("failed_rules_on_siblings", []),
                "rule_details": fitns["rule_details"],
                "severity": fitns["severity"],
            }
            if fitns.get("state") is not None:
                _fitns_envelope["state"] = fitns["state"]

            _envelope_kwargs: dict = {
                "summary": _summary_dict,
                "blast_radius": _blast_envelope,
                "tests": _tests_envelope,
                "dispatch_cache": dispatch_cache,
                "dispatch_cache_definition": DISPATCH_CACHE_DEFINITION,
                "complexity": _compl_envelope,
                "coupling": _coupl_envelope,
                "conventions": _convs_envelope,
                "fitness": _fitns_envelope,
            }
            if disclosure is not None:
                _summary_dict["resolution"] = disclosure["resolution"]
                _summary_dict["partial_success"] = disclosure["partial_success"]
                _envelope_kwargs["resolution"] = disclosure["resolution"]
                _envelope_kwargs["partial_success"] = disclosure["partial_success"]
            # Restore the missing-signal rule: state-bearing blast, tests,
            # complexity, coupling and fitness signals all count.
            _no_data_signals = sum(1 for sig in (blast, tests, compl, coupl, fitns) if sig.get("state") is not None)
            if _no_data_signals >= 3:
                _summary_dict["partial_success"] = True
                _envelope_kwargs["partial_success"] = True
            return {"summary_dict": _summary_dict, "envelope_kwargs": _envelope_kwargs}

        # Floor on degrade: minimal summary + empty kwargs so the
        # serialize_envelope substrate still has structurally valid
        # input. The verdict literal floor preserved separately.
        _assembled = _run_check_ec(
            "assemble_sections",
            _assemble_sections,
            default={
                "summary_dict": {"verdict": verdict, "partial_success": True},
                "envelope_kwargs": {},
            },
        )
        summary_dict: dict = (
            _assembled.get("summary_dict", {"verdict": verdict})
            if isinstance(_assembled, dict)
            else {"verdict": verdict}
        )
        envelope_kwargs: dict = _assembled.get("envelope_kwargs", {}) if isinstance(_assembled, dict) else {}
        # The assemble_sections floor builds a free-standing summary_dict
        # so the envelope_kwargs lookup happens BEFORE we re-tie
        # ``summary`` in. Re-stamp so non-degraded callers see the same
        # shape as the pre-W607-EC envelope.
        summary_dict.update(staged_status)
        if unindexed_paths:
            summary_dict.update(risk_level="UNKNOWN", indexed_risk_level=risk, partial_success=True)
            envelope_kwargs.update(unindexed_staged_paths=unindexed_paths, partial_success=True)
        if "summary" not in envelope_kwargs:
            envelope_kwargs["summary"] = summary_dict

        # W607-R + W607-AW + W607-EC — surface substrate-CALL markers on
        # the success path. All three buckets share the ``preflight_*``
        # marker family (W607-AW is additive coverage of aggregation-phase
        # boundaries on top of W607-R's helper-call boundaries; W607-EC
        # is additive coverage of POST-capture phases on top of both).
        # Combine all three BEFORE threading into the envelope so
        # consumers see the full degradation lineage in marker-emission
        # order.
        #
        # Empty combined bucket → byte-identical envelope (no warnings_out
        # keys added; no partial_success flip from this axis). Non-empty
        # → warnings_out at top-level AND summary mirror, plus
        # summary.partial_success=True so the agent can distinguish
        # "clean preflight" from "preflight ran with substrate
        # degradation" via the summary alone.
        _combined_warnings_out = _all_warnings_out()
        if _combined_warnings_out:
            summary_dict["warnings_out"] = list(_combined_warnings_out)
            summary_dict["partial_success"] = True
            envelope_kwargs["warnings_out"] = list(_combined_warnings_out)
            envelope_kwargs["partial_success"] = True
        preflight_envelope = json_envelope("preflight", **envelope_kwargs)

        # Auto-log into the active run (silent no-op if no run is active).
        # Strip the "(file:line)" suffix the resolver appends so the
        # target on disk matches what the agent typed.
        # W607-AW — wrap the active-run write so HMAC chain-misshape /
        # filesystem failures / .roam/runs corruption surface as
        # ``preflight_auto_log_failed:...`` instead of crashing the
        # envelope after it was already built. Discipline mirror of the
        # W607-AS HMAC-failure-aborts-write pattern in cmd_runs: the
        # marker emission keeps the envelope intact while still
        # disclosing the ledger-write failure to the agent.
        _auto_target = label or ""
        if isinstance(_auto_target, str):
            _auto_target = _auto_target.removesuffix(" (not found)").split(" (", 1)[0]
        _run_check_aw(
            "auto_log",
            auto_log,
            preflight_envelope,
            action="preflight",
            target=_auto_target,
            repo_root=root,
            default=None,
        )
        # W607-AW — if ``auto_log`` raised, rebuild the envelope so the
        # marker reaches the JSON output. Empty bucket (clean auto_log)
        # → preflight_envelope stays byte-identical to the version
        # already built above.
        if _w607aw_warnings_out and not any(
            m.startswith("preflight_auto_log_failed:") for m in (summary_dict.get("warnings_out") or [])
        ):
            _combined_warnings_out = _all_warnings_out()
            summary_dict["warnings_out"] = list(_combined_warnings_out)
            summary_dict["partial_success"] = True
            envelope_kwargs["warnings_out"] = list(_combined_warnings_out)
            envelope_kwargs["partial_success"] = True
            preflight_envelope = json_envelope("preflight", **envelope_kwargs)

        # JSON output
        if json_mode:
            # W607-EC ``serialize_envelope`` substrate boundary: a raise
            # in ``to_json`` (e.g. a non-JSON-serializable section
            # payload, a __str__ raise on a degraded check entry)
            # surfaces as ``preflight_serialize_envelope_failed:...`` and
            # the command still emits a minimal hand-rolled JSON envelope
            # on the degraded path (Pattern-1 variant C guard — never
            # empty stdout).
            def _serialize_envelope():
                return to_json(preflight_envelope)

            rendered = _run_check_ec("serialize_envelope", _serialize_envelope, default=None)
            # W978 #6: ``rendered is None`` guard before echo so a
            # degraded serialize_envelope does not crash on the print
            # path. The minimal hand-rolled fallback re-surfaces the
            # markers + verdict so consumers reading stdout see the
            # disclosure.
            if rendered is None:
                import json as _json_fallback

                _fallback_summary = {
                    "verdict": verdict,
                    "partial_success": True,
                    "warnings_out": _all_warnings_out(),
                }
                click.echo(
                    _json_fallback.dumps(
                        {
                            "command": "preflight",
                            "summary": _fallback_summary,
                            "warnings_out": _fallback_summary["warnings_out"],
                        }
                    )
                )
            else:
                click.echo(rendered)
            return

        # W607-EC ``format_text`` substrate boundary: a raise during any
        # click.echo formatting (e.g. a __str__ raise on a degraded
        # check entry, a missing key on a degraded sub-envelope) surfaces
        # a ``preflight_format_text_failed:...`` marker rather than
        # crashing the whole command.
        def _format_text():
            # Text output
            click.echo(f"VERDICT: {verdict}\n")
            click.echo(f"Pre-flight check for `{label}`:\n")

            # Blast radius
            blast_desc = f"{blast['affected_symbols']} symbols in {blast['affected_files']} files"
            click.echo(f"  Blast radius:     {blast_desc:<40s} {_severity_tag(blast['severity'])}")

            # Affected tests
            test_desc = f"{tests['direct']} direct, {tests['transitive']} transitive"
            if tests["colocated"]:
                test_desc += f", {tests['colocated']} colocated"
            if tests["cli_invoke"] or tests["module_import"]:
                test_desc += f", {tests['cli_invoke'] + tests['module_import']} cli/import"
            if tests["cli_possible"]:
                test_desc += f", {tests['cli_possible']} possible"
            click.echo(f"  Affected tests:   {test_desc:<40s} {_severity_tag(tests['severity'])}")

            # Complexity
            cc = compl["max_cognitive_complexity"]
            nest = compl["max_nesting_depth"]
            compl_desc = f"cc={cc:.0f}, nest={nest}"
            click.echo(f"  Complexity:       {compl_desc:<40s} {_severity_tag(compl['severity'])}")

            # Coupling
            if coupl["coupled_files"] > 0:
                coupl_desc = f"{coupl['coupled_files']} files often change together"
            else:
                coupl_desc = "no missing co-change partners"
            click.echo(f"  Coupling:         {coupl_desc:<40s} {_severity_tag(coupl['severity'])}")

            # Conventions
            if convs["violation_count"] > 0:
                conv_desc = f"{convs['violation_count']} naming violations"
            else:
                conv_desc = "no violations"
            click.echo(f"  Conventions:      {conv_desc:<40s} {_severity_tag(convs['severity'])}")

            # Fitness — distinguish target-attributed vs sibling failures
            # . The same rule can fail because of OTHER code in
            # the same file ("Max function complexity 50" tripped by a
            # 700-cc neighbour); blaming the changing symbol for that is
            # misleading. We surface both buckets explicitly.
            # Helper: append a ``(name, name, ...)`` parenthetical only when
            # there are names to show — never print a hollow ``()``.
            def _with_names(text: str, names: list[str]) -> str:
                shown = [n for n in names[:3] if n]
                return f"{text} ({', '.join(shown)})" if shown else text

            # W1449 — count passes off the rules that actually RAN. A rule
            # whose checker raised was previously indistinguishable from a
            # rule that ran clean, so ONE broken regex in .roam/fitness.yaml
            # printed "all 1 rules pass  [OK]" while ``roam fitness`` on the
            # same file exited 1 with the re.error.
            _fit_errored = fitns.get("rules_errored", 0) or 0
            _fit_evaluated = fitns.get("rules_evaluated", fitns["rules_checked"] - _fit_errored)
            if fitns["rules_checked"] == 0:
                fit_desc = "no rules configured"
            elif fitns.get("rules_failing_on_target", 0) > 0:
                fit_desc = _with_names(
                    f"{fitns['rules_failing_on_target']} rules currently fail on target",
                    fitns.get("failed_rules") or [],
                )
            elif fitns.get("rules_failing_on_siblings", 0) > 0:
                # Sibling-only failures: the target is clean. Name them from
                # ``failed_rules_on_siblings`` (which agrees with rule_details)
                # — ``failed_rules`` is target-attributed and empty here.
                fit_desc = _with_names(
                    f"target passes; {fitns['rules_failing_on_siblings']} rule(s) fail on sibling symbols",
                    fitns.get("failed_rules_on_siblings") or [],
                )
            elif fitns["rules_failed"] > 0:
                fit_desc = _with_names(
                    f"{fitns['rules_failed']} rules currently fail",
                    fitns.get("failed_rules") or [],
                )
            elif _fit_evaluated > 0:
                fit_desc = f"all {_fit_evaluated} rules pass"
            else:
                # Every configured rule errored — there is no pass count
                # to report, only the unevaluated clause appended below.
                fit_desc = ""

            # The unevaluated clause is APPENDED to whatever the branches
            # above produced, so it survives every branch rather than
            # racing them. Empty when nothing errored → the line stays
            # byte-identical to the pre-W1449 output.
            if _fit_errored:
                _unevaluated = _with_names(
                    f"{_fit_errored} rule(s) could not be evaluated",
                    fitns.get("errored_rules") or [],
                )
                fit_desc = f"{fit_desc}; {_unevaluated}" if fit_desc else _unevaluated
            click.echo(f"  Fitness:          {fit_desc:<40s} {_severity_tag(fitns['severity'])}")

            # Overall
            click.echo(f"\n  Overall risk: {summary_dict.get('risk_level', risk)}")

            # Risk driver — name the row that's pushing the verdict so an
            # agent doesn't have to deduce it.
            # Pick the highest-severity row, breaking ties by category
            # priority (complexity > fitness > tests > coupling > blast >
            # conventions — most actionable first).
            # W607-AW — wrap the driver compute so a malformed severity dict
            # surfaces as ``preflight_risk_driver_failed:...`` and the text
            # output still emits cleanly (driver becomes empty string —
            # ``_risk_driver``'s own clean floor when no row drives the
            # verdict).
            driver = _run_check_aw(
                "risk_driver",
                _risk_driver,
                blast,
                tests,
                compl,
                coupl,
                convs,
                fitns,
                default="",
            )
            if driver:
                click.echo(f"  Risk driver:  {driver}")

            # Suggested tests
            for command in test_run_lines(tests):
                click.echo(f"  Suggested tests: {command}")
            if unknown := tests.get("unknown_runner_files"):
                click.echo(f"  {unknown_runner_message(unknown)}")
            if tests.get("pytest_command_truncated"):
                click.echo(f"  {len(tests['test_files']) - _MAX_SUGGESTED_TEST_FILES} more affected test files")

            # — synergy with the rest of the surface. After a
            # preflight verdict the natural follow-ups depend on the risk
            # level: HIGH/CRITICAL → impact + diagnose; MEDIUM → affected-
            # tests; LOW → roam diff after editing. Centralised in
            # ``next_steps.suggest_next_steps`` so the wording stays
            # consistent across CLI and the JSON envelope. Strip the
            # ``(file:line)`` suffix the resolver appends to ``label`` so
            # the next-step commands carry only the bare symbol name.
            _ns_symbol = label or ""
            if isinstance(_ns_symbol, str):
                _ns_symbol = _ns_symbol.removesuffix(" (not found)").split(" (", 1)[0]
            _ns = suggest_next_steps(
                "preflight",
                {"symbol": _ns_symbol, "risk_level": risk},
            )
            _ns_text = format_next_steps_text(_ns)
            if _ns_text:
                click.echo(_ns_text)
            return None

        _run_check_ec("format_text", _format_text, default=None)

        # W1331 — the same markers the JSON envelope carries must reach the
        # text branch too, or a human reads a clean gate while the machine
        # reader is told the gate degraded. Markers go to STDERR, so stdout
        # stays byte-identical and no golden-output test moves. Emitted
        # AFTER ``format_text`` so a raise inside the renderer is itself
        # disclosed. Empty bucket → no output at all.
        echo_text_warnings(_all_warnings_out())
