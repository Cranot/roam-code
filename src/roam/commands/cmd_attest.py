"""Proof-carrying PR attestation — bundle all evidence into one artifact.

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because attest outputs are in-toto attestations — not per-location
violations. SARIF is reserved for findings with file:line coordinates;
attest's primary deliverable is the in-toto attestation. See action.yml
_SUPPORTED_SARIF allowlist + W1175-RESEARCH Bucket C propagation plan +
W1148 audit memo.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import click

from roam.capability import roam_capability
from roam.commands.changed_files import (
    GitComparisonError,
    get_changed_files_status,
    git_changed_files_against_ref,
    git_comparison_base,
    is_test_file,
)
from roam.commands.changed_files import (
    resolve_exact_changed_files as resolve_changed_to_db,
)
from roam.commands.resolve import ensure_index
from roam.db.connection import batched_in, find_project_root, open_db
from roam.output.formatter import ENVELOPE_SCHEMA_VERSION, abbrev_kind, json_envelope, to_json
from roam.output.risk import normalize_risk_level, risk_rank
from roam.runs.helpers import auto_log

# ---------------------------------------------------------------------------
# W641-followup-D — canonical risk-LEVEL projection (cluster closer)
# ---------------------------------------------------------------------------
#
# Pattern-3a structural close-out (cluster-closer, fifth+ axis after W641 +
# followup-A/B/C):
#
# W641 shipped canonical risk-LEVEL emission on ``cmd_pr_risk`` (third axis
# after W547 severity + W596 confidence). Follow-ups extended the discipline
# to ``cmd_impact`` (W641-followup-A), ``cmd_critique`` (W641-followup-B),
# and ``cmd_pr_bundle`` (W641-followup-C). ``cmd_attest`` is the natural
# cluster closer: it aggregates risk + breaking + budget + fitness signals
# into a single proof-carrying artifact and emits its own internal risk
# level (``LOW``/``MODERATE``/``HIGH``/``CRITICAL`` from ``_collect_risk``),
# but never projected onto the canonical W631 set so agents comparing
# attest's worst-case against pr-risk / impact / critique on a single floor
# had to re-derive the rank.
#
# The attest internal vocabulary is already a near-mirror of W631's
# 4-tier set — the only domain alias is ``MODERATE`` → canonical
# ``medium`` (resolved via ``RISK_ALIASES``).
#
# Conservative-on-critical: ``_collect_risk`` IS allowed to emit
# ``CRITICAL`` (the composite-risk score's >75/100 tier) — unlike
# critique / impact, attest's composite is a multi-factor blend that
# can legitimately reach the critical threshold. We preserve that
# escalation through the projection (do NOT saturate at ``high``).
#
# Safe-floor: missing risk (``_collect_risk`` returned None because
# networkx isn't installed, or a degraded-resolution path produced an
# empty bundle) collapses to ``low`` (W531 CI-safety floor: a
# typo'd / absent label MUST NOT promote into a CI-gating rank).
# Emitted unconditionally — agents can call
# ``risk_rank(summary["risk_level_canonical"])`` without None-handling.


def _attest_risk_level(
    risk: dict | None,
    *,
    warnings_out: list[str] | None = None,
) -> str:
    """Project attest's internal risk dict onto the canonical W631 risk-LEVEL set.

    Returns a string in :data:`roam.output.risk.RISK_LEVELS`
    (``critical``/``high``/``medium``/``low``). Missing / unknown
    inputs safe-floor to ``low`` (the W531 CI-safety lesson: a typo'd
    or absent label MUST NOT promote a finding into a CI-failing rank).

    Unknown ``risk.level`` strings accumulate a marker on *warnings_out*
    (when provided) under the ``attest_unknown_status:<value>`` key so
    Pattern-2 silent-fallback discipline stays loud — the projection
    safe-floors to ``low`` but the marker disambiguates a real-low
    finding from an unrecognised-label drop (mirrors W641-followup-B
    critique + W989 pr-risk + W918 alerts).

    Conservative-on-critical: unlike critique / impact which saturate
    at ``high``, the attest composite-risk score IS allowed to reach
    ``critical`` (the >75/100 tier of ``_collect_risk``). We preserve
    that escalation through the projection.
    """
    if risk is None:
        # Missing risk evidence — networkx import failed OR degraded
        # path. Safe-floor to ``low``; never None.
        return "low"
    level_raw = risk.get("level") if isinstance(risk, dict) else None
    if not level_raw:
        return "low"
    canonical = normalize_risk_level(level_raw)
    if canonical is None:
        # Unknown label — safe-floor + record marker so the silent
        # fallback stays loud.
        if warnings_out is not None:
            warnings_out.append(f"attest_unknown_status:{level_raw}")
        return "low"
    return canonical


# ---------------------------------------------------------------------------
# Evidence collectors
# ---------------------------------------------------------------------------


def _collect_blast_radius(conn, file_map):
    """Compute blast radius for changed files.

    Include callers in other changed files. Exclude only the current
    seed file from its own affected file set.
    """
    from roam.commands.graph_helpers import affected_symbols
    from roam.graph.builder import build_symbol_graph

    graph = build_symbol_graph(conn)
    all_affected_syms = set()
    all_affected_files = set()
    sym_by_file = {}

    # Bulk-fetch symbols for all changed files in one query (was N+1:
    # one SELECT per changed file), then bucket by file_id.
    syms_by_fid: dict = {}
    for row in batched_in(
        conn,
        "SELECT id, name, kind, file_id FROM symbols WHERE file_id IN ({ph})",
        list(file_map.values()),
    ):
        syms_by_fid.setdefault(row["file_id"], []).append(row)

    for path, fid in file_map.items():
        syms = syms_by_fid.get(fid, [])
        sym_by_file[path] = syms

        callers = affected_symbols(graph, (s["id"] for s in syms))
        all_affected_syms.update(callers)
        for sid in callers:
            fp = graph.nodes[sid].get("file_path")
            if fp and fp != path:
                all_affected_files.add(fp)

    return {
        "changed_files": len(file_map),
        "affected_symbols": len(all_affected_syms),
        "affected_files": len(all_affected_files),
        "sym_by_file": sym_by_file,
    }


def _collect_risk(conn, root, file_map, staged, commit_range, affected_count=None):
    """Compute risk score.

    Reuse the measured symbol count, including zero. If blast collection
    failed, compute the score independently without trusting its fallback.
    """
    try:
        from roam.commands.changed_files import is_low_risk_file
        from roam.commands.cmd_coupling import _compute_surprise
        from roam.commands.cmd_pr_risk import (
            _author_count_risk,
            _author_familiarity,
            _calibrated_hotspot_score,
            _detect_author,
        )
    except ImportError:
        return None

    total_syms = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
    author = _detect_author()
    change_fids = list(file_map.values())
    if affected_count is None:
        from roam.commands.graph_helpers import affected_symbols
        from roam.graph.builder import build_symbol_graph

        rows = batched_in(conn, "SELECT id FROM symbols WHERE file_id IN ({ph})", change_fids)
        affected_count = len(affected_symbols(build_symbol_graph(conn), (r["id"] for r in rows)))
    blast_pct = affected_count * 100 / total_syms if total_syms else 0

    # Hotspot factor
    hotspot_score = 0.0
    churn_by_fid = {
        row["file_id"]: row["total_churn"]
        for row in batched_in(conn, "SELECT file_id, total_churn FROM file_stats WHERE file_id IN ({ph})", change_fids)
    }
    churn_data = {path: churn_by_fid[fid] for path, fid in file_map.items() if fid in churn_by_fid}
    if churn_data:
        code_churn = {p: d for p, d in churn_data.items() if not is_low_risk_file(p)}
        repo_churn_rows = conn.execute(
            "SELECT f.path, fs.total_churn FROM file_stats fs "
            "JOIN files f ON fs.file_id = f.id "
            "WHERE fs.total_churn IS NOT NULL"
        ).fetchall()
        repo_code_churn = sorted(
            float(r["total_churn"] or 0)
            for r in repo_churn_rows
            if (r["total_churn"] or 0) > 0 and not is_low_risk_file(r["path"])
        )
        if repo_code_churn and code_churn:
            avg_changed = sum(code_churn.values()) / len(code_churn)
            hotspot_score = _calibrated_hotspot_score(avg_changed, repo_code_churn)

    # Bus factor. Group distinct authors first so NULL retains its original
    # one-row contribution (COUNT(DISTINCT author) would drop it).
    source_fids = [fid for path, fid in file_map.items() if not is_test_file(path) and not is_low_risk_file(path)]
    authors_by_fid = {
        row["file_id"]: row["authors"]
        for row in batched_in(
            conn,
            "SELECT file_id, COUNT(*) AS authors FROM ("
            "SELECT DISTINCT gfc.file_id, gc.author FROM git_file_changes gfc "
            "JOIN git_commits gc ON gfc.commit_id = gc.id "
            "WHERE gfc.file_id IN ({ph})) GROUP BY file_id",
            source_fids,
        )
    }
    author_counts = [authors_by_fid[fid] for fid in source_fids if fid in authors_by_fid]
    bus_factor_risk = _author_count_risk(author_counts) if author_counts else 0.0

    # Test coverage and coupling use the same incoming file edges. Batch
    # only the targets so edges between different batches still count.
    changed = set(change_fids)
    covered = set()
    cross_edges = 0
    for row in batched_in(
        conn,
        "SELECT fe.source_file_id, fe.target_file_id, f.path FROM file_edges fe "
        "LEFT JOIN files f ON fe.source_file_id = f.id WHERE fe.target_file_id IN ({ph})",
        list(changed),
    ):
        if row["source_file_id"] in changed:
            cross_edges += 1
        if row["path"] and is_test_file(row["path"]):
            covered.add(row["target_file_id"])
    test_coverage = sum(fid in covered for fid in source_fids) / len(source_fids) if source_fids else 0.0
    max_possible = len(change_fids) * (len(change_fids) - 1)
    coupling_score = min(1.0, cross_edges / max_possible) if max_possible else 0.0

    # Novelty
    novelty, _, _ = _compute_surprise(conn, change_fids)

    # Author familiarity
    familiarity_risk = 0.0
    if author:
        familiarity_risk, _ = _author_familiarity(conn, author, file_map)

    # Composite risk score
    _factors = [
        min(blast_pct / 100, 0.40),
        hotspot_score * 0.30,
        (1 - test_coverage) * 0.30,
        bus_factor_risk * 0.20,
        coupling_score * 0.20,
        novelty * 0.15,
        familiarity_risk,
    ]
    no_risk = 1.0
    for f in _factors:
        no_risk *= 1 - max(0, min(f, 0.99))
    risk = int(min(100, (1 - no_risk) * 100))

    if risk <= 25:
        level = "LOW"
    elif risk <= 50:
        level = "MODERATE"
    elif risk <= 75:
        level = "HIGH"
    else:
        level = "CRITICAL"

    return {"score": risk, "level": level}


def _collect_breaking(conn, root, base_ref, head_ref=None, changed=None):
    """Detect breaking changes against the current index or a committed endpoint."""
    from roam.commands.cmd_breaking import collect_breaking_changes

    try:
        if changed is None:
            changed = git_changed_files_against_ref(root, base_ref)
        return collect_breaking_changes(conn, root, changed, base_ref, head_ref)
    except GitComparisonError as exc:
        return {
            "removed": [],
            "signature_changed": [],
            "renamed": [],
            "state": "git_error",
            "git_error": exc.kind,
            "git_error_detail": exc.detail,
            "partial_success": True,
        }


def _collect_affected_tests_evidence(conn, sym_by_file, **comparison):
    """Gather affected tests.

    Returns {selected, changed_test, direct, transitive, colocated, cli_invoke,
    module_import, cli_possible, command, test_run, tests}.
    """
    from roam.commands.cmd_affected_tests import count_kinds
    from roam.commands.cmd_diff import _collect_affected_tests

    test_results, run_fields = _collect_affected_tests(conn, sym_by_file, **comparison)
    kind_counts = count_kinds(test_results)
    gaps = run_fields.get("uninspected_test_paths")

    return {
        "selected": len(test_results),
        **({"displayed": 50, "omitted": len(test_results) - 50} if len(test_results) > 50 else {}),
        "changed_test": kind_counts.get("changed_test", 0),
        "file_input": kind_counts.get("file_input", 0),
        **({"partial_success": True, "uninspected_test_paths": gaps} if gaps else {}),
        "direct": kind_counts["direct"],
        "transitive": kind_counts["transitive"],
        "colocated": kind_counts["colocated"],
        "cli_invoke": kind_counts["cli_invoke"],
        "module_import": kind_counts["module_import"],
        "cli_possible": kind_counts["cli_possible"],
        "command": run_fields["pytest_command"],
        "test_run": run_fields,
        "tests": [
            {
                "file": t["file"],
                "symbol": t.get("symbol"),
                "kind": t["kind"],
                "hops": t.get("hops", 0),
                **(
                    {"via": t["via"]}
                    if t["kind"] in {"CLI_POSSIBLE", "CHANGED_TEST", "FILE_INPUT"} and t.get("via")
                    else {}
                ),
            }
            for t in test_results[:50]
        ],
    }


def _collect_budget_evidence(conn, root, base_ref):
    """Evaluate budget rules.

    Returns {rules_checked, passed, failed, skipped, rules}.
    """
    from roam.commands.cmd_budget import _DEFAULT_BUDGETS, _evaluate_rule, _load_budgets
    from roam.commands.metrics_history import collect_metrics
    from roam.graph.diff import find_before_snapshot

    cfg = root / ".roam" / "budget.yaml"
    if not cfg.exists():
        cfg = root / ".roam" / "budget.yml"

    config_warnings: list[str] = []
    budgets = _load_budgets(cfg, warnings_out=config_warnings) if cfg.exists() else []
    if not budgets and not config_warnings:
        budgets = list(_DEFAULT_BUDGETS)

    before = find_before_snapshot(conn, root, base_ref, exact=True)
    if before is None:
        results = [
            {"name": rule.get("name", "unnamed"), "status": "SKIP", "reason": "base snapshot unavailable"}
            for rule in budgets
        ]
    else:
        after = collect_metrics(conn)
        results = [_evaluate_rule(rule, before, after) for rule in budgets]
        for result in results:
            # The standalone budget gate fails a rule with an unmeasured metric.
            # Attest distinguishes missing evidence from a measured exceedance.
            if result["status"] == "FAIL" and result["delta"] is None:
                result["status"] = "SKIP"

    evidence = {
        "rules_checked": len(results),
        "passed": sum(result["status"] == "PASS" for result in results),
        "failed": sum(result["status"] == "FAIL" for result in results),
        "skipped": sum(result["status"] == "SKIP" for result in results),
        "rules": results,
    }
    if config_warnings:
        evidence.update(partial_success=True, warnings=config_warnings)
    return evidence


#: How many individual fitness violations the attestation carries. The cap is
#: kept -- a signed artifact should not grow without bound -- but W1467 makes
#: it disclosed: ``violations_total`` travels beside the truncated list and is
#: what the verdict and the rendered section count.
_FITNESS_EVIDENCE_CAP = 50


def _collect_fitness_evidence(conn, file_map, root):
    """Evaluate fitness rules scoped to changed files.

    Returns ``{rules, violations, violations_total, violations_truncated}``.

    W1467: the list was capped at 50 and ``_compute_verdict`` then derived the
    reported number with ``len(fitness_data["violations"])`` -- i.e. over the
    TRUNCATED list. Measured on roam-code's own index with every indexed file
    in scope, the checker returned 909 violations and the signed attestation
    said "50 fitness violations in changed files". ``_collect_test_evidence``
    in this same module already gets this right: it caps ``tests[:50]`` and
    publishes ``selected: len(test_results)``. A signed artifact is the last
    place a count may be quietly smaller than the measurement it names.
    """
    from roam.commands.cmd_diff import _collect_fitness_violations, _unevaluated_fitness_rules

    # Collection errors belong to the enclosing named check. Returning
    # zero violations on failure would look like a completed assessment.
    rule_results, violations = _collect_fitness_violations(conn, file_map, root)
    unevaluated = len(_unevaluated_fitness_rules(rule_results))
    return {
        "rules": rule_results,
        "violations": violations[:_FITNESS_EVIDENCE_CAP],
        "violations_total": len(violations),
        "violations_truncated": len(violations) > _FITNESS_EVIDENCE_CAP,
        **({"partial_success": True, "unevaluated_rules": unevaluated} if unevaluated else {}),
    }


def _collect_effects_evidence(conn, file_map):
    """Batch effect lookups and emit symbols in original file and name order."""
    effects_list = []
    files = list(file_map.items())
    for start in range(0, len(files), 400):
        batch = files[start : start + 400]
        rows = batched_in(
            conn,
            "SELECT s.file_id, s.name, s.kind, se.effect_type, se.source "
            "FROM symbol_effects se JOIN symbols s ON se.symbol_id = s.id "
            "WHERE s.file_id IN ({ph}) ORDER BY s.file_id, s.name, se.effect_type",
            list(dict.fromkeys(fid for _, fid in batch)),
        )
        by_file = {}
        for row in rows:
            by_file.setdefault(row["file_id"], []).append(row)
        for path, fid in batch:
            sym_effects: dict[str, dict] = {}
            for r in by_file.get(fid, ()):
                name = r["name"]
                if name not in sym_effects:
                    sym_effects[name] = {
                        "symbol": name,
                        "kind": r["kind"],
                        "file": path,
                        "direct_effects": [],
                        "transitive_effects": [],
                    }
                if r["source"] == "direct":
                    sym_effects[name]["direct_effects"].append(r["effect_type"])
                else:
                    sym_effects[name]["transitive_effects"].append(r["effect_type"])

            effects_list.extend(sym_effects.values())
    return effects_list


# ---------------------------------------------------------------------------
# Content hash
# ---------------------------------------------------------------------------


def _content_hash(evidence: dict) -> str:
    """Compute SHA-256 of the evidence payload for tamper detection."""
    canonical = json.dumps(evidence, sort_keys=True, default=str)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Git range helpers
# ---------------------------------------------------------------------------


def _resolve_git_range(root, commit_range):
    """Resolve the commit endpoints, using a merge base for three-dot ranges."""
    if commit_range and ".." in commit_range:
        delimiter = "..." if "..." in commit_range else ".."
        return git_comparison_base(root, commit_range), commit_range.split(delimiter, 1)[1] or "HEAD"
    return commit_range or "HEAD", "HEAD"


def _get_git_hashes(root, base_ref, head_ref):
    """Resolve refs to short hashes."""
    hashes = {}
    for label, ref in [("base", base_ref), ("head", head_ref)]:
        try:
            result = subprocess.run(
                ["git", "rev-parse", "--short", ref],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=10,
                encoding="utf-8",
                errors="replace",
            )
            if result.returncode == 0:
                hashes[label] = result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return hashes


def _build_staleness_contract(root, hashes, tool_version, conn, evidence, budget, tests):
    """Issue #58: record the evidence baseline INSIDE the attestation so a
    downstream agent/reviewer reading it LATER can answer "can I still use this
    as authority, or must I re-run the evidence?" -- without parsing prose.

    Every signal here is already computed by roam (``index_status``, the index
    manifest, the rule/config hashes); this promotes them into one stable,
    named contract. It lives on the ``attestation`` dict, NOT ``evidence`` -- so
    the ``--sign`` ``content_hash`` (which hashes only ``evidence``) stays
    byte-stable and the two axes stay clean: content_hash = tamper, stale_if =
    freshness. Every lookup is best-effort: staleness metadata must never crash
    the attestation build.
    """
    from roam.observability import log_swallowed

    idx = {}
    freshness = None
    try:
        from roam.db.connection import find_project_root
        from roam.db.freshness import project_index_freshness, query_index_freshness

        freshness = query_index_freshness() or project_index_freshness(find_project_root())
        idx = freshness.legacy_status() if freshness is not None else {}
    except Exception as exc:  # noqa: BLE001 -- best-effort freshness, never fatal
        log_swallowed("attest.staleness.index_status", exc)
    # Compare full commit ids: the source snapshot can be fresh after HEAD moved, and short ids differ in length.
    indexed_behind_head = bool(
        freshness is not None
        and freshness.indexed_commit
        and freshness.head_commit
        and freshness.indexed_commit != freshness.head_commit
    )
    indexed_commit = idx.get("indexed_commit")
    head_commit = hashes.get("head") or idx.get("head_commit")
    base_commit = hashes.get("base")

    man = {}
    try:
        from roam.index.manifest import latest_manifest

        man = latest_manifest(conn) or {}
    except Exception as exc:  # noqa: BLE001
        log_swallowed("attest.staleness.manifest", exc)
    config_hash = man.get("config_hash")
    schema_version = man.get("schema_version")
    enabled_extras = man.get("enabled_extras")
    baseline_version = man.get("roam_version") or tool_version

    rule_hashes = {}
    try:
        from roam.evidence import config_hashes

        rule_hashes = config_hashes.stamp_all(root) or {}
    except Exception as exc:  # noqa: BLE001
        log_swallowed("attest.staleness.config_hashes", exc)

    stale_if = [
        {
            "condition": "head_commit_changed",
            "baseline": head_commit,
            "check": "current git HEAD differs from baseline",
        },
        {
            "condition": "indexed_commit_behind_head",
            "baseline": {"indexed_commit": indexed_commit, "head_commit": head_commit},
            "already_true": indexed_behind_head,
        },
        {
            "condition": "working_tree_dirty",
            "baseline": {"dirty_files": idx.get("dirty_files")},
            "check": "source files differ from the index snapshot",
        },
        {
            "condition": "rule_config_hash_changed",
            "baseline": {"index_config_hash": config_hash, **rule_hashes},
            "check": "recompute config/rule hashes and compare",
        },
        {
            "condition": "roam_version_major_changed",
            "baseline": baseline_version,
            "check": "major component of the running roam version differs",
        },
        {
            "condition": "coverage_import_changed",
            "baseline": {"enabled_extras": enabled_extras, "schema_version": schema_version},
            "check": "graph extras (e.g. networkx) or the index schema changed",
        },
        {
            "condition": "target_branch_moved",
            "baseline": base_commit,
            "check": "the resolved base ref now points at a different commit",
        },
    ]

    not_checked = []
    if evidence.get("risk") is None:
        not_checked += ["risk_score", "blast_radius"]
    # rules_checked includes skipped rules. Preserve mixed results in
    # evidence, but disclose a completely unmeasured budget here.
    if (
        not isinstance(budget, dict)
        or not budget.get("rules_checked")
        or budget.get("skipped") == budget["rules_checked"]
    ):
        not_checked.append("budget_rules")
    if not (isinstance(tests, dict) and tests.get("selected")):
        not_checked.append("affected_tests")
    for check in evidence.get("incomplete_checks", ()):
        if check == "fitness":
            fitness = evidence.get("fitness", {})
            if len(fitness.get("rules", ())) > fitness.get("unevaluated_rules", 0):
                continue  # Some rules ran. The evidence reports the missing subset.
        if check not in not_checked:
            not_checked.append(check)

    git_range = f"{base_commit or ''}..{head_commit or ''}"
    return {
        "indexed_commit": indexed_commit,
        "head_commit": head_commit,
        "stale_if": stale_if,
        "not_checked": not_checked,
        "verification_command": f"roam attest {git_range} --format json",
        "privacy": {
            "source_code_included": False,
            "identifiers_included": True,
            "content": (
                "sha256 hashes, counts, and symbol/identifier names only "
                "-- no source bodies, prompts, transcripts, or secrets"
            ),
            "telemetry": "none",
            "network_required": False,
            "remote_url_credentials_stripped": True,
        },
    }


# ---------------------------------------------------------------------------
# Verdict computation
# ---------------------------------------------------------------------------


def _breaking_change_count(breaking):
    return sum(len(breaking.get(kind, [])) for kind in ("removed", "signature_changed", "renamed"))


def _budget_incomplete(budget):
    return bool(budget.get("partial_success") or budget.get("skipped"))


def _compute_verdict(risk, breaking_data, fitness_data, budget_data):
    """Determine safe_to_merge, conditions, and warnings.

    Returns {safe_to_merge, conditions, warnings}.
    """
    conditions = []
    warnings = []
    safe = True

    # Breaking changes
    total_breaking = _breaking_change_count(breaking_data)
    if total_breaking > 0:
        safe = False
        warnings.append(f"{total_breaking} breaking changes detected")

    # High-risk changes require review before attest can clear them.
    if risk and risk.get("level") in ("HIGH", "CRITICAL"):
        safe = False
        conditions.append("review high-risk changes")
        warnings.append(f"risk level is {risk['level']} ({risk['score']}/100)")

    # Budget violations
    budget_failed = budget_data.get("failed", 0)
    if budget_failed > 0:
        safe = False
        conditions.append(f"{budget_failed} budget(s) exceeded")
    if budget_data.get("partial_success"):
        warnings.append("budget evidence incomplete")
    warnings.extend(budget_data.get("warnings", ()))
    if skipped_budgets := budget_data.get("skipped", 0):
        warnings.append(f"{skipped_budgets} budget(s) skipped")
    if risk is None:
        warnings.append("risk evidence unavailable")

    # Fitness violations. W1467: count the MEASUREMENT, not the truncated
    # evidence list. ``violations_total`` falls back to the list length only
    # for evidence built before this field existed.
    fitness_violations = fitness_data.get("violations_total")
    if fitness_violations is None:
        fitness_violations = len(fitness_data.get("violations", []))
    if fitness_violations > 0:
        warnings.append(f"{fitness_violations} fitness violations in changed files")

    # Tests needed
    conditions.append("run selected tests")

    kind = breaking_data.get("git_error") or breaking_data.get("state")
    if kind:
        warnings.append(f"breaking comparison could not run: {kind}")
    if safe and (
        risk is None
        or _budget_incomplete(budget_data)
        or kind
        or breaking_data.get("files_not_analyzed")
        or breaking_data.get("partial_success")
    ):
        safe = None

    return {
        "safe_to_merge": safe,
        "conditions": conditions,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Markdown formatter
# ---------------------------------------------------------------------------


def _attestation_render_model_for_format_parity(evidence):
    """Project shared evidence facts once so text and markdown stay aligned."""
    breaking = evidence.get("breaking_changes", {})
    removed = breaking.get("removed", [])
    signature_changed = breaking.get("signature_changed", [])
    renamed = breaking.get("renamed", [])
    effects = evidence.get("effects", [])

    return {
        "risk": evidence.get("risk"),
        "blast": evidence.get("blast_radius", {}),
        "breaking_error": {key: breaking[key] for key in ("state", "git_error", "git_error_detail") if key in breaking},
        "breaking_skipped": breaking.get("files_not_analyzed", []),
        "removed": removed,
        "signature_changed": signature_changed,
        "renamed": renamed,
        "removed_count": len(removed),
        "signature_changed_count": len(signature_changed),
        "renamed_count": len(renamed),
        "total_breaking": len(removed) + len(signature_changed) + len(renamed),
        "fitness": evidence.get("fitness", {}),
        "budget": evidence.get("budget", {}),
        "tests": evidence.get("tests", {}),
        "effects": effects,
        "effect_items": [
            (effect, effect.get("direct_effects", []) + effect.get("transitive_effects", [])) for effect in effects
        ],
    }


def _attestation_report_plan_for_evidence_parity(attestation, evidence, verdict):
    """Collect report decisions once so text and markdown cannot drift."""
    model = _attestation_render_model_for_format_parity(evidence)
    budget = model["budget"]
    tests = model["tests"]
    effect_items = model["effect_items"]
    total_breaking = model["total_breaking"]

    return {
        "safe_to_merge": verdict["safe_to_merge"],
        "conditions": verdict["conditions"],
        "warnings": verdict["warnings"],
        "risk": model["risk"],
        "blast": model["blast"],
        "breaking": {
            "removed": model["removed_count"],
            "signature_changed": model["signature_changed_count"],
            "renamed": model["renamed_count"],
            "total": total_breaking,
            **model["breaking_error"],
        },
        "has_breaking_changes": total_breaking > 0,
        "breaking_skipped": model["breaking_skipped"],
        "removed_preview": model["removed"][:5],
        "budget": budget,
        "budget_rules": budget.get("rules", []),
        "has_budget": budget.get("rules_checked", 0) > 0,
        "fitness_violations": model["fitness"].get("violations", []),
        # W1467: the rendered header must name the measurement, not the slice.
        "fitness_violations_total": model["fitness"].get(
            "violations_total", len(model["fitness"].get("violations", []))
        ),
        "tests": tests,
        "has_tests": tests.get("selected", 0) > 0,
        "test_command": tests.get("command", ""),
        "effect_items": effect_items,
        "has_effects": bool(effect_items),
        "tool_version": attestation.get("tool_version", "?"),
        "timestamp": attestation.get("timestamp", "?"),
        "content_hash": attestation.get("content_hash"),
        "git_range": attestation.get("git_range", "?"),
    }


def _attestation_report_lines(attestation, evidence, verdict, fmt):
    """Build the rendered attestation report lines for the given format."""
    plan = _attestation_report_plan_for_evidence_parity(attestation, evidence, verdict)
    return _render_attestation_report(plan, fmt)


def _format_markdown(attestation, evidence, verdict):
    """Format attestation as GitHub/GitLab compatible markdown."""
    return "\n".join(_attestation_report_lines(attestation, evidence, verdict, "markdown"))


def _run_attest_boundary_for_evidence_continuity(
    phase: str,
    marker_bucket: list[str],
    fn,
    *args,
    default=None,
    **kwargs,
):
    """Run an attest boundary while preserving partial evidence on failure."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 -- top-level disclosure
        marker_bucket.append(f"attest_{phase}_failed:{type(exc).__name__}:{exc}")
        return default


def _combined_attest_warnings_for_evidence_continuity(
    attest_warnings_out: list[str],
    substrate_warnings_out: list[str],
    aggregation_warnings_out: list[str],
) -> list[str]:
    """Merge attest warning buckets in the emitted contract order."""
    return list(attest_warnings_out) + list(substrate_warnings_out) + list(aggregation_warnings_out)


def _mark_attest_partial_evidence(summary_block: dict, envelope_kwargs: dict, warnings_out: list[str]) -> None:
    """Mirror warning markers where agents read degraded attest evidence."""
    if not warnings_out:
        return
    summary_block["warnings_out"] = list(warnings_out)
    summary_block["partial_success"] = True
    envelope_kwargs["warnings_out"] = list(warnings_out)
    envelope_kwargs["partial_success"] = True


def _build_attest_envelope_that_preserves_late_markers(
    *,
    summary_block: dict,
    attestation: dict,
    evidence: dict,
    verdict: dict,
    risk_level_canonical: str | None,
    risk_rank_int: int | None,
    attest_verdict_str: str,
    attest_warnings_out: list[str],
    substrate_warnings_out: list[str],
    aggregation_warnings_out: list[str],
    _run_check_bt,
    target: str,
    root: Path,
) -> dict:
    """Build the attest envelope so late disclosure markers still emit."""
    combined_warnings_out = _combined_attest_warnings_for_evidence_continuity(
        attest_warnings_out,
        substrate_warnings_out,
        aggregation_warnings_out,
    )
    envelope_kwargs: dict = dict(
        summary=summary_block,
        attestation=attestation,
        evidence=evidence,
        verdict=verdict,
        # W641-followup-D — top-level mirrors of summary.risk_level_canonical /
        # summary.risk_rank so consumers that read the top-level envelope head
        # see the canonical bucket without descending into ``summary``.
        risk_level_canonical=risk_level_canonical,
        risk_rank=risk_rank_int,
        **(
            {"files_not_analyzed": evidence["breaking_changes"]["files_not_analyzed"]}
            if evidence.get("breaking_changes", {}).get("files_not_analyzed")
            else {}
        ),
    )
    if evidence.get("incomplete_checks"):
        envelope_kwargs["partial_success"] = True
    if evidence.get("unresolved_files"):
        envelope_kwargs.update(unresolved_files=evidence["unresolved_files"], partial_success=True)
    _mark_attest_partial_evidence(summary_block, envelope_kwargs, combined_warnings_out)

    envelope_floor: dict = {
        "command": "attest",
        "schema_version": ENVELOPE_SCHEMA_VERSION,
        "summary": {
            "verdict": attest_verdict_str,
            "partial_success": True,
            "warnings_out": list(combined_warnings_out),
        },
        "warnings_out": list(combined_warnings_out),
    }
    attest_envelope = _run_check_bt(
        "serialize_envelope",
        json_envelope,
        "attest",
        default=envelope_floor,
        **envelope_kwargs,
    )
    if attest_envelope is envelope_floor and aggregation_warnings_out:
        combined_warnings_out = _combined_attest_warnings_for_evidence_continuity(
            attest_warnings_out,
            substrate_warnings_out,
            aggregation_warnings_out,
        )
        envelope_floor["summary"]["warnings_out"] = list(combined_warnings_out)
        envelope_floor["warnings_out"] = list(combined_warnings_out)
        attest_envelope = envelope_floor

    _run_check_bt(
        "auto_log",
        auto_log,
        attest_envelope,
        action="attest",
        target=target,
        repo_root=root,
        default=None,
    )
    if aggregation_warnings_out and not any(
        m.startswith("attest_auto_log_failed:") for m in (summary_block.get("warnings_out") or [])
    ):
        combined_warnings_out = _combined_attest_warnings_for_evidence_continuity(
            attest_warnings_out,
            substrate_warnings_out,
            aggregation_warnings_out,
        )
        _mark_attest_partial_evidence(summary_block, envelope_kwargs, combined_warnings_out)
        attest_envelope = _run_check_bt(
            "serialize_envelope",
            json_envelope,
            "attest",
            default=envelope_floor,
            **envelope_kwargs,
        )

    return attest_envelope


# ---------------------------------------------------------------------------
# CLI command
# ---------------------------------------------------------------------------


def _emit_attestation_output(output, output_file):
    """Emit an attestation, writing file artifacts atomically."""
    if output_file:
        from roam.atomic_io import atomic_write_text

        atomic_write_text(Path(output_file), output)
        click.echo(f"Attestation written to {output_file}")
    else:
        click.echo(output)


@roam_capability(
    name="attest",
    category="workflow",
    summary="Generate a proof-carrying PR attestation",
    maturity="stable",
    mcp_expose=False,
    mcp_preset=("core", "compliance"),
    side_effect=True,
    task_required=False,
    destructive=False,
    stale_sensitive=True,
    ai_safe=False,
    requires_index=True,
)
@click.command("attest")
@click.argument("commit_range", required=False, default=None)
@click.option("--staged", is_flag=True, help="Attest staged changes only.")
@click.option(
    "--format",
    "output_format",
    default="text",
    type=click.Choice(["text", "markdown", "json"]),
    help="Output format (default: text).",
)
@click.option("--sign", is_flag=True, help="Include SHA-256 content hash for tamper detection.")
@click.option("--output", "output_file", default=None, help="Write attestation to file.")
@click.pass_context
def attest_cmd(ctx, commit_range, staged, output_format, sign, output_file):
    """Generate a proof-carrying PR attestation.

    Bundles blast radius, risk score, breaking changes, fitness violations,
    budget consumed, affected tests, and effects into a single verifiable
    evidence artifact. Use --format markdown for PR comments.

    Unlike ``pr-risk`` (which produces a single composite risk score),
    this command assembles multiple independent evidence dimensions into
    one auditable artifact.

    The JSON envelope emits ``summary.risk_level_canonical`` +
    ``summary.risk_rank`` on the canonical W631 risk-LEVEL axis
    (``critical``/``high``/``medium``/``low``) so cross-command floor
    comparators against ``pr-risk`` / ``impact`` / ``critique`` /
    ``pr-bundle`` work on a single floor. Missing risk safe-floors to
    ``low`` (the W531 CI-safety lesson); the verdict line terminates on
    ``(risk_level <canonical>)`` per LAW 6 (standalone-parseable).

    \b
    Examples:
      roam attest                          # attest uncommitted changes
      roam attest --staged                 # attest staged changes
      roam attest main..HEAD               # attest full branch
      roam attest --format markdown        # PR comment format
      roam attest --sign --output a.json   # signed JSON artifact

    See also ``cga`` (CodeGraph attestation), ``pr-risk`` (single
    composite risk score), and ``audit-trail-verify`` (verify a
    previously-signed artifact).
    """
    if commit_range == "":
        raise click.BadParameter("Git ref or range cannot be empty", param_hint="COMMIT_RANGE")
    json_mode = ctx.obj.get("json") if ctx.obj else False
    # --format json is equivalent to --json
    if output_format == "json":
        json_mode = True
    ensure_index()
    root = find_project_root()

    # -- W607-AD substrate-boundary plumbing --------------------------
    #
    # cmd_attest is the proof-carrying PR attestation aggregator: it
    # composes blast-radius / risk / breaking / fitness / budget / tests
    # / effects evidence into a single auditable artifact. Each collector
    # is a substrate boundary that can raise -- e.g. a malformed graph
    # row inside ``_collect_blast_radius`` or a missing optional import
    # propagating through ``_collect_risk`` previously crashed the whole
    # attestation build. W607-AD wraps each collector + the
    # ``get_changed_files`` shared-helper boundary with ``_run_check_ad``
    # so a raise becomes a structured
    # ``attest_<phase>_failed:<exc_class>:<detail>`` marker on
    # ``_w607ad_warnings_out`` -- the envelope still emits cleanly with
    # whatever signal the remaining substrates produced.
    #
    # cmd_attest sits on the W805 cross-artifact consistency family
    # (CGA / VSA / Rekor pipeline): the W607-AD markers fire AT RUNTIME
    # when an emission boundary raises, complementing the W805 xfail-
    # strict pins that catch structural inconsistency at the dataclass
    # level.
    #
    # Marker prefix discipline: every W607-AD substrate marker uses the
    # canonical ``attest_<phase>_failed:<exc_class>:<detail>`` shape.
    # The accumulator is intentionally distinct from the pre-existing
    # ``_attest_warnings_out`` bucket (W641-followup-D unknown-status
    # tracking) so the two axes don't entangle: unknown-status is a
    # data-shape disclosure (a risk.level couldn't be mapped to the
    # canonical W631 set), while W607-AD is a substrate-CALL disclosure
    # (a helper raised before producing its floor value). Both feed the
    # same envelope ``warnings_out`` field on emission; ``partial_success``
    # flips when EITHER bucket is non-empty.
    _w607ad_warnings_out: list[str] = []

    def _run_check_ad(phase: str, fn, *args, default=None, **kwargs):
        """Run one substrate helper with W607-AD marker emission.

        On a clean call the result is returned as-is. On an uncaught
        exception, surface an ``attest_<phase>_failed:<exc_class>:<detail>``
        marker via ``_w607ad_warnings_out`` and return *default* -- the
        envelope still emits cleanly with the remaining substrates.
        """
        return _run_attest_boundary_for_evidence_continuity(
            phase,
            _w607ad_warnings_out,
            fn,
            *args,
            default=default,
            **kwargs,
        )

    # W607-BT -- ADDITIVE aggregation-phase plumbing on top of the
    # W607-AD substrate-CALL markers. W607-AD already wrapped the 11
    # substrate-helper boundaries (get_changed_files / resolve_changed_to_db /
    # collect_blast_radius / collect_risk / collect_breaking /
    # collect_fitness / collect_budget / collect_tests / collect_effects /
    # content_hash / compute_verdict); W607-BT extends marker coverage to
    # the AGGREGATION-PHASE boundaries that W607-AD left unguarded:
    #
    #   - ``score_classify``       -- per-factor classification of the
    #                                 internal attest risk-LEVEL set
    #                                 (``LOW``/``MODERATE``/``HIGH``/
    #                                 ``CRITICAL``) via ``_attest_risk_level``
    #                                 -- mirror of cmd_diff's W607-BP
    #                                 severity_classify pattern with
    #                                 default=None driving the
    #                                 score_classification "unknown" sentinel
    #   - ``severity_normalize``   -- canonical W631 risk-LEVEL projection
    #                                 (``normalize_risk_level`` + ``risk_rank``)
    #                                 -- CRITICAL-PATH instrumentation: this
    #                                 is the only edit-loop command where
    #                                 the projection legitimately reaches
    #                                 ``critical`` (the composite-risk score
    #                                 >75/100 tier). Mirror of cmd_diff
    #                                 W607-BP / cmd_critique W607-BL but
    #                                 without saturation-at-high
    #   - ``compute_verdict``      -- augmented_verdict text build with the
    #                                 canonical risk_level suffix (LAW 6
    #                                 standalone-parse) via ``_make_verdict_str``
    #   - ``auto_log``             -- active-run ledger write (silent no-op
    #                                 if no run is active, but the underlying
    #                                 ``auto_log`` can still raise on HMAC
    #                                 chain misshape or filesystem failures)
    #   - ``serialize_envelope``   -- ``json_envelope("attest", ...)`` projection
    #                                 (downstream contract changes / shape
    #                                 regressions)
    #
    # cmd_attest is the proof-carrying PR attestation aggregator: it
    # composes blast-radius / risk / breaking / fitness / budget / tests /
    # effects evidence into a single auditable artifact. With W607-BT
    # landed, the full W631 risk-LEVEL vocabulary range is now dual-bucket
    # plumbed -- cmd_attest is the only command in the W607-* family that
    # legitimately reaches ``risk_level "critical"`` (the >75/100 tier of
    # ``_collect_risk``).
    #
    # Marker family ``attest_*`` -- same family as W607-AD (additive,
    # not a separate prefix). Empty bucket -> byte-identical envelope.
    _w607bt_warnings_out: list[str] = []

    def _run_check_bt(phase: str, fn, *args, default=None, **kwargs):
        """Run one aggregation-phase boundary with W607-BT marker emission.

        Mirror of ``_run_check_ad`` shape (same ``attest_<phase>_failed:``
        marker family) but writes into ``_w607bt_warnings_out`` so the
        additive bucket stays distinguishable in tests + audits.
        """
        return _run_attest_boundary_for_evidence_continuity(
            phase,
            _w607bt_warnings_out,
            fn,
            *args,
            default=default,
            **kwargs,
        )

    # W805-OOOO: use get_changed_files_status so a bogus commit-range emits
    # state="git_error" + git_error=<kind> instead of being byte-identical to
    # a genuinely clean working tree (both previously got state="no_changes").
    # A raise inside the lookup floors to the same "could not ask" answer.
    git_details: list[str] = []
    changed, _git_err_kind = _run_check_ad(
        "get_changed_files",
        get_changed_files_status,
        root,
        staged=staged,
        commit_range=commit_range,
        error_details=git_details,
        default=([], None),
    )
    if changed:
        try:
            base_ref, head_ref = _resolve_git_range(root, commit_range)
        except GitComparisonError as exc:
            changed, _git_err_kind = [], exc.kind
            git_details.append(exc.detail)
    if not changed:
        # Pattern 1D / Pattern 2: no-changes is a degraded-resolution path,
        # NOT a fully-assessed "safe to merge" verdict. An agent reading
        # ``summary.safe_to_merge`` must not see ``True`` when the underlying
        # check never ran (there was nothing to assess). Disclose state +
        # partial_success explicitly so the verdict and the field agree.
        label = commit_range or ("staged" if staged else "uncommitted")
        # Keep canonical risk keys on every exit. A valid empty diff retains
        # its historical low floor; an unavailable comparison has unknown risk.
        _empty_risk_level_canonical = "low"
        _empty_risk_rank = risk_rank(_empty_risk_level_canonical)
        # W805-OOOO: distinguish git-error (bogus ref) from genuinely clean
        # tree by emitting state="git_error" + git_error=<kind> on the error
        # path. Clean tree still gets state="no_changes".
        comparison_failed = _git_err_kind is not None or bool(_w607ad_warnings_out)
        if comparison_failed:
            _empty_state = "git_error" if _git_err_kind else "changed_files_unavailable"
            _empty_risk_level_canonical = None
            _empty_risk_rank = None
            _empty_summary_extra: dict = (
                {"git_error": _git_err_kind, "git_error_detail": "\n".join(git_details)} if _git_err_kind else {}
            )
        else:
            _empty_state = "no_changes"
            _empty_summary_extra = {}
        _empty_summary: dict = {
            "verdict": (
                f"could not read changed files for {label}: {_git_err_kind or _empty_state}"
                if comparison_failed
                else f"no changes found for {label} (risk_level {_empty_risk_level_canonical})"
            ),
            "state": _empty_state,
            "partial_success": True,
            "safe_to_merge": None,
            "risk_level_canonical": _empty_risk_level_canonical,
            "risk_rank": _empty_risk_rank,
            **_empty_summary_extra,
        }
        _empty_envelope_kwargs: dict = {
            "summary": _empty_summary,
            "risk_level_canonical": _empty_risk_level_canonical,
            "risk_rank": _empty_risk_rank,
        }
        # This branch returns before the full envelope is built, so a marker
        # raised by the lookup above is carried here or it reaches nobody.
        _mark_attest_partial_evidence(_empty_summary, _empty_envelope_kwargs, _w607ad_warnings_out)
        _attest_empty_envelope = json_envelope("attest", **_empty_envelope_kwargs)
        auto_log(_attest_empty_envelope, action="attest", target=label, repo_root=root)
        if json_mode or output_format == "json":
            output = to_json(_attest_empty_envelope)
        elif comparison_failed:
            output = "\n".join([f"VERDICT: {_empty_summary['verdict']}", *git_details, *_w607ad_warnings_out])
        else:
            output = f"No changes found for {label}."
        _emit_attestation_output(output, output_file)
        return

    hashes = _get_git_hashes(root, base_ref, head_ref)
    with open_db(readonly=True) as conn:
        is_range = bool(commit_range and ".." in commit_range)
        # Match get_changed_files_status precedence. Git :0:path reads the
        # staged blob, even if a later edit changed the working file again.
        staged_only = staged and commit_range is None
        comparison_head = ":0" if staged_only else head_ref if is_range else None
        breaking = _run_check_ad(
            "collect_breaking",
            _collect_breaking,
            conn,
            root,
            base_ref,
            comparison_head,
            changed if is_range or staged_only else None,
            default=None,
        )
        if breaking is None:
            breaking = {
                "removed": [],
                "signature_changed": [],
                "renamed": [],
                "state": "breaking_unavailable",
                "partial_success": True,
            }
        skipped = breaking.get("files_not_analyzed", [])
        if breaking.get("partial_success") and not (skipped or breaking.get("state") or breaking.get("git_error")):
            breaking = {**breaking, "state": "breaking_unavailable"}
        breaking_failure = {key: breaking[key] for key in ("state", "git_error", "git_error_detail") if key in breaking}
        file_map = _run_check_ad("resolve_changed_to_db", resolve_changed_to_db, conn, changed, default={}) or {}

        if not file_map:
            # Pattern-1C / Pattern-1D: emit a structured envelope on the
            # degraded-resolution path so JSON consumers see a non-empty
            # response (not empty stdout) and the verdict discloses that
            # none of the changed files resolved against the index. Mirrors
            # the empty-changeset envelope above at L686-694.
            label = commit_range or ("staged" if staged else "uncommitted")
            # W641-followup-D — unresolved path still emits canonical
            # risk-LEVEL fields. The W531 CI-safety floor applies even
            # on a degraded-resolution branch: a typo'd / absent label
            # must NOT promote a finding into a CI-failing rank. The
            # underlying risk was never assessed (the resolver failed),
            # so the floor lands on ``low`` — the verdict + safe_to_merge
            # carry the actionable disclosure.
            _unresolved_risk_level_canonical = "low"
            _unresolved_risk_rank = risk_rank(_unresolved_risk_level_canonical)
            comparison_details = {}
            breaking_count = _breaking_change_count(breaking)
            partial_verdict = _compute_verdict(None, breaking, {}, {})
            if skipped:
                comparison_details["files_not_analyzed"] = skipped
            if is_range or breaking_failure or breaking_count:
                comparison_details["evidence"] = {"breaking_changes": breaking}
            breaking_failure_kind = breaking_failure.get("git_error") or breaking_failure.get("state")
            verdict_suffix = ""
            if breaking_failure_kind:
                _unresolved_risk_level_canonical = None
                _unresolved_risk_rank = None
                verdict_suffix = f" (breaking comparison could not run: {breaking_failure_kind})"
            if skipped:
                verdict_suffix += f" (breaking comparison skipped {len(skipped)} submodule path(s))"
            _attest_unresolved_envelope = json_envelope(
                "attest",
                summary={
                    "verdict": (
                        f"{_make_verdict_str(partial_verdict, None)}. "
                        f"{len(changed)} changed files unresolved against the index "
                        f"({label}); run `roam index` then re-attest{verdict_suffix}"
                    ),
                    "safe_to_merge": partial_verdict["safe_to_merge"],
                    "partial_success": True,
                    "resolution": "unresolved",
                    "unresolved_file_count": len(changed),
                    "breaking_changes": breaking_count or (None if breaking_failure else 0),
                    "risk_level_canonical": _unresolved_risk_level_canonical,
                    "risk_rank": _unresolved_risk_rank,
                    **breaking_failure,
                },
                risk_level_canonical=_unresolved_risk_level_canonical,
                risk_rank=_unresolved_risk_rank,
                unresolved_files=sorted(changed),
                verdict=partial_verdict,
                **comparison_details,
            )
            _mark_attest_partial_evidence(
                _attest_unresolved_envelope["summary"], _attest_unresolved_envelope, _w607ad_warnings_out
            )
            auto_log(_attest_unresolved_envelope, action="attest", target=label, repo_root=root)
            if json_mode or output_format == "json":
                output = to_json(_attest_unresolved_envelope)
            else:
                lines: list[str] = []
                _append_attestation_verdict_section(lines, partial_verdict, output_format == "markdown")
                lines.append(f"{len(changed)} changed files not found in index ({label}). Run `roam index` first.")
                lines.extend(f"Skipped {entry['file']} (submodule pointer)." for entry in skipped)
                if breaking_failure_kind:
                    if detail := breaking_failure.get("git_error_detail"):
                        lines.append(detail)
                lines.extend(_w607ad_warnings_out)
                output = "\n".join(lines)
            _emit_attestation_output(output, output_file)
            return

        # -- Collect all evidence --------------------------------------
        # W607-AD wraps every collector. Each collector's documented
        # empty-floor (matching its happy-path return shape) is passed
        # as ``default=`` so a raise degrades cleanly and the envelope
        # still emits whatever signal the remaining collectors produced.

        # 1. Blast radius
        blast = _run_check_ad(
            "collect_blast_radius",
            _collect_blast_radius,
            conn,
            file_map,
            default={
                "changed_files": len(file_map),
                "affected_symbols": 0,
                "affected_files": 0,
                "per_file": [],
                "partial_success": True,
            },
        )
        sym_by_file = blast.pop("sym_by_file", {})

        # 2. Risk score
        risk = _run_check_ad(
            "collect_risk",
            _collect_risk,
            conn,
            root,
            file_map,
            staged,
            commit_range,
            None if blast.get("partial_success") else blast.get("affected_symbols"),
            default=None,
        )

        # 4. Fitness violations
        fitness = _run_check_ad(
            "collect_fitness",
            _collect_fitness_evidence,
            conn,
            file_map,
            root,
            default={
                "rules": [],
                "violations": [],
                "violations_total": None,
                "violations_truncated": False,
                "partial_success": True,
            },
        )

        # 5. Budget consumed
        budget = _run_check_ad(
            "collect_budget",
            _collect_budget_evidence,
            conn,
            root,
            base_ref,
            default={"rules_checked": 0, "passed": 0, "failed": 0, "skipped": 0, "rules": [], "partial_success": True},
        )

        # 6. Affected tests
        tests = _run_check_ad(
            "collect_tests",
            _collect_affected_tests_evidence,
            conn,
            sym_by_file,
            staged=staged,
            commit_range=commit_range,
            default={
                "selected": 0,
                "changed_test": 0,
                "file_input": 0,
                "partial_success": True,
                "direct": 0,
                "transitive": 0,
                "colocated": 0,
                "cli_invoke": 0,
                "module_import": 0,
                "cli_possible": 0,
                "command": "",
                "tests": [],
            },
        )

        # 7. Effects
        effects = _run_check_ad(
            "collect_effects",
            _collect_effects_evidence,
            conn,
            file_map,
            default=None,
        )
        incomplete_checks = []
        staged_mismatch = []
        if staged_only:
            # Graph evidence uses indexed working files. Do not clear a
            # staged change if those files differ or Git cannot compare them.
            details: list[str] = []
            unstaged, error = _run_check_ad(
                "compare_staged_worktree",
                get_changed_files_status,
                root,
                untracked=True,
                error_details=details,
                default=([], "git_error"),
            )
            staged_mismatch = sorted(set(changed).intersection(unstaged))
            if error or details:
                incomplete_checks.append("staged_worktree_comparison")
            if staged_mismatch:
                incomplete_checks.append("staged_worktree_mismatch")
        if fitness.get("partial_success"):
            incomplete_checks.append("fitness")
        if tests.get("partial_success"):
            incomplete_checks.append("affected_tests")
        if effects is None:
            incomplete_checks.append("effects")
            effects = []

        # -- Build attestation -----------------------------------------

        # Tool version
        try:
            import roam

            tool_version = roam.__version__
        except (ImportError, AttributeError):
            tool_version = "unknown"

        now = datetime.now(timezone.utc)

        evidence = {
            "blast_radius": blast,
            "risk": risk,
            "breaking_changes": breaking,
            "fitness": fitness,
            "budget": budget,
            "tests": tests,
            "effects": effects,
            **({"incomplete_checks": incomplete_checks} if incomplete_checks else {}),
            **({"staged_worktree_mismatch": staged_mismatch} if staged_mismatch else {}),
        }

        unresolved = sorted(set(changed).difference(file_map))
        if unresolved:
            evidence["unresolved_files"] = unresolved

        attestation = {
            "version": "1.0",
            "tool": "roam-code",
            "tool_version": tool_version,
            "timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "git_range": f"{hashes.get('base', base_ref)}..{hashes.get('head', head_ref)}",
        }

        # Issue #58: promote roam's scattered freshness signals (index_status,
        # the index manifest, config hashes) into one stable, first-class
        # staleness contract on the attestation body -- so a downstream agent
        # reading this later can decide whether to trust it or re-run.
        attestation.update(_build_staleness_contract(root, hashes, tool_version, conn, evidence, budget, tests))

        if sign:
            # W607-AD: signing boundary -- the CRYPTOGRAPHIC core. A
            # raise here previously crashed the whole attestation build
            # (e.g. unserialisable evidence dict).
            def _stamp_content_hash() -> None:
                attestation["content_hash"] = _content_hash(evidence)

            _run_check_ad("content_hash", _stamp_content_hash, default=None)

        verdict = _run_check_ad(
            "compute_verdict",
            _compute_verdict,
            risk,
            breaking,
            fitness,
            budget,
            default={"safe_to_merge": False, "conditions": [], "warnings": []},
        )

        if incomplete_checks:
            if verdict["safe_to_merge"] is True:
                verdict["safe_to_merge"] = None
            verdict["warnings"].append("Incomplete checks: " + ", ".join(incomplete_checks))

        if blast.get("partial_success"):
            if verdict["safe_to_merge"] is True:
                verdict["safe_to_merge"] = None
            verdict["warnings"].append("blast radius evidence unavailable")

        if unresolved:
            # Missing coverage can withhold clearance but must preserve a known failure.
            if verdict["safe_to_merge"] is True:
                verdict["safe_to_merge"] = None
            scope = f"{len(unresolved)} of {len(file_map) + len(unresolved)} changed files missing from the index"
            preview = ", ".join(repr(path) for path in unresolved[:5])
            verdict["warnings"].append(f"{scope} ({preview}{', ...' if len(unresolved) > 5 else ''})")

        # W641-followup-D — canonical W631 risk-LEVEL projection from the
        # internal attest risk dict. Conservative-on-critical: unlike
        # critique / impact which saturate at ``high``, attest's
        # composite-risk score IS allowed to reach ``critical`` (the
        # >75/100 tier of ``_collect_risk``). Missing risk (networkx
        # import failed OR degraded path) safe-floors to ``low``.
        # Unknown ``risk.level`` strings accumulate a marker on
        # ``_attest_warnings_out`` so Pattern-2 silent-fallback stays
        # loud (mirrors W641-followup-B critique).
        _attest_warnings_out: list[str] = []
        # W607-BT -- score_classify boundary. Wraps the ``_attest_risk_level``
        # projection so a future closed-enum vocabulary refactor surfaces a
        # marker rather than crashing the envelope. Floors to ``None`` so
        # the score_classification "unknown" sentinel disambiguates a
        # degraded outcome from a real ``"low"`` classification (mirror of
        # cmd_diff W607-BP severity_classify pattern).
        _bt_score_probe = _run_check_bt(
            "score_classify",
            _attest_risk_level,
            risk,
            warnings_out=_attest_warnings_out,
            default=None,
        )
        # When the BT probe raised (None floor), mark classification unknown.
        # Clean path -> classification is "classified". This sentinel rides
        # the summary block below.
        _score_classification_state = "unknown" if risk is None or _bt_score_probe is None else "classified"
        # When the W607-BT probe returned a clean tier we reuse it. When it
        # raised (None floor), do NOT re-call ``_attest_risk_level`` -- the
        # same call would re-raise (W978 first-hypothesis check: don't
        # re-trip the same boundary that just raised). Safe-floor to "low"
        # directly, since the W641-followup-D unknown-status bucket couldn't
        # be populated by the helper on a raise anyway.
        _attest_domain_level = _bt_score_probe if _bt_score_probe is not None else "low"
        # W607-BT -- severity_normalize boundary. Wraps the canonical W631
        # ``normalize_risk_level`` + ``risk_rank`` projections so a future
        # signature change / closed-enum vocabulary drift surfaces a marker
        # rather than crashing the envelope. CRITICAL-PATH instrumentation:
        # this is the only edit-loop command where the projection
        # legitimately reaches ``critical`` (the composite-risk score
        # >75/100 tier). Floors to ``"low"`` / rank ``1`` so downstream
        # comparators stay non-null.
        risk_level_canonical = _run_check_bt(
            "severity_normalize",
            lambda level: normalize_risk_level(level) or "low",
            _attest_domain_level,
            default="low",
        )
        risk_rank_int = _run_check_bt(
            "severity_normalize",
            risk_rank,
            risk_level_canonical,
            default=1,
        )

        # W607-BT -- compute_verdict boundary. Wraps the canonical
        # ``_make_verdict_str`` build so a future format-spec regression on
        # the components (e.g. non-string risk_level_canonical from a
        # vocabulary refactor) surfaces a marker rather than crashing the
        # envelope. Floor must NOT re-format ``risk_level_canonical`` --
        # the same value that tripped the closure (e.g. a __format__-
        # raising sentinel under test) would re-raise inside the default
        # f-string. Use a literal "low" floor instead (LAW 6 still holds:
        # the line works standalone; the W631 floor is "low"). Mirror of
        # cmd_diff W607-BP compute_verdict discipline (W978 first-hypothesis
        # check: the canonical floor MUST NOT re-interpolate the same value
        # that raised on the BadLevel sentinel test).
        _attest_verdict_str = _run_check_bt(
            "compute_verdict",
            _make_verdict_str,
            verdict,
            risk,
            risk_level_canonical,
            default="attest completed (risk_level low)",
        )

        summary_block = {
            "verdict": _attest_verdict_str,
            "safe_to_merge": verdict["safe_to_merge"],
            "risk_score": risk["score"] if risk else None,
            "risk_level": risk["level"] if risk else None,
            # W641-followup-D — canonical W631 risk-LEVEL projection +
            # integer rank. The internal ``risk_level`` field above is
            # the domain-specific 4-tier (``LOW``/``MODERATE``/``HIGH``/
            # ``CRITICAL``); ``risk_level_canonical`` is the W631 closed-
            # enum mirror so cross-command floor comparators
            # (``risk_rank(summary.risk_level_canonical) >= 3`` to gate
            # on high-or-worse) work without re-deriving the rank
            # vocabulary at the call site (Pattern-3a).
            "risk_level_canonical": risk_level_canonical,
            "risk_rank": risk_rank_int,
            # W607-BT -- SCORE-CLASSIFY DEGRADATION sentinel. When the
            # ``score_classify`` boundary raises (and the classify result
            # floors to ``None``), surface
            # ``score_classification: "unknown"`` so the agent sees the
            # degraded outcome alongside the canonical floor (``"low"``)
            # rather than mistaking the floor for a real classification.
            # Clean path -> ``"classified"``. Mirror of cmd_diff's
            # ``severity_classification`` / cmd_impact's
            # ``risk_classification`` sentinel.
            "score_classification": _score_classification_state,
            "breaking_changes": _breaking_change_count(breaking),
            "budget_failed": budget.get("failed", 0),
            "affected_tests": None if "affected_tests" in incomplete_checks else tests.get("selected", 0),
            "effects_count": None if "effects" in incomplete_checks else len(effects),
            **({"partial_success": True, "incomplete_checks": incomplete_checks} if incomplete_checks else {}),
        }
        if unresolved:
            _attest_verdict_str += f" ({scope})"
            summary_block.update(
                verdict=_attest_verdict_str,
                resolution="partial",
                resolved_file_count=len(file_map),
                unresolved_file_count=len(unresolved),
                partial_success=True,
            )
        if risk is None or _budget_incomplete(budget):
            summary_block["partial_success"] = True
        if breaking_failure:
            if not risk:
                risk_level_canonical = None
                risk_rank_int = None
            kind = breaking_failure.get("git_error") or breaking_failure["state"]
            _attest_verdict_str += f" (breaking comparison could not run: {kind})"
            summary_block.update(
                verdict=_attest_verdict_str,
                breaking_changes=summary_block["breaking_changes"] or None,
                partial_success=True,
                risk_level_canonical=risk_level_canonical,
                risk_rank=risk_rank_int,
                **breaking_failure,
            )
        elif skipped:
            _attest_verdict_str += f" (breaking comparison skipped {len(skipped)} submodule path(s))"
            summary_block.update(verdict=_attest_verdict_str, partial_success=True)
        _attest_target = commit_range or ("staged" if staged else "uncommitted")
        attest_envelope = _build_attest_envelope_that_preserves_late_markers(
            summary_block=summary_block,
            attestation=attestation,
            evidence=evidence,
            verdict=verdict,
            risk_level_canonical=risk_level_canonical,
            risk_rank_int=risk_rank_int,
            attest_verdict_str=_attest_verdict_str,
            attest_warnings_out=_attest_warnings_out,
            substrate_warnings_out=_w607ad_warnings_out,
            aggregation_warnings_out=_w607bt_warnings_out,
            _run_check_bt=_run_check_bt,
            target=_attest_target,
            root=root,
        )

        # -- Output ----------------------------------------------------

        if output_format == "markdown":
            output = _format_markdown(attestation, evidence, verdict)
            _emit_attestation_output(output, output_file)
            return

        if json_mode or output_format == "json":
            output = to_json(attest_envelope)
            _emit_attestation_output(output, output_file)
            return

        # -- Text output -----------------------------------------------
        _emit_text(
            attestation,
            evidence,
            verdict,
            output_file,
        )


# ---------------------------------------------------------------------------
# Text output helpers
# ---------------------------------------------------------------------------


def _make_verdict_str(verdict, risk, risk_level_canonical: str = "low"):
    """Build a short verdict string.

    LAW 6 (compression forces domain neutrality): the verdict line must
    work without any other envelope field. W641-followup-D augments the
    string with a closed-enum ``(risk_level <canonical>)`` parenthesis
    so a consumer parsing only the verdict string sees the canonical
    W631 risk_level directly. *risk_level_canonical* must already be a
    member of :data:`roam.output.risk.RISK_LEVELS`.
    """
    decision = verdict["safe_to_merge"]
    if decision is None:
        safe = "merge clearance unavailable"
    else:
        safe = "safe to merge" if decision else "NOT safe to merge"
    risk_str = f" (risk: {risk['level']} {risk['score']}/100)" if risk else ""
    return f"{safe}{risk_str} (risk_level {risk_level_canonical})"


def _append_attestation_verdict_section(lines, plan, is_md):
    decision = plan["safe_to_merge"]
    if is_md:
        lines.append("## Roam Attestation")
        lines.append("")
        safe_icon = "[UNKNOWN]" if decision is None else ("[PASS]" if decision else "[FAIL]")
        lines.append(f"**Verdict: {safe_icon}**")
        if plan["conditions"]:
            lines.append("")
            lines.append("Conditions:")
            for c in plan["conditions"]:
                lines.append(f"- {c}")
        if plan["warnings"]:
            lines.append("")
            lines.append("Warnings:")
            for w in plan["warnings"]:
                lines.append(f"- {w}")
        lines.append("")
    else:
        if decision is None:
            safe = "MERGE CLEARANCE UNAVAILABLE"
        else:
            safe = "SAFE TO MERGE" if decision else "NOT SAFE TO MERGE"
        lines.append(f"VERDICT: {safe}")
        if plan["conditions"]:
            lines.append(f"  Conditions: {'; '.join(plan['conditions'])}")
        if plan["warnings"]:
            lines.append(f"  Warnings: {'; '.join(plan['warnings'])}")
        lines.append("")


def _append_attestation_risk_section(lines, plan, is_md):
    risk = plan["risk"]
    if risk:
        if is_md:
            lines.append(f"### Risk: {risk['level']} ({risk['score']}/100)")
            lines.append("")
        else:
            lines.append(f"RISK: {risk['level']} ({risk['score']}/100)")
            lines.append("")


def _append_attestation_blast_section(lines, plan, is_md):
    blast = plan["blast"]
    if is_md:
        lines.append("### Blast Radius")
        lines.append("")
        lines.append("| Metric | Value |")
        lines.append("|--------|-------|")
        lines.append(f"| Changed files | {blast.get('changed_files', 0)} |")
        lines.append(f"| Affected symbols | {blast.get('affected_symbols', 0)} |")
        lines.append(f"| Affected files | {blast.get('affected_files', 0)} |")
        lines.append("")
    else:
        lines.append("BLAST RADIUS:")
        lines.append(f"  Changed files:    {blast.get('changed_files', 0)}")
        lines.append(f"  Affected symbols: {blast.get('affected_symbols', 0)}")
        lines.append(f"  Affected files:   {blast.get('affected_files', 0)}")
        lines.append("")


def _append_attestation_breaking_section(lines, plan, is_md):
    breaking = plan["breaking"]
    if breaking.get("state") or breaking.get("git_error"):
        kind = breaking.get("git_error") or breaking["state"]
        lines.append(f"Breaking comparison could not run: {kind}")
        if detail := breaking.get("git_error_detail"):
            lines.append(detail)
        return
    for entry in plan["breaking_skipped"]:
        lines.append(f"Skipped {entry['file']} (submodule pointer).")
    if plan["has_breaking_changes"]:
        total_bc = breaking["total"]
        if is_md:
            lines.append(f"### Breaking Changes ({total_bc})")
            lines.append("")
            if breaking["removed"]:
                lines.append(f"- {breaking['removed']} removed")
            if breaking["signature_changed"]:
                lines.append(f"- {breaking['signature_changed']} signature changed")
            if breaking["renamed"]:
                lines.append(f"- {breaking['renamed']} renamed")
            lines.append("")
        else:
            lines.append(f"BREAKING CHANGES ({total_bc}):")
            if breaking["removed"]:
                lines.append(f"  {breaking['removed']} removed")
                for r in plan["removed_preview"]:
                    lines.append(f"    {abbrev_kind(r.get('kind', ''))} {r['name']}  {r.get('file', '')}")
            if breaking["signature_changed"]:
                lines.append(f"  {breaking['signature_changed']} signature changed")
            if breaking["renamed"]:
                lines.append(f"  {breaking['renamed']} renamed")
            lines.append("")
    else:
        if is_md:
            lines.append("### Breaking Changes: None")
            lines.append("")
        else:
            lines.append("BREAKING CHANGES: none")
            lines.append("")


def _append_attestation_budget_section(lines, plan, is_md):
    budget = plan["budget"]
    if plan["has_budget"]:
        if is_md:
            lines.append(
                f"### Budget ({budget['passed']} passed, {budget['failed']} failed, {budget['skipped']} skipped)"
            )
            lines.append("")
            for r in plan["budget_rules"]:
                status = r.get("status", "?")
                name = r.get("name", "unnamed")
                lines.append(f"- [{status}] {name}")
            lines.append("")
        else:
            lines.append(f"BUDGET ({budget['passed']} pass, {budget['failed']} fail, {budget['skipped']} skip):")
            for r in plan["budget_rules"]:
                status = r.get("status", "?")
                name = r.get("name", "unnamed")
                detail = ""
                if r.get("delta") is not None:
                    detail = f"  (delta: {r['delta']}, {r.get('budget', '')})"
                lines.append(f"  [{status}] {name}{detail}")
            lines.append("")


def _append_attestation_fitness_section(lines, plan, is_md):
    if not is_md:
        fitness_v = plan["fitness_violations"]
        if fitness_v:
            total = plan.get("fitness_violations_total", len(fitness_v))
            lines.append(f"FITNESS VIOLATIONS ({total}):")
            for v in fitness_v[:10]:
                lines.append(f"  {v.get('rule', '?')}: {v.get('message', '')}")
            if total > len(fitness_v):
                # Say that the artifact carries fewer than it counted, rather
                # than letting a reader infer the list IS the total.
                lines.append(f"  (evidence carries the first {len(fitness_v)} of {total})")
            lines.append("")


def _append_attestation_tests_section(lines, plan, is_md):
    tests = plan["tests"]
    if gaps := tests.get("uninspected_test_paths"):
        lines.append(f"Input scan incomplete for {len(gaps)} test file(s). Run broader checks.")
    if tests.get("partial_success") and not plan["has_tests"]:
        lines.append("### Affected tests unavailable" if is_md else "AFFECTED TESTS UNAVAILABLE")
        lines.append("")
        return
    if plan["has_tests"]:
        changed = tests.get("changed_test", 0)
        changed_label = f"{changed} changed test{'s' if changed != 1 else ''}, " if changed else ""
        if readers := tests.get("file_input"):
            changed_label += f"{readers} file input{'s' if readers != 1 else ''}, "
        if is_md:
            lines.append(f"### Affected Tests ({tests['selected']})")
            lines.append("")
            lines.append(
                f"- {tests.get('direct', 0)} direct, "
                f"{tests.get('transitive', 0)} transitive, "
                f"{changed_label}{tests.get('colocated', 0)} colocated, "
                f"{tests.get('cli_invoke', 0) + tests.get('module_import', 0)} cli/import, "
                f"{tests.get('cli_possible', 0)} possible"
            )
            cmd = plan["test_command"]
            if cmd:
                lines.append(f"- `{cmd}`")
            lines.append("")
        else:
            lines.append(
                f"AFFECTED TESTS ({tests['selected']}: "
                f"{tests.get('direct', 0)} direct, "
                f"{tests.get('transitive', 0)} transitive, "
                f"{changed_label}{tests.get('colocated', 0)} colocated, "
                f"{tests.get('cli_invoke', 0) + tests.get('module_import', 0)} cli/import, "
                f"{tests.get('cli_possible', 0)} possible):"
            )
            cmd = plan["test_command"]
            if cmd:
                lines.append(f"  Run: {cmd}")
            lines.append("")
    else:
        if is_md:
            pass  # markdown omits the tests section when none
        else:
            lines.append("AFFECTED TESTS: none found")
            lines.append("")


def _append_attestation_effects_section(lines, plan, is_md):
    if plan["has_effects"]:
        effect_items = plan["effect_items"]
        limit = 20 if is_md else 15
        if is_md:
            lines.append(f"### Effects ({len(effect_items)} symbols)")
            lines.append("")
            for e, all_eff in effect_items[:limit]:
                lines.append(f"- {e['symbol']}: {', '.join(all_eff)}")
            lines.append("")
        else:
            lines.append(f"EFFECTS ({len(effect_items)} symbols):")
            for e, all_eff in effect_items[:limit]:
                lines.append(f"  {e.get('symbol', '?')}: {', '.join(all_eff)}")
            lines.append("")


def _append_attestation_metadata_section(lines, plan, is_md):
    if is_md:
        lines.append("---")
        lines.append(f"*Generated by roam-code v{plan['tool_version']} at {plan['timestamp']}*")
        if plan["content_hash"]:
            lines.append(f"*Hash: `{plan['content_hash']}`*")
    else:
        lines.append("---")
        lines.append(f"Attested by roam-code v{plan['tool_version']} at {plan['timestamp']}")
        if plan["content_hash"]:
            lines.append(f"Hash: {plan['content_hash']}")
        lines.append(f"Range: {plan['git_range']}")


def _render_attestation_report(plan, fmt):
    """Build attestation report lines for *fmt* (``markdown`` or ``text``).

    Centralizes the evidence-section ordering and content decisions so the
    markdown and text formatters cannot drift. Format-specific branches are
    limited to cosmetic tokens.
    """
    is_md = fmt == "markdown"
    lines = []
    for append_section in (
        _append_attestation_verdict_section,
        _append_attestation_risk_section,
        _append_attestation_blast_section,
        _append_attestation_breaking_section,
        _append_attestation_budget_section,
        _append_attestation_fitness_section,
        _append_attestation_tests_section,
        _append_attestation_effects_section,
        _append_attestation_metadata_section,
    ):
        append_section(lines, plan, is_md)

    return lines


def _emit_text(
    attestation,
    evidence,
    verdict,
    output_file,
):
    """Emit plain text attestation."""
    text = "\n".join(_attestation_report_lines(attestation, evidence, verdict, "text"))

    _emit_attestation_output(text, output_file)
