"""``roam pr-analyze`` — agent-aware PR risk verdict.

Aggregates :command:`roam pr-prep` (diff + critique + pr-risk) with
AI-generated-change heuristics, ``.roam/rules.yml`` enforcement, and a
verdict mapping (INTENTIONAL / SAFE / REVIEW / BLOCK) suitable for
posting as a single GitHub PR comment.

This is the CLI engine behind Roam Agent Review — the v2 subscription
product. The GitHub App calls ``roam pr-analyze --json`` on every PR
open / push and renders the envelope as a sticky PR comment. The same
command runs locally so engineers can dogfood the bot's reasoning
before it posts.

Pipeline
--------
1. **Diff acquisition** — ``--input`` file > stdin (when piped) >
   ``--staged`` > ``COMMIT_RANGE`` argument > unstaged ``git diff``.
2. **Foundation** — invoke ``pr-prep --json`` in-process. Reuses the
   diff + critique + pr-risk aggregation already battle-tested in
   :mod:`roam.commands.cmd_pr_prep`.
3. **AI-likelihood scoring** — six weighted heuristic signals
   (see :func:`_compute_ai_likelihood` for details + weights).
4. **Rules enforcement** — load ``.roam/rules.yml`` (or ``--rules``
   path), match the ``import_from`` pattern against the diff. v1
   handles import bans only; future patterns can extend
   :func:`_check_rules`.
5. **Verdict mapping** — combine the above into INTENTIONAL / SAFE /
   REVIEW / BLOCK with explicit reasons.
6. **Output** — text for humans, JSON for the GitHub App worker.
   ``--gate`` exits 5 (gate failure) when the verdict is BLOCK.

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because cmd_pr_analyze is a recipe-composer (chains preflight +
critique + complexity + churn into a single risk verdict). The composed
subcommands emit their own --sarif when applicable; cmd_pr_analyze rolls
them up into an invocation-scoped PR risk aggregate — not per-location
violations. See action.yml _SUPPORTED_SARIF allowlist + W1175-RESEARCH
Bucket B propagation plan + W1148 audit memo.
"""

from __future__ import annotations

import hashlib
import json as _json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

import click
from click.testing import CliRunner

from roam.capability import roam_capability
from roam.commands.audit_trail_helpers import DEFAULT_AUDIT_TRAIL_PATH
from roam.commands.git_helpers import (
    detect_roam_version,
    git_actor,
    git_head_sha,
    git_origin_url,
    utc_timestamp,
)

# D5 — helpers extracted to roam.commands.pr_analyze.* and re-exported here
# for back-compat. Tests and any out-of-tree consumer that imports private
# symbols from cmd_pr_analyze keeps working unchanged.
from roam.commands.pr_analyze.audit_trail import (
    _emit_audit_trail_record,
    _last_record_hash,  # noqa: F401 — re-export
)
from roam.commands.pr_analyze.cache import (
    CACHE_VERSION,  # noqa: F401 — re-export
    DEFAULT_CACHE_DIR,
    _cache_key,
    _cache_path,
    _CacheKeyInputs,
    _load_cache,
    _save_cache,
)
from roam.commands.resolve import ensure_index
from roam.db.connection import find_project_root, index_cache_identity
from roam.db.freshness import (
    IndexCompositeRunner,
    StaleQueryIndexError,
    can_reuse_index_result,
    check_query_index_policy,
    project_index_freshness,
    strongest_index_metadata,
    valid_index_freshness_metadata,
)
from roam.exit_codes import EXIT_ERROR
from roam.observability import log_swallowed
from roam.output.errors import mark_index_stale_refusal
from roam.output.formatter import (
    ENVELOPE_SCHEMA_VERSION,
    echo_text_warnings,
    json_envelope,
    stamp_query_index_freshness,
    to_json,
)
from roam.output.risk import normalize_risk_level, risk_rank
from roam.runs.helpers import auto_log

EXIT_GATE_BLOCK = 5  # mirrors EXIT_GATE_FAILURE used by cmd_rules / cmd_critique
DEFAULT_BASELINE_PATH = Path(".roam") / "last-pr-analysis.json"

# Backward-compatible aliases — kept so any out-of-tree consumer of the
# private helpers (tests, ad-hoc scripts) continues to import successfully.
_git_actor = git_actor
_git_origin_short = git_origin_url
_git_head_sha = git_head_sha
_detect_roam_version = detect_roam_version


# --- Baseline / drift detection ---------------------------------------------


def _load_baseline(path: Path) -> dict | None:
    """Load a previously-saved pr-analyze envelope; return None on any failure."""
    if not path.exists():
        return None
    try:
        return _json.loads(path.read_text(encoding="utf-8"))
    except (OSError, _json.JSONDecodeError):
        return None


def _save_baseline(path: Path, bundle: dict) -> None:
    """Write the current envelope to disk for later drift comparison.

    Stamps ``_meta.timestamp`` (UTC) at save time so consumers — drift
    detection + ``pr-comment-render --from-baseline`` age line — can
    compute baseline age without needing the original CLI envelope.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    out = dict(bundle)
    meta = dict(out.get("_meta") or {})
    meta["timestamp"] = utc_timestamp()
    out["_meta"] = meta
    path.write_text(_json.dumps(out, indent=2), encoding="utf-8")


def _risk_text(summary: dict) -> str:
    score = summary.get("pr_risk_score", summary.get("blast_radius"))
    return f"{score}/100" if score is not None else "unavailable"


def _compute_drift(current: dict, baseline: dict | None) -> dict | None:
    """Compute deltas between current envelope and baseline envelope.

    Returns ``None`` if no baseline. Otherwise emits:
      * ``blast_radius_delta`` (current - baseline)
      * ``ai_likelihood_delta``
      * ``new_violations`` — rule violations present now but not before
      * ``resolved_violations`` — present in baseline but not now
      * ``regression`` — any axis got worse (positive deltas)
      * ``improvement`` — every axis got better
    """
    if not baseline:
        return None

    cur_summary = current.get("summary") or {}
    base_summary = baseline.get("summary") or {}

    def _pair(key: str) -> tuple[int, int]:
        return int(cur_summary.get(key) or 0), int(base_summary.get(key) or 0)

    # Legacy envelopes stored the composite under blast_radius. A missing
    # measurement cannot establish improvement or regression in that score.
    def risk_value(summary):
        return summary.get("pr_risk_score", summary.get("blast_radius"))

    blast_now, blast_before = risk_value(cur_summary), risk_value(base_summary)
    ai_now, ai_before = _pair("ai_likelihood")

    cur_violations = current.get("rule_violations") or []
    base_violations = baseline.get("rule_violations") or []

    def _vkey(v: dict) -> tuple[str, str, str]:
        return (v.get("rule_id", ""), v.get("file", ""), v.get("matched_target", v.get("matched_import", "")))

    cur_keys = {_vkey(v) for v in cur_violations}
    base_keys = {_vkey(v) for v in base_violations}
    new_keys = cur_keys - base_keys
    resolved_keys = base_keys - cur_keys

    new_violations = [v for v in cur_violations if _vkey(v) in new_keys]
    resolved_violations = [v for v in base_violations if _vkey(v) in resolved_keys]

    blast_delta = int(blast_now) - int(blast_before) if blast_now is not None and blast_before is not None else None
    ai_delta = ai_now - ai_before
    new_count = len(new_violations)
    resolved_count = len(resolved_violations)

    regression = (blast_delta is not None and blast_delta > 0) or ai_delta > 0 or new_count > 0
    improvement = blast_delta is not None and (
        (blast_delta < 0 and ai_delta <= 0 and new_count == 0 and resolved_count > 0)
        or (blast_delta <= 0 and ai_delta < 0 and new_count == 0)
    )

    # B6 (C.1.ll) — per-rule drift breakdown.
    # Distinguish "new rule was added" from "existing rule's violation count
    # changed". Lets the renderer show a richer story than a single delta.
    cur_rule_ids = {v.get("rule_id", "") for v in cur_violations}
    base_rule_ids = {v.get("rule_id", "") for v in base_violations}
    rules_first_seen = sorted(cur_rule_ids - base_rule_ids)
    rules_resolved_entirely = sorted(base_rule_ids - cur_rule_ids)
    common_rules = cur_rule_ids & base_rule_ids

    def _count_by_rule(violations: list[dict]) -> dict[str, int]:
        return dict(Counter(v.get("rule_id", "") for v in violations))

    cur_counts = _count_by_rule(cur_violations)
    base_counts = _count_by_rule(base_violations)
    rule_count_changes = []
    for rid in sorted(common_rules):
        delta = cur_counts.get(rid, 0) - base_counts.get(rid, 0)
        if delta != 0:
            rule_count_changes.append(
                {
                    "rule_id": rid,
                    "before": base_counts.get(rid, 0),
                    "after": cur_counts.get(rid, 0),
                    "delta": delta,
                }
            )

    return {
        "baseline_timestamp": (baseline.get("_meta") or {}).get("timestamp"),
        "blast_radius_delta": blast_delta,
        "ai_likelihood_delta": ai_delta,
        "new_violations": new_violations,
        "resolved_violations": resolved_violations,
        "new_violation_count": new_count,
        "resolved_violation_count": resolved_count,
        "regression": regression,
        "improvement": improvement,
        "verdict_changed": cur_summary.get("verdict") != base_summary.get("verdict"),
        "previous_verdict": base_summary.get("verdict"),
        # B6 — per-rule breakdown
        "rules_first_seen": rules_first_seen,
        "rules_resolved_entirely": rules_resolved_entirely,
        "rule_count_changes": rule_count_changes,
    }


def _capture_suggest_reviewers(file_paths: list[str], top: int) -> dict:
    """Invoke ``suggest-reviewers`` on the diff's touched files.

    Returns ``{"error": ..., "exit_code": N}`` on failure so the
    pr-analyze envelope still emits even if reviewer scoring is broken
    (e.g. shallow git history, no CODEOWNERS, or no commit author data).
    """
    if not file_paths:
        return {"summary": {"verdict": "no files in diff"}}
    from roam.cli import cli
    from roam.git_utils import advisory_history_depth

    runner = IndexCompositeRunner()
    args = ["--json", "suggest-reviewers", "--top", str(top), *file_paths]
    with advisory_history_depth():
        result = runner.invoke(cli, args)
    try:
        return _json.loads(result.output)
    except Exception as exc:  # noqa: BLE001 — defensive
        return {
            "error": f"suggest-reviewers failed: {exc}",
            "exit_code": result.exit_code,
            "summary": {"verdict": "reviewer scoring failed"},
        }


_EXTERNAL_DIFF_SOURCES = frozenset({"diff_from_pr", "input_file", "stdin"})


def _diff_source_is_external(source_out: list[str]) -> bool:
    """True when ``_acquire_diff`` (via *source_out*) pulled the diff from a
    source pr-prep's OWN git plumbing cannot reproduce (H3 fix).

    ``diff_from_pr`` / ``input_file`` / ``stdin`` may describe a change that
    doesn't correspond to any resolvable ref in THIS working tree at all
    (a PR fetched from another ref, a patch piped in from elsewhere, or a
    diff for a commit other than HEAD). ``staged`` / ``commit_range`` /
    ``unstaged`` are all git-resolvable in this tree, so pr-prep's own
    git-native recompute reproduces them byte-for-byte and does not need to
    go through the external-diff (temp-file ``--input``) path.

    Reads the source ``_acquire_diff`` itself recorded rather than
    re-deriving it heuristically (e.g. via ``sys.stdin.isatty()``), which is
    an unreliable proxy under CliRunner/pytest — stdin is a non-tty stream
    there regardless of whether anything was actually piped in, so a
    heuristic re-check would misclassify the plain no-flags default
    invocation (real git working-tree diff) as "external" and wrongly
    disable the real pr-risk score for it.
    """
    return bool(source_out) and source_out[0] in _EXTERNAL_DIFF_SOURCES


def _capture_pr_prep(
    commit_range: str | None,
    high_callers: int,
    *,
    staged: bool = False,
    diff_text: str | None = None,
    diff_is_external: bool = False,
) -> dict:
    """Run ``pr-prep`` in-process and return its parsed JSON envelope.

    Mirrors :func:`roam.commands.cmd_pr_prep._capture_json_subcommand` —
    the same CliRunner-based pattern used by ``cmd_audit`` and ``cmd_pr_prep``
    themselves. Failures are inlined into the returned dict so callers
    can degrade gracefully.

    H3 fix: pr-prep recomputes its own diff from git (commit_range / staged /
    unstaged) — it has no way to see a diff acquired out-of-band (``--input``
    file, piped stdin, or ``--diff-from-pr``). Forwarding only ``commit_range``
    meant every one of those acquisition paths silently fell back to
    analyzing the (possibly clean, possibly irrelevantly-dirty) working tree
    instead of the diff pr-analyze itself was scoring — floors ``pr_risk_score``
    /``high_severity_findings`` to whatever the tree happens to contain.
    When *diff_is_external* is set, the already-acquired *diff_text* is
    persisted to a temp file and threaded through via ``pr-prep --input`` so
    pr-prep's critique step scores the SAME change.
    """
    from roam.cli import cli

    runner = IndexCompositeRunner()
    args = ["--json", "pr-prep"]
    tmp_path: str | None = None
    try:
        # An explicitly empty patch still owns the scope of this review.
        if diff_is_external:
            fd, tmp_path = tempfile.mkstemp(suffix=".diff", prefix="roam-pr-prep-")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(diff_text or "")
            args.extend(["--input", tmp_path])
        elif staged:
            args.append("--staged")
        elif commit_range:
            args.append(commit_range)
        args.extend(["--high-callers", str(high_callers)])

        result = runner.invoke(cli, args)
        try:
            return _json.loads(result.output)
        except Exception as exc:  # noqa: BLE001 — defensive: pr-prep failure shouldn't crash pr-analyze
            return {
                "error": f"pr-prep failed to produce JSON: {exc}",
                "exit_code": result.exit_code,
                "summary": {"verdict": "pr-prep error"},
            }
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError as exc:
                log_swallowed("pr_analyze.capture_pr_prep.unlink_tmp", exc)


_GITHUB_PR_URL_RE = re.compile(r"https?://github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)/pull/(?P<num>\d+)")


def _fetch_diff_from_pr_url(url: str, error_out: list[str] | None = None) -> str:
    """Fetch a GitHub PR diff via ``gh pr diff`` (delegates auth to gh CLI).

    Returns empty string on any failure.  When *error_out* is provided it
    receives the error code (``"url_invalid"`` / ``"fetch_failed"``) so the
    caller can surface the failure rather than silently treating it as a clean
    working tree.  W805-MM fix: distinguishes explicit fetch failure from a
    legitimately-empty diff.
    """
    m = _GITHUB_PR_URL_RE.search(url)
    if not m:
        if error_out is not None:
            error_out.append("url_invalid")
        return ""
    repo = f"{m.group('owner')}/{m.group('repo')}"
    pr_num = m.group("num")
    try:
        proc = subprocess.run(
            ["gh", "pr", "diff", pr_num, "--repo", repo],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0:
            return proc.stdout
        if error_out is not None:
            error_out.append("fetch_failed")
    except (OSError, subprocess.SubprocessError) as _exc:
        # A gh failure silently yields an empty diff — surface lineage so
        # an empty PR analysis has a discoverable cause.
        from roam.observability import log_swallowed

        log_swallowed("cmd_pr_analyze:fetch_diff_from_pr_url", _exc)
        if error_out is not None:
            error_out.append("fetch_failed")
    return ""


def _acquire_diff(
    input_file: str | None,
    commit_range: str | None,
    staged: bool,
    diff_from_pr: str | None = None,
    source_out: list[str] | None = None,
    error_out: list[str] | None = None,
) -> str:
    """Return the diff text from the highest-priority available source.

    Order: ``--diff-from-pr URL`` > ``--input`` file > stdin (when piped, not
    a tty) > ``--staged`` git diff > ``COMMIT_RANGE`` git diff > unstaged
    ``git diff``. Returns empty string on any acquisition failure; downstream
    signals handle that as the trivial-diff case.

    *source_out*, when given a list, gets the resolved source name appended
    (``"diff_from_pr"`` / ``"input_file"`` / ``"stdin"`` / ``"staged"`` /
    ``"commit_range"`` / ``"unstaged"``). Optional and back-compat-safe (no
    existing caller passes it) — added so H3's fix (threading the acquired
    diff into pr-prep) can tell "acquired from a source pr-prep's own git
    plumbing can reproduce" apart from "acquired out-of-band" WITHOUT
    re-deriving the answer from ``sys.stdin.isatty()`` a second time, which
    is an unreliable proxy under CliRunner/pytest (stdin is a non-tty stream
    there regardless of whether anything was actually piped in).

    *error_out*, when given a list, receives the error code from
    ``_fetch_diff_from_pr_url`` on failure (``"url_invalid"`` /
    ``"fetch_failed"``).  W805-MM: allows the caller to distinguish a silent
    fetch failure from a legitimately-clean working tree.
    """

    def _mark(source: str) -> None:
        if source_out is not None:
            source_out.append(source)

    if diff_from_pr:
        _mark("diff_from_pr")
        return _fetch_diff_from_pr_url(diff_from_pr, error_out=error_out)
    if input_file:
        try:
            text = Path(input_file).read_text(encoding="utf-8")
        except OSError:
            if error_out is not None:
                error_out.append("diff_failed")
            return ""
        _mark("input_file")
        return text

    # stdin if we're being piped to (not a tty)
    if not sys.stdin.isatty():
        try:
            data = sys.stdin.read()
            if data:
                _mark("stdin")
                return data
        except Exception as _exc:  # noqa: BLE001 — defensive
            # A stdin read failure silently yields an empty diff — surface
            # lineage so an empty PR analysis has a discoverable cause.
            from roam.observability import log_swallowed

            log_swallowed("cmd_pr_analyze:acquire_diff:stdin", _exc)
            if error_out is not None:
                error_out.append("diff_failed")
            return ""

    git_args = ["git", "diff"]
    if staged:
        git_args.append("--cached")
    elif commit_range:
        git_args.extend(["--end-of-options", commit_range])
    _mark("staged" if staged else ("commit_range" if commit_range else "unstaged"))

    try:
        proc = subprocess.run(
            git_args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout
    except (OSError, subprocess.SubprocessError) as _exc:
        # A git-diff failure silently yields an empty diff — surface
        # lineage so an empty PR analysis has a discoverable cause.
        from roam.observability import log_swallowed

        log_swallowed("cmd_pr_analyze:acquire_diff:git_diff", _exc)
    if error_out is not None:
        error_out.append("diff_failed")
    return ""


# ------------------------------------------------------- AI-likelihood scoring ---

# Patterns suggestive of AI-generated function naming.
_GENERIC_FN_NAME_RE = re.compile(
    r"\b(?:def|function|func)\s+(handle|process|manage|do|run|execute|"
    r"perform|create|update|delete|build|make|fetch)_\w+\s*\(",
    re.IGNORECASE,
)

_COMMENT_LINE_RE = re.compile(r"^(\s*)(#|//|\*\s|/\*|--\s)")
# Re-imported above from roam.commands.pr_analyze.rules — single source of
# truth for the import regex shapes shared between rule matching and the
# AI-scoring orphan-imports signal.
from roam.commands.pr_analyze.rules import _JS_IMPORT_RE, _PYTHON_IMPORT_RE  # noqa: E402

_FN_DEF_RE = re.compile(
    r"^\s*(?:def\s+\w+|function\s+\w+|func\s+\w+|"
    r"public\s+\w+\s+\w+\s*\(|private\s+\w+\s+\w+\s*\()"
)
_TEST_PATH_HINTS = ("/test", "/__tests__/", ".test.", ".spec.", "_test.py", "test_")

# v2 signal patterns (added 2026-05-06):
#
# Placeholder/stub markers — LLMs love generating "TODO: implement" stubs.
# Slightly opinionated: also includes "raise NotImplementedError" + "pass  #" as
# common stub patterns.
_PLACEHOLDER_RE = re.compile(
    r"\b(TODO|FIXME|XXX|HACK|PLACEHOLDER|TBD)\b|"
    r"\braise\s+NotImplementedError|"
    r"\bpass\s*(#|$)|"
    r"throw\s+new\s+Error\(['\"](?:not\s+implemented|todo)['\"]",
    re.IGNORECASE,
)

# LLM-comment fingerprints — phrasings AI assistants over-use that humans rarely write.
# Built from the patterns identified in CodeSlick's 105-pattern hallucination
# catalog (https://codeslick.dev/learn/ai-code-detection) and DEV.to's 164-signal
# guide (2026). False positives are real (humans do say these things), but the
# DENSITY is the signal — a single occurrence shouldn't trip the score.
_LLM_PHRASE_RE = re.compile(
    r"#\s*(this|note|here we|in this|the following|we use|we can use|"
    r"as you can see|importantly|keep in mind|please note)\b|"
    r"//\s*(this|note|here we|in this|the following|we use|we can use|"
    r"as you can see|importantly|keep in mind|please note)\b|"
    r"#\s*helper\s+function|"
    r"#\s*main\s+entry\s*point|"
    r"//\s*helper\s+function|"
    r"//\s*main\s+entry\s*point",
    re.IGNORECASE,
)

# Suspicious imports — heuristics for LLM hallucination patterns:
# - Numbered modules (foo1, foo_v2 — unusual in human-written code)
# - Suspiciously generic helper modules (utils.helper, helpers.common)
# - typing.* over-imports (LLMs over-import everything from typing)
# Conservative — these are common in some real codebases too.
_SUSPICIOUS_IMPORT_RE = re.compile(
    r"""\b(?:from|import)\s+['"]?(\w+_v\d+|\w+\d+)\b|"""
    r"""\b(?:from|import)\s+['"]?(?:helpers?\.helpers?|utils?\.utils?|common\.common)\b|"""
    r"""\bfrom\s+typing\s+import\s+(?:[A-Z]\w*,\s*){4,}""",  # 5+ typing imports on one line
    re.IGNORECASE,
)

# Default weights — applied when language can't be inferred. Tuned against
# a mixed-language synthetic corpus.
#
# v2 (2026-05-06): three new signals added — placeholder_density,
# llm_phrase_density, suspicious_imports. Existing weights rebalanced
# proportionally so all new diffs still produce a 0-100 composite.
_DEFAULT_WEIGHTS = {
    "add_remove_ratio": 0.08,
    "comment_density": 0.15,
    "test_coverage": 0.12,
    "function_size": 0.10,
    "generic_naming": 0.15,
    "orphan_imports": 0.15,
    # NEW signals (v2 — see CodeSlick / DEV.to AI-detection research, 2026):
    "placeholder_density": 0.10,  # stub-marker comments added by generated code
    "llm_phrase_density": 0.10,  # "We can use this approach because..." style comments
    "suspicious_imports": 0.05,  # imports that look like LLM hallucinations (numbered modules, etc.)
}

# Per-language weight overrides. Values must sum to 1.0. Each language
# emphasises the signals that historically have the highest information
# content for AI-shaped diffs in that language.
#
# v2 (2026-05-06): all language weight maps include the 3 new signals.
# Per-language tuning leans on placeholder_density for languages where
# LLM stubs are most visible (Python, JS), llm_phrase_density for
# languages where AI comments stand out (Python, Java).
_LANG_WEIGHT_OVERRIDES = {
    # Python: AI explains itself heavily; comment density + generic naming dominate.
    "python": {
        "add_remove_ratio": 0.08,
        "comment_density": 0.20,
        "test_coverage": 0.15,
        "function_size": 0.05,
        "generic_naming": 0.15,
        "orphan_imports": 0.10,
        "placeholder_density": 0.10,
        "llm_phrase_density": 0.12,
        "suspicious_imports": 0.05,
    },
    # TypeScript / JavaScript: AI auto-imports a lot; orphan imports are the strongest tell.
    "typescript": {
        "add_remove_ratio": 0.08,
        "comment_density": 0.07,
        "test_coverage": 0.15,
        "function_size": 0.10,
        "generic_naming": 0.10,
        "orphan_imports": 0.25,
        "placeholder_density": 0.12,
        "llm_phrase_density": 0.08,
        "suspicious_imports": 0.05,
    },
    "javascript": {
        "add_remove_ratio": 0.08,
        "comment_density": 0.07,
        "test_coverage": 0.15,
        "function_size": 0.10,
        "generic_naming": 0.10,
        "orphan_imports": 0.25,
        "placeholder_density": 0.12,
        "llm_phrase_density": 0.08,
        "suspicious_imports": 0.05,
    },
    # Go: idiomatic Go = small focused funcs, godoc is terse.
    "go": {
        "add_remove_ratio": 0.12,
        "comment_density": 0.08,
        "test_coverage": 0.15,
        "function_size": 0.20,
        "generic_naming": 0.15,
        "orphan_imports": 0.10,
        "placeholder_density": 0.08,
        "llm_phrase_density": 0.07,
        "suspicious_imports": 0.05,
    },
    # Rust: rustdoc encourages doc comments — comment_density is unreliable.
    "rust": {
        "add_remove_ratio": 0.15,
        "comment_density": 0.03,
        "test_coverage": 0.10,
        "function_size": 0.15,
        "generic_naming": 0.15,
        "orphan_imports": 0.15,
        "placeholder_density": 0.10,
        "llm_phrase_density": 0.12,
        "suspicious_imports": 0.05,
    },
    # Java / Kotlin: similar to Python, but generic naming is more pervasive.
    "java": {
        "add_remove_ratio": 0.08,
        "comment_density": 0.15,
        "test_coverage": 0.15,
        "function_size": 0.05,
        "generic_naming": 0.20,
        "orphan_imports": 0.10,
        "placeholder_density": 0.10,
        "llm_phrase_density": 0.12,
        "suspicious_imports": 0.05,
    },
    "kotlin": {
        "add_remove_ratio": 0.08,
        "comment_density": 0.15,
        "test_coverage": 0.15,
        "function_size": 0.05,
        "generic_naming": 0.20,
        "orphan_imports": 0.10,
        "placeholder_density": 0.10,
        "llm_phrase_density": 0.12,
        "suspicious_imports": 0.05,
    },
}

_LANG_BY_EXT = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".vue": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".scala": "java",  # close enough for weight purposes
    ".rb": "python",  # comment-heavy convention; closer to Python weights
    ".php": "javascript",  # closer to JS in import density patterns
}


def _detect_primary_language(file_paths: list[str]) -> str | None:
    """Return the most-touched recognised language across the diff's files."""
    if not file_paths:
        return None
    counts: Counter[str] = Counter()
    for p in file_paths:
        low = p.lower()
        for ext, lang in _LANG_BY_EXT.items():
            if low.endswith(ext):
                counts[lang] += 1
                break
    if not counts:
        return None
    return max(counts.items(), key=lambda kv: kv[1])[0]


def _parse_diff_into_buckets(diff_text: str) -> tuple[list[str], list[str], list[str]]:
    """Walk a unified diff. Return ``(added_lines, removed_lines, file_paths)``.

    Plain helper extracted so each of the 9 signal computations can take the
    pre-bucketed lists without re-parsing.
    """
    added_lines: list[str] = []
    removed_lines: list[str] = []
    file_paths: list[str] = []
    cur_file: str | None = None
    in_hunk = False

    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            path = line[4:].strip()
            if path.startswith("b/"):
                path = path[2:]
            if path != "/dev/null":
                cur_file = path
                file_paths.append(path)
            else:
                cur_file = None
            in_hunk = False
            continue
        if line.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk or cur_file is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added_lines.append(line[1:])
        elif line.startswith("-") and not line.startswith("---"):
            removed_lines.append(line[1:])
    return added_lines, removed_lines, file_paths


def _bucket_score(value: float, thresholds: list[tuple[float, int]], default: int) -> int:
    """Map ``value`` to a 0-100 score using ``[(threshold, score), ...]`` in descending order.

    First threshold the value exceeds wins. Eliminates the if/elif chains
    that drove _compute_ai_likelihood's cognitive complexity to 110.
    """
    for threshold, score in thresholds:
        if value > threshold:
            return score
    return default


def _signal_add_remove_ratio(added: int, removed: int) -> tuple[int, float]:
    """Returns ``(score, ratio)`` for the add/remove-balance signal."""
    ratio = added / max(removed, 1)
    score = _bucket_score(ratio, [(10, 90), (5, 60), (3, 40)], default=20)
    return score, ratio


def _signal_comment_density(added_lines: list[str]) -> tuple[int, float, int, int]:
    """Returns ``(score, ratio, comment_count, non_blank_count)``."""
    comment_count = sum(1 for line in added_lines if _COMMENT_LINE_RE.match(line))
    non_blank = max(sum(1 for line in added_lines if line.strip()), 1)
    ratio = comment_count / non_blank
    score = _bucket_score(ratio, [(0.4, 85), (0.25, 60), (0.15, 35)], default=15)
    return score, ratio, comment_count, non_blank


def _signal_test_coverage(file_paths: list[str]) -> tuple[int, float, int]:
    """Returns ``(score, ratio, test_file_count)``."""
    test_files = sum(1 for p in file_paths if any(t in p.lower() for t in _TEST_PATH_HINTS))
    non_test = max(len(file_paths) - test_files, 1)
    ratio = test_files / non_test
    # Inverted thresholds: low coverage = high AI-likelihood.
    if ratio < 0.1:
        score = 75
    elif ratio < 0.3:
        score = 45
    elif ratio < 0.5:
        score = 25
    else:
        score = 10
    return score, ratio, test_files


def _signal_function_size(added_lines: list[str]) -> tuple[int, list[int]]:
    """Returns ``(score, fn_start_indices)``."""
    fn_starts = [i for i, line in enumerate(added_lines) if _FN_DEF_RE.match(line)]
    if len(fn_starts) < 2:
        return 0, fn_starts
    sizes = [fn_starts[i + 1] - fn_starts[i] for i in range(len(fn_starts) - 1)]
    avg = sum(sizes) / len(sizes) if sizes else 0
    if avg < 4 or avg > 80:
        score = 60
    elif avg < 8 or avg > 50:
        score = 35
    else:
        score = 15
    return score, fn_starts


def _signal_generic_naming(added_lines: list[str], fn_count: int) -> tuple[int, int]:
    """Returns ``(score, generic_count)``."""
    generic_count = sum(1 for line in added_lines if _GENERIC_FN_NAME_RE.search(line))
    ratio = generic_count / max(fn_count, 1)
    score = _bucket_score(ratio, [(0.5, 80), (0.25, 50), (0.1, 25)], default=10)
    return score, generic_count


def _split_imports_from_body(added_lines: list[str]) -> tuple[list[str], list[str]]:
    """Partition added lines into (imports, other)."""
    imports: list[str] = []
    other: list[str] = []
    for line in added_lines:
        if _PYTHON_IMPORT_RE.match(line) or _JS_IMPORT_RE.search(line):
            imports.append(line)
        else:
            other.append(line)
    return imports, other


def _import_target(line: str) -> str:
    """Extract the imported module/symbol name from one import line."""
    py_match = _PYTHON_IMPORT_RE.match(line)
    js_match = _JS_IMPORT_RE.search(line)
    if py_match:
        return (py_match.group(1) or py_match.group(2) or "").strip()
    if js_match:
        return js_match.group(1).strip()
    return ""


def _signal_orphan_imports(import_lines: list[str], other_added: list[str]) -> tuple[int, int]:
    """Returns ``(score, orphan_count)``."""
    if not (import_lines and other_added):
        return 0, 0
    body = "\n".join(other_added)
    orphan_count = 0
    for imp in import_lines:
        target = _import_target(imp)
        if not target:
            continue
        name = target.split(".")[-1].split("/")[-1].strip("\"'")
        if name and name not in body:
            orphan_count += 1
    ratio = orphan_count / len(import_lines)
    score = _bucket_score(ratio, [(0.4, 75), (0.2, 45)], default=15)
    return score, orphan_count


def _signal_placeholder_density(added_lines: list[str], non_blank: int) -> tuple[int, int, float]:
    """Returns ``(score, count, ratio)``."""
    count = sum(1 for line in added_lines if _PLACEHOLDER_RE.search(line))
    ratio = count / non_blank if non_blank > 0 else 0.0
    if ratio > 0.10:
        score = 85
    elif ratio > 0.05:
        score = 60
    elif ratio > 0.02:
        score = 35
    elif count > 0:
        score = 15
    else:
        score = 0
    return score, count, ratio


def _signal_llm_phrase_density(added_lines: list[str], comment_count: int) -> tuple[int, int, float]:
    """Returns ``(score, count, ratio)``."""
    count = sum(1 for line in added_lines if _LLM_PHRASE_RE.search(line))
    ratio = count / comment_count if comment_count > 0 else 0.0
    if ratio > 0.5:
        score = 85
    elif ratio > 0.3:
        score = 60
    elif ratio > 0.15:
        score = 35
    elif count >= 2:
        score = 20
    else:
        score = 0
    return score, count, ratio


def _signal_suspicious_imports(import_lines: list[str]) -> tuple[int, int, float]:
    """Returns ``(score, count, ratio)``."""
    count = sum(1 for line in import_lines if _SUSPICIOUS_IMPORT_RE.search(line))
    ratio = count / len(import_lines) if import_lines else 0.0
    if ratio > 0.4:
        score = 80
    elif ratio > 0.2:
        score = 50
    elif count >= 1:
        score = 25
    else:
        score = 0
    return score, count, ratio


def _compute_ai_likelihood(diff_text: str, language_override: str | None = None) -> dict:
    """Heuristic 0-100 score that a diff was AI-generated.

    Nine signals, each scored 0-100 then weighted into a composite. Weights
    are **language-aware** — Python emphasises comment density, TypeScript
    emphasises orphan imports, Go emphasises function-size variance, etc.
    The primary language is detected from file extensions or supplied via
    ``language_override``.

    Signals (per-signal computation lives in dedicated helpers below):

    1. **add/remove ratio** — refactors balance; AI rewrites add-heavy.
    2. **comment-to-code ratio** — AI explains itself; humans rarely do.
    3. **test-coverage ratio** — AI often skips tests for new behavior.
    4. **function-size variance** — extremes (tiny stubs or god-functions) are agent fingerprints.
    5. **generic-naming density** — ``handle_*``/``process_*``/``manage_*``.
    6. **orphan-import density** — imports added with no matching usage in the diff body.
    7. **placeholder density** — TODO/FIXME/NotImplementedError stubs.
    8. **LLM-phrase density** — "we use this approach because…" comment-style fingerprints.
    9. **suspicious imports** — numbered modules / mass typing imports / helper.helper.

    Returns a dict with the composite score, per-signal breakdown, weights,
    and raw metrics so the GitHub App comment can show *why* the score
    landed where it did. Empty / trivial diffs return ``score=0``.
    """
    if not diff_text or not diff_text.strip():
        return {"score": 0, "signals": {}, "weights": {}, "raw_metrics": {}, "reason": "empty diff"}

    added_lines, removed_lines, file_paths = _parse_diff_into_buckets(diff_text)
    if not added_lines and not removed_lines:
        return {"score": 0, "signals": {}, "weights": {}, "raw_metrics": {}, "reason": "no hunks"}

    sig_ratio, add_remove_ratio = _signal_add_remove_ratio(len(added_lines), len(removed_lines))
    sig_comment, comment_ratio, added_comments, added_non_blank = _signal_comment_density(added_lines)
    sig_tests, test_coverage_ratio, test_files = _signal_test_coverage(file_paths)
    sig_size, fn_starts = _signal_function_size(added_lines)
    sig_naming, generic_count = _signal_generic_naming(added_lines, len(fn_starts))
    import_lines, other_added = _split_imports_from_body(added_lines)
    sig_imports, orphan_imports = _signal_orphan_imports(import_lines, other_added)
    sig_placeholder, placeholder_count, placeholder_ratio = _signal_placeholder_density(added_lines, added_non_blank)
    sig_llm_phrase, llm_phrase_count, llm_phrase_ratio = _signal_llm_phrase_density(added_lines, added_comments)
    sig_suspicious, suspicious_import_count, suspicious_ratio = _signal_suspicious_imports(import_lines)

    primary_language = (language_override or _detect_primary_language(file_paths) or "").lower() or None
    weights = _LANG_WEIGHT_OVERRIDES.get(primary_language, _DEFAULT_WEIGHTS)

    signals = {
        "add_remove_ratio": sig_ratio,
        "comment_density": sig_comment,
        "test_coverage": sig_tests,
        "function_size": sig_size,
        "generic_naming": sig_naming,
        "orphan_imports": sig_imports,
        "placeholder_density": sig_placeholder,
        "llm_phrase_density": sig_llm_phrase,
        "suspicious_imports": sig_suspicious,
    }
    # Defensive: any new language weight map missing a signal falls back to 0 weight.
    score = sum(signals[k] * weights.get(k, 0) for k in signals)

    return {
        "score": round(score),
        "signals": signals,
        "weights": weights,
        "primary_language": primary_language or "unknown",
        "raw_metrics": {
            "added_lines": len(added_lines),
            "removed_lines": len(removed_lines),
            "files_touched": len(file_paths),
            "test_files": test_files,
            "comment_ratio": round(comment_ratio, 3),
            "add_remove_ratio": round(add_remove_ratio, 2),
            "new_functions": len(fn_starts),
            "generic_function_names": generic_count,
            "orphan_imports": orphan_imports,
            "test_coverage_ratio": round(test_coverage_ratio, 3),
            "placeholder_count": placeholder_count,
            "placeholder_ratio": round(placeholder_ratio, 3),
            "llm_phrase_count": llm_phrase_count,
            "llm_phrase_ratio": round(llm_phrase_ratio, 3),
            "suspicious_import_count": suspicious_import_count,
            "suspicious_import_ratio": round(suspicious_ratio, 3),
        },
    }


# ----------------------------------------------------------- rules enforcement ---


def _warn_or_raise(msg: str, *, strict: bool, warnings: list[str], cause: Exception | None = None) -> None:
    """In strict mode raise ValueError(msg); in tolerant mode append to warnings.

    Centralises the strict-vs-tolerant branching that drove
    ``_load_rules_yaml``'s cognitive complexity to 71. Callers either
    return immediately after on the early-out branches or continue
    accumulating warnings.
    """
    if strict:
        if cause is not None:
            raise ValueError(msg) from cause
        raise ValueError(msg)
    warnings.append(msg)


def _parse_rules_data(rules_path: Path, *, strict: bool, warnings: list[str]) -> dict | None:
    """Parse the YAML/fallback content of ``rules_path``.

    Returns the parsed top-level dict, or ``None`` when parsing failed
    (warning already accumulated). Pulled out so _load_rules_yaml stays
    flat — this absorbs the 3 separate try/except branches.
    """
    try:
        import yaml  # PyYAML — optional, not a dep

        with rules_path.open("r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except ImportError:
        try:
            from roam.rules.engine import _parse_simple_yaml

            return _parse_simple_yaml(rules_path) or {}
        except Exception as exc:  # noqa: BLE001 — fallback parser failure
            _warn_or_raise(
                f"fallback YAML parser failed for {rules_path}: {exc}",
                strict=strict,
                warnings=warnings,
                cause=exc,
            )
            return None
    except Exception as exc:  # noqa: BLE001 — yaml.YAMLError + OSError + ...
        _warn_or_raise(
            f"YAML parse error in {rules_path}: {exc}",
            strict=strict,
            warnings=warnings,
            cause=exc,
        )
        return None


def _coerce_rule(rule: dict, index: int, rules_path: Path, *, strict: bool, warnings: list[str]) -> dict | None:
    """Validate + type-coerce one rule. Returns None to skip a broken rule."""
    if not isinstance(rule, dict):
        _warn_or_raise(
            f"rule #{index} in {rules_path} is not a mapping (got {type(rule).__name__}); skipping",
            strict=strict,
            warnings=warnings,
        )
        return None

    rid = rule.get("id", f"<unnamed-{index}>")
    out = rule

    # Type-coerce: severity must be a string. A YAML integer like
    # ``severity: 42`` would break later when compared to "BLOCK".
    sev = rule.get("severity")
    if sev is not None and not isinstance(sev, str):
        _warn_or_raise(
            f"rule `{rid}` has non-string severity {sev!r}; coerced to string",
            strict=strict,
            warnings=warnings,
        )
        out = dict(out)
        out["severity"] = str(sev)

    # Type-coerce: forbidden_target_glob must be a string. A non-string
    # glob would never match — drop the rule rather than ship a broken matcher.
    fg = rule.get("forbidden_target_glob")
    if fg is not None and not isinstance(fg, str):
        _warn_or_raise(
            f"rule `{rid}` has non-string forbidden_target_glob {fg!r}; rule will not match anything",
            strict=strict,
            warnings=warnings,
        )
        return None

    return out


def _load_rules_yaml(rules_path: Path, *, strict: bool = False) -> tuple[list[dict], list[str]]:
    """Load ``.roam/rules.yml`` and return ``(rules, warnings)``.

    Uses PyYAML when available, else the in-tree
    :func:`roam.rules.engine._parse_simple_yaml` fallback.

    ``warnings`` is a structured list explaining any silent skips (missing
    file, malformed YAML, type-coerced fields). The pr-analyze envelope
    surfaces them under ``rules_warnings`` so users can see why a rule
    pack didn't behave as expected — instead of silently scoring 0
    violations.

    In ``strict=True`` mode, malformed inputs raise ``ValueError`` so the
    caller (with ``--rules-strict``) can fail the run early. Default
    tolerant mode preserves backward compatibility.

    Refactor (P13): the strict-vs-tolerant branching is collapsed into
    :func:`_warn_or_raise`; YAML parsing into :func:`_parse_rules_data`;
    per-rule type-coercion into :func:`_coerce_rule`. This function is
    now a flat 5-step pipeline.
    """
    warnings: list[str] = []

    if not rules_path.exists():
        _warn_or_raise(f"rules file not found at {rules_path}", strict=strict, warnings=warnings)
        return [], warnings

    data = _parse_rules_data(rules_path, strict=strict, warnings=warnings)
    if data is None:
        return [], warnings

    if not isinstance(data, dict):
        _warn_or_raise(f"top-level YAML in {rules_path} must be a mapping", strict=strict, warnings=warnings)
        return [], warnings

    raw_rules = data.get("rules")
    if not isinstance(raw_rules, list):
        if raw_rules is not None:
            _warn_or_raise(
                f"`rules:` in {rules_path} must be a list, got {type(raw_rules).__name__}",
                strict=strict,
                warnings=warnings,
            )
        return [], warnings

    cleaned: list[dict] = []
    for i, raw in enumerate(raw_rules):
        coerced = _coerce_rule(raw, i, rules_path, strict=strict, warnings=warnings)
        if coerced is not None:
            cleaned.append(coerced)
    return cleaned, warnings


# D5 — pattern matchers + diff parser extracted to roam.commands.pr_analyze.rules.
# Re-exported here so existing tests (and any out-of-tree consumer) keep
# importing ``_check_rules`` / ``_PATTERN_MATCHERS`` / etc. from this module.
from roam.commands.pr_analyze.rules import (  # noqa: E402
    _CLASS_INHERIT_RE,  # noqa: F401 — re-export
    _DECORATOR_RE,  # noqa: F401 — re-export
    _FUNCTION_CALL_RE,  # noqa: F401 — re-export
    _PATTERN_MATCHERS,  # noqa: F401 — re-export
    _added_lines_by_file,
    _check_rules,
    _match_class_inherit,  # noqa: F401 — re-export
    _match_decorator_use,  # noqa: F401 — re-export
    _match_function_call,  # noqa: F401 — re-export
    _match_import_from,  # noqa: F401 — re-export
)

# --------------------------------------------------------------- verdict logic ---

_INTENTIONAL_RE = re.compile(r"\[intentional\]|^intentional\s*[:!]\s*", re.IGNORECASE)

# Closed verdict vocabulary. ``_determine_verdict`` returns the first four;
# the empty-diff / failed-subcommand override adds NOCHANGES.
VERDICT_CODES: frozenset[str] = frozenset({"INTENTIONAL", "SAFE", "REVIEW", "BLOCK", "NOCHANGES"})

# The canonical ``summary.verdict`` sentence: a verdict token followed by the
# W607-BY LAW-6 standalone-parse suffix naming the canonical risk level. Both
# alternations are CLOSED sets (VERDICT_CODES above; roam.output.risk
# .RISK_LEVELS) and the match is anchored via ``fullmatch`` at every call
# site, so the W607-BY floor sentence -- ``pr-analyze completed (risk_level
# low)``, emitted when the verdict could not be composed at all -- does NOT
# parse. That refusal is the point: an uncomputed verdict must never resolve
# to a passing token. Consumers should prefer ``summary.verdict_code``, which
# is derived through this same expression and is absent when it does not
# match.
VERDICT_SENTENCE_RE = re.compile(r"(INTENTIONAL|SAFE|REVIEW|BLOCK|NOCHANGES) \(risk_level (low|medium|high|critical)\)")


def parse_verdict_sentence(sentence: object) -> str | None:
    """Return the bare verdict token from a canonical ``summary.verdict``.

    Returns ``None`` for anything that is not the exact canonical sentence --
    including the degraded W607-BY floor text -- so a caller cannot mistake an
    uncomputed verdict for a computed one.
    """
    if not isinstance(sentence, str):
        return None
    match = VERDICT_SENTENCE_RE.fullmatch(sentence)
    return match.group(1) if match is not None else None


def _concern_high_blast(blast_radius: int) -> dict | None:
    if blast_radius < 60:
        return None
    return {
        "concern": "high pr-risk score",
        "score": blast_radius,
        "evidence": f"pr-risk scored {blast_radius}/100. Check the score breakdown and affected files.",
    }


def _concern_ai_likelihood(ai: dict) -> dict | None:
    ai_score = ai.get("score", 0)
    if ai_score < 60:
        return None
    signals = ai.get("signals", {})
    top = sorted(signals.items(), key=lambda kv: -kv[1])[:3]
    bullets = [f"{name}: {val}/100" for name, val in top if val > 30]
    if bullets:
        evidence = f"Composite {ai_score}/100 driven by: " + ", ".join(bullets)
    else:
        evidence = f"Composite {ai_score}/100 across the heuristic signals."
    return {"concern": "AI-likelihood elevated", "score": ai_score, "evidence": evidence}


def _concerns_rule_violations(rule_violations: list[dict]) -> list[dict]:
    out: list[dict] = []
    block_rules = [v for v in rule_violations if v.get("severity") == "BLOCK"]
    warn_rules = [v for v in rule_violations if v.get("severity") in ("WARN", "WARNING")]
    if block_rules:
        rule_list = ", ".join(f"`{v['rule_id']}`" for v in block_rules[:5])
        out.append(
            {
                "concern": f"{len(block_rules)} BLOCK-severity rule violation(s)",
                "evidence": f"Triggered: {rule_list}. See .roam/rules.yml for definitions.",
            }
        )
    if warn_rules:
        rule_list = ", ".join(f"`{v['rule_id']}`" for v in warn_rules[:5])
        out.append(
            {
                "concern": f"{len(warn_rules)} WARN-severity rule violation(s)",
                "evidence": f"Triggered: {rule_list}.",
            }
        )
    return out


def _concern_high_severity_critique(count: int, prep_payload: dict | None = None) -> dict | None:
    """Build the critique concern. when ``prep_payload`` is supplied, fish the top-3
    high-severity finding pointers (check + location + title) out of the
    nested critique block and surface them as ``matched_patterns``. The
    renderer already turns matched_patterns into a one-line "matched: ..."
    surface so the concern stops being opaque.
    """
    if count <= 0:
        return None
    concern: dict = {
        "concern": f"{count} high-severity critique finding(s)",
        "evidence": "See the `pr_prep.critique` section for clones-not-edited, blast-radius, intent-mismatch findings.",
    }
    if prep_payload:
        critique = prep_payload.get("critique") or {}
        per_diff = critique.get("per_diff") or critique.get("findings") or []
        # Findings can live under per_diff[*]["findings"] or directly.
        flat: list[dict] = []
        for entry in per_diff:
            if isinstance(entry, dict):
                if entry.get("severity") == "high":
                    flat.append(entry)
                else:
                    for fi in entry.get("findings") or []:
                        if isinstance(fi, dict) and fi.get("severity") == "high":
                            flat.append(fi)
        pointers = []
        for fi in flat[:3]:
            check = fi.get("check") or fi.get("kind") or "?"
            title = (fi.get("title") or fi.get("name") or "").strip()
            if title:
                pointers.append(f"{check}: {title[:60]}")
            else:
                pointers.append(check)
        if pointers:
            concern["matched_patterns"] = pointers
    return concern


_NEXT_STEP_BY_VERDICT = {
    "BLOCK": "Resolve every BLOCK-severity finding before merge, or mark with `[intentional]` if the change is conscious.",
    "REVIEW": None,  # REVIEW gets two steps; handled inline.
    "INTENTIONAL": (
        "Verdict bypassed by explicit `[intentional]` marker. Reviewer still recommended for high-blast PRs."
    ),
    "SAFE": "No structural concerns at the configured thresholds. Standard review still recommended.",
}


def _compose_next_steps(verdict: str, ai_score: int) -> list[str]:
    """Build the verdict-keyed next-steps list."""
    if verdict == "REVIEW":
        steps = [
            "Request reviewers familiar with the affected directories.",
            "If concerns are intentional, add `[intentional]` to the commit/PR title.",
        ]
    else:
        step = _NEXT_STEP_BY_VERDICT.get(verdict)
        steps = [step] if step else []
    if ai_score >= 70 and verdict not in ("INTENTIONAL", "BLOCK"):
        steps.append(
            "Consider adding tests for the new behaviour — coverage on AI-shaped diffs is the highest-leverage signal flip."
        )
    return steps


def _extract_suggested_reviewers(reviewers_payload: dict | None) -> list[dict]:
    if not reviewers_payload or "error" in reviewers_payload:
        return []
    candidates = reviewers_payload.get("reviewers") or reviewers_payload.get("suggestions") or []
    out: list[dict] = []
    for r in candidates[:5]:
        if isinstance(r, dict):
            name = r.get("name") or r.get("author") or r.get("login") or "?"
            out.append(
                {
                    "name": name,
                    "score": r.get("score") or r.get("expertise_score"),
                    "source": r.get("source") or r.get("signal") or "",
                }
            )
    return out


def _build_rationale(
    *,
    verdict: str,
    blast_radius: int,
    ai: dict,
    rule_violations: list[dict],
    high_severity_findings: int,
    reasons: list[str],
    intent: str,
    reviewers_payload: dict | None = None,
    prep_payload: dict | None = None,
) -> dict:
    """Compose a human-readable rationale block for the verdict.

    Used by ``--explain`` mode and by the GitHub App's PR comment
    renderer. Each concern is structured (title + evidence + signal
    score) so downstream surfaces can render in their own style.

    Refactor (P13): per-concern collectors + next-steps composer + reviewer
    extractor live as small helpers above. This function is now a flat
    coordinator.
    """
    concerns: list[dict] = []
    for builder in (
        _concern_high_blast(blast_radius),
        _concern_ai_likelihood(ai),
    ):
        if builder is not None:
            concerns.append(builder)
    concerns.extend(_concerns_rule_violations(rule_violations))
    crit_concern = _concern_high_severity_critique(high_severity_findings, prep_payload=prep_payload)
    if crit_concern is not None:
        concerns.append(crit_concern)

    ai_score = ai.get("score", 0)
    next_steps = _compose_next_steps(verdict, ai_score)
    suggested_reviewers = _extract_suggested_reviewers(reviewers_payload)

    if suggested_reviewers and verdict in ("REVIEW", "BLOCK"):
        top_names = ", ".join(f"@{r['name']}" for r in suggested_reviewers[:3] if r["name"] != "?")
        if top_names:
            next_steps.insert(0, f"Suggested reviewers: {top_names}.")

    summary_text_parts = [f"Verdict: **{verdict}**."]
    if concerns:
        summary_text_parts.append(
            f"Surfaced {len(concerns)} structural concern(s): " + ", ".join(c["concern"] for c in concerns) + "."
        )
    elif verdict == "INTENTIONAL":
        summary_text_parts.append(f"Intent marker: {intent[:80]}.")
    else:
        summary_text_parts.append("All structural signals clean at the configured thresholds.")

    return {
        "summary_text": " ".join(summary_text_parts),
        "concerns": concerns,
        "next_steps": next_steps,
        "reasons_terse": reasons,
        "suggested_reviewers": suggested_reviewers,
    }


def _critique_partial_is_benign(step_summary: dict) -> bool:
    """True when critique's ``partial_success`` means "nothing applicable
    to check" rather than a real degradation.

    Critique's own W832 disclosure distinguishes "0 concerns because
    clean" from "0 concerns because nothing ran" — e.g. a diff that's
    entirely new files (H3: an externally-supplied diff for content the
    local index has never seen) has zero ``changed_symbols``, so all
    three checks legitimately report ``skipped:no_changed_symbols`` and
    critique sets ``partial_success: True`` / ``state: "partial_critique"``
    purely as that disclosure — not because anything broke. Silently
    demoting an explicit ``[intentional]``/SAFE verdict to REVIEW on that
    basis alone would be its own false-positive gate (regression guarded
    by ``test_cli_pr_analyze_intentional_marker_skips_gate``).

    Returns False (i.e. treat as a real failure) when ANY check actually
    errored (``check_status`` has an ``"errored:..."`` entry) or when the
    substrate-CALL ``warnings_out`` channel is non-empty (a real raise
    happened somewhere in critique's own pipeline) — both are genuine
    degradations, not "nothing to check".
    """
    if step_summary.get("warnings_out"):
        return False
    check_status = step_summary.get("check_status") or {}
    if not check_status:
        return False
    return not any(str(v).startswith("errored:") for v in check_status.values())


def _inspect_prep_subcommand_failures(prep_payload: dict) -> tuple[list[str], str | None, str]:
    """Look inside the pr-prep envelope for failed/no-changes subcommands.

    Fix B (Pattern 2 from the dogfood synthesis notes): when an
    internal step (``diff`` / ``critique`` / ``pr-risk``) returned an
    error or a structured ``no_changes`` envelope, surface that here so
    the top-level verdict never fabricates SAFE/READY on a failed cascade.

    Returns ``(failed_subcommands, state, reason)``:

    * ``failed_subcommands`` — list of internal step names that failed or
      reported a non-success state (``["diff"]`` etc.).
    * ``state`` — aggregated state hint for the envelope: ``"no_changes"``
      when EVERY relevant step is no-changes, ``"diff_failed"`` when the
      diff step errored, ``"subcommand_failed"`` for other failures, or
      ``None`` when nothing of interest happened.
    * ``reason`` — short human-readable string suitable for the verdict.
    """
    if not isinstance(prep_payload, dict):
        return [], None, ""

    failed: list[str] = []
    no_changes_steps: list[str] = []
    diff_failed = False
    diff_reason = ""
    other_reason = ""

    # pr-prep top-level error wins.
    if prep_payload.get("error"):
        return ["pr-prep"], "subcommand_failed", str(prep_payload.get("error"))[:200]

    for step_name in ("diff", "critique", "pr_risk"):
        step = prep_payload.get(step_name)
        if not isinstance(step, dict):
            continue
        step_summary = step.get("summary") or {}
        # Explicit error envelope shape (matches `_capture_json_subcommand`).
        if step.get("error"):
            failed.append(step_name)
            err_msg = str(step.get("error"))[:120]
            if step_name == "diff":
                diff_failed = True
                diff_reason = err_msg
            else:
                other_reason = other_reason or f"{step_name}: {err_msg}"
            continue
        # Structured no-changes envelope (post-Fix-A shape).
        if step_summary.get("state") == "no_changes":
            no_changes_steps.append(step_name)
            continue
        # Index-stale / partial_success signal.
        if step_summary.get("state") == "index_stale" or step_summary.get("partial_success"):
            if step_name == "critique" and _critique_partial_is_benign(step_summary):
                continue
            failed.append(step_name)
            if step_name == "diff":
                diff_failed = True
                diff_reason = str(step_summary.get("verdict") or step_summary.get("state") or "diff partial_success")[
                    :120
                ]
            else:
                other_reason = other_reason or (
                    f"{step_name}: {step_summary.get('verdict') or step_summary.get('state')}"
                )

    # pr-prep also validates the metrics it receives. A structured but
    # incomplete step can have no error object for the loop above to see.
    prep_summary = prep_payload.get("summary") or {}
    for step in prep_summary.get("failed_subcommands") or []:
        name = "pr_risk" if step == "pr-risk" else step
        child = prep_payload.get(name) or {}
        if name == "pr_risk" and child.get("skipped"):
            # External patches deliberately have no local Git score.
            continue
        if (
            name == "critique"
            and (prep_payload.get("pr_risk") or {}).get("skipped")
            and _critique_partial_is_benign(child.get("summary") or {})
        ):
            continue
        if name not in failed:
            failed.append(name)

    if diff_failed:
        return failed, "diff_failed", f"diff step failed: {diff_reason}".strip()

    # If diff explicitly reports no_changes, propagate that — even if
    # critique/pr_risk fired (they would be analysing an empty diff).
    if "diff" in no_changes_steps:
        return [], "no_changes", "no changes to analyze"

    if failed:
        return failed, "subcommand_failed", other_reason or f"subcommand(s) failed: {','.join(failed)}"

    return [], None, ""


def _determine_verdict(
    blast_radius: int,
    ai_likelihood: int,
    rule_violations: list[dict],
    high_severity_findings: int,
    intent: str,
    block_threshold: int,
    pr_prep_error: bool,
) -> tuple[str, list[str]]:
    """Map signals to one of INTENTIONAL / SAFE / REVIEW / BLOCK with reasons.

    Order: explicit ``[intentional]`` marker wins. Then BLOCK conditions.
    Then REVIEW conditions. Default SAFE.
    """
    if intent and _INTENTIONAL_RE.search(intent):
        return "INTENTIONAL", ["explicit [intentional] marker on PR or commit"]

    block_reasons: list[str] = []
    block_rules = [v for v in rule_violations if v.get("severity") == "BLOCK"]
    if block_rules:
        block_reasons.append(f"{len(block_rules)} BLOCK-severity rule violation(s)")
    if blast_radius >= block_threshold:
        block_reasons.append(f"pr-risk score {blast_radius}/100 ≥ threshold {block_threshold}")
    if ai_likelihood >= 90 and blast_radius >= 60:
        block_reasons.append(
            f"high AI-likelihood ({ai_likelihood}) combined with high pr-risk score ({blast_radius}/100)"
        )
    if block_reasons:
        return "BLOCK", block_reasons

    review_reasons: list[str] = []
    if pr_prep_error:
        review_reasons.append("pr-prep aggregator returned an error — manual review")
    warn_rules = [v for v in rule_violations if v.get("severity") in ("WARN", "WARNING")]
    if high_severity_findings > 0:
        review_reasons.append(f"{high_severity_findings} high-severity critique finding(s)")
    if warn_rules:
        review_reasons.append(f"{len(warn_rules)} WARN-severity rule violation(s)")
    if blast_radius >= 60:
        review_reasons.append(f"pr-risk score {blast_radius}/100 ≥ 60")
    if ai_likelihood >= 70:
        review_reasons.append(f"AI-likelihood {ai_likelihood} ≥ 70")
    if review_reasons:
        return "REVIEW", review_reasons

    return "SAFE", ["all signals below review thresholds"]


# ----------------------------------------------------- pr_analyze sub-helpers ---
#
# Extracted from pr_analyze (Phase P24, 2026-05-06) to drop the
# coordinator's cognitive complexity below the project's 99-cc gate.


def _qualify_safe_verdict(bundle: dict, index_state: str) -> None:
    """Keep live and cached recommendations consistent with degraded index evidence."""
    summary = bundle["summary"]
    if summary.get("verdict") != "SAFE":
        return
    status = "The index is stale" if index_state == "stale" else "Index freshness is unknown"
    action = "Run `roam index` and repeat the review."
    reason = f"{status}. {action}"
    summary.update(verdict="REVIEW", reasons=[reason])
    rationale = bundle.get("rationale")
    if isinstance(rationale, dict):
        rationale.update(
            summary_text=f"Verdict: **REVIEW**. {reason}",
            reasons_terse=summary["reasons"],
            next_steps=[action],
        )


def _cached_analysis_children(payload: dict):
    """Yield nested analysis envelopes that recorded index freshness."""
    for child in payload.values():
        if isinstance(child, dict) and "_meta" in child:
            meta = child["_meta"]
            if not isinstance(meta, dict) or {"index_state", "index_changed_files", "stale_index"} & meta.keys():
                yield child
            yield from _cached_analysis_children(child)


def _serve_from_cache(
    diff_text: str,
    rules_path: Path,
    block_threshold: int,
    language_override: str | None,
    cache_dir_path: Path,
    *,
    json_mode: bool,
    quiet: bool,
    gate: bool,
    token_budget: int = 0,
    index_identity: tuple | None = None,
    external: bool = False,
) -> bool:
    """Try the envelope cache. On hit emit the cached output and return True.

    Returns False on miss so the caller continues with the slow pr-prep
    pipeline. Top-level ``cache_hit`` + ``cache_key`` keys survive the
    json_envelope() ``_meta`` rebuild.
    """
    key = _cache_key(
        _CacheKeyInputs(diff_text, rules_path, block_threshold, language_override, external),
        index_identity=index_identity,
    )
    cached = _load_cache(cache_dir_path, key)
    if cached is None:
        return False
    ctx = click.get_current_context(silent=True)
    if ctx is not None:
        meta = cached.get("_meta")
        summary = cached.get("summary")
        if not (
            valid_index_freshness_metadata(meta)
            and isinstance(summary, dict)
            and isinstance(summary.get("verdict"), str)
            and summary["verdict"] in VERDICT_CODES
        ):
            return False
        root = find_project_root()
        if index_identity is None or index_identity != index_cache_identity(root):
            return False
        freshness = project_index_freshness(root, required=True)
        if freshness is None or index_identity != index_cache_identity(root):
            return False
        if not can_reuse_index_result(meta, freshness):
            return False
        children = list(_cached_analysis_children(cached))
        if any(
            not can_reuse_index_result(child["_meta"], freshness) or not isinstance(child.get("summary"), dict)
            for child in children
        ):
            return False
        check_query_index_policy(ctx, freshness, warn=True)
        for child in children:
            stamp_query_index_freshness(child, freshness)
        if freshness.degraded:
            _qualify_safe_verdict(cached, freshness.state)
    cached["cache_hit"] = True
    cached["cache_key"] = key
    s = cached.get("summary") or {}
    pr_analyze_cached_envelope = json_envelope("pr-analyze", budget=token_budget, **cached)
    auto_log(pr_analyze_cached_envelope, action="pr-analyze", target="(cache hit)")
    if json_mode:
        click.echo(to_json(pr_analyze_cached_envelope))
    elif quiet:
        click.echo(
            f"VERDICT: {s.get('verdict', '?')} (cached, pr-risk {_risk_text(s)}, "
            f"ai {s.get('ai_likelihood', '?')}, rules {s.get('rule_violations', 0)})"
        )
    else:
        click.echo(f"VERDICT: {s.get('verdict', '?')} [cache hit]")
    if gate and (
        s.get("verdict") == "BLOCK"
        or s.get("state") in ("diff_failed", "fetch_failed", "url_invalid")
        or s.get("diff_source_error")
    ):
        # W1468: the cached path must refuse on the same states the live one
        # does, or a replay turns a refusal back into an authorization.
        sys.exit(EXIT_GATE_BLOCK)
    return True


def _apply_drift(
    bundle: dict,
    base_path: Path,
    verdict: str,
    reasons: list[str],
) -> tuple[str, list[str]]:
    """Compute drift vs baseline + auto-escalate verdict on regression.

    Mutates ``bundle`` in place to add the drift block and updated summary.
    Returns the (possibly escalated) ``(verdict, reasons)``.
    """
    baseline_envelope = _load_baseline(base_path)
    drift = _compute_drift(bundle, baseline_envelope)
    if not drift:
        return verdict, reasons
    bundle["drift"] = drift
    delta = drift["blast_radius_delta"]
    if drift["regression"] and verdict == "SAFE":
        verdict = "REVIEW"
        risk_change = f"{delta:+d}" if delta is not None else "unavailable"
        reasons.append(
            f"Drift regression vs baseline: pr-risk {risk_change}, "
            f"ai {drift['ai_likelihood_delta']:+d}, +{drift['new_violation_count']} violations"
        )
        bundle["summary"]["verdict"] = verdict
        bundle["summary"]["reasons"] = reasons
    elif (
        drift["regression"]
        and verdict == "REVIEW"
        and ((delta is not None and delta >= 20) or drift["new_violation_count"] >= 3)
    ):
        verdict = "BLOCK"
        reasons.append("Drift regression severe enough to escalate REVIEW → BLOCK")
        bundle["summary"]["verdict"] = verdict
        bundle["summary"]["reasons"] = reasons
    return verdict, reasons


def _run_watch_loop(
    *,
    watch_seconds: int,
    commit_range: str | None,
    input_file: str | None,
    staged: bool,
    diff_from_pr: str | None,
) -> None:
    """B7 (C.1.ff) — Poll the diff source every N seconds; re-run on change.

    Uses a SHA-256 of the diff text as the change signal. On each change,
    re-invokes pr-analyze in-process (without --watch) so the user sees
    fresh output. Ctrl-C exits cleanly with a brief summary.

    Conscious decision: this is a thin wrapper, NOT a daemon. It's meant
    for "leave it open in a terminal while I refactor" — not for headless
    CI use. CI gates should fire on push via .github/workflows/agent-review.yml.
    """
    import time

    from roam.cli import cli

    last_hash = ""
    runs = 0
    click.echo(f"watch mode: polling every {watch_seconds}s. Ctrl-C to exit.", err=True)
    try:
        while True:
            diff_text = _acquire_diff(input_file, commit_range, staged, diff_from_pr=diff_from_pr)
            cur_hash = hashlib.sha256((diff_text or "").encode("utf-8")).hexdigest()
            if cur_hash != last_hash:
                runs += 1
                click.echo(f"\n--- watch run #{runs} ({utc_timestamp()}) ---", err=True)
                # Re-invoke pr-analyze without --watch (single-shot per fire)
                runner = CliRunner()
                args = ["pr-analyze"]
                if commit_range:
                    args.append(commit_range)
                if input_file:
                    args.extend(["--input", input_file])
                if staged:
                    args.append("--staged")
                if diff_from_pr:
                    args.extend(["--diff-from-pr", diff_from_pr])
                result = runner.invoke(cli, args, catch_exceptions=False)
                click.echo(result.stdout, nl=False)
                click.echo(result.stderr, err=True, nl=False)
                last_hash = cur_hash
            time.sleep(watch_seconds)
    except KeyboardInterrupt:
        click.echo(f"\nwatch mode exited after {runs} run(s).", err=True)


def _run_conformance_check_inline(bundle: dict, trail_path: Path) -> None:
    """Score the freshly-appended trail against Article 12 + attach to bundle.

    Advisory only — silently no-ops if the conformance module fails to load
    (e.g. partial install) or the trail is unreadable. Never raises.
    """
    try:
        from roam.commands.audit_trail_helpers import load_records as _load_recs
        from roam.commands.cmd_audit_trail_conformance import (
            _check_actors,
            _check_chain_integrity,
            _check_reproducibility,
            _check_retention,
            _check_timestamps,
            _check_verdicts_and_rationale,
        )

        records = _load_recs(trail_path)
        if not records:
            return
        chain_ok, _ = _check_chain_integrity(trail_path)
        ts_ok, _ = _check_timestamps(records)
        actor_ok, _ = _check_actors(records)
        repro_ok, _ = _check_reproducibility(records)
        verdict_ok, _ = _check_verdicts_and_rationale(records)
        retention_ok, _ = _check_retention(records, retention_days=180)
        passed = sum([chain_ok, ts_ok, actor_ok, repro_ok, verdict_ok, retention_ok])
        bundle.setdefault("audit_trail", {})["conformance"] = {
            "score": round(100 * passed / 6),
            "checks_passed": passed,
            "checks_total": 6,
            "schema_reference": "EU AI Act Regulation 2024/1689, Article 12",
        }
    except Exception:  # noqa: BLE001 — advisory only
        return


def _emit_audit_trail(
    bundle: dict,
    trail_path: Path,
    diff_text: str,
    intent: str | None,
    reviewers_payload: dict | None,
    verdict: str,
    reasons: list[str],
) -> tuple[str, list[str]]:
    """Pre-verify chain integrity, append the new record, escalate on tampering.

    Mutates ``bundle`` in place to add the audit_trail block. Returns the
    (possibly escalated) ``(verdict, reasons)``.
    """
    # Lazy import to avoid pulling cmd_audit_trail_verify on every pr-analyze.
    from roam.commands.cmd_audit_trail_verify import _verify_chain

    _, chain_issues = _verify_chain(trail_path)
    real_issues = [i for i in chain_issues if "not found" not in i.get("issue", "")]
    chain_was_valid = not real_issues

    audit_record = _emit_audit_trail_record(
        audit_trail_path=trail_path,
        diff_text=diff_text,
        bundle=bundle,
        intent=intent,
        reviewers_payload=reviewers_payload,
    )
    bundle["audit_trail"] = {
        "path": str(trail_path),
        "record": audit_record,
        "chain_status": {
            "pre_emission_chain_valid": chain_was_valid,
            "pre_emission_issues": real_issues,
        },
    }
    if not chain_was_valid:
        reasons.append(
            f"Audit-trail chain broken before append ({len(real_issues)} pre-existing issue(s)) — "
            "tampering or partial-write corruption detected"
        )
        if verdict != "BLOCK":
            bundle["summary"]["verdict_pre_chain_break"] = verdict
            verdict = "BLOCK"
            bundle["summary"]["verdict"] = verdict
            bundle["summary"]["reasons"] = reasons
    return verdict, reasons


# ----------------------------------------------------------- batch processing ---


def _process_single_diff(
    diff_path: str,
    rules_file: str | None,
    block_threshold: int,
    high_callers: int,
    language_override: str | None,
    cache: bool = False,
    cache_dir: str | None = None,
) -> dict:
    """Process one diff file and return a row dict. Top-level so it can be pickled
    for multiprocessing.Pool when --parallel is used.

    P10/P11 fix: ``cache`` + ``cache_dir`` now propagate to the inner CLI
    invocation. Without this, batch mode silently ignored ``--cache`` —
    repeated batches were as slow as the first run.
    """
    from roam.cli import cli

    args = ["--json", "pr-analyze", "--input", diff_path]
    if rules_file:
        args.extend(["--rules", rules_file])
    if block_threshold != 85:
        args.extend(["--block-threshold", str(block_threshold)])
    if high_callers != 10:
        args.extend(["--high-callers", str(high_callers)])
    if language_override:
        args.extend(["--language", language_override])
    if cache:
        args.append("--cache")
        if cache_dir:
            args.extend(["--cache-dir", cache_dir])

    runner = CliRunner()
    result = runner.invoke(cli, args)
    row: dict = {"file": Path(diff_path).name}
    try:
        env = _json.loads(result.stdout)
        s = env.get("summary") or {}
        row["verdict"] = s.get("verdict")
        row["blast_radius"] = s.get("blast_radius")
        row["ai_likelihood"] = s.get("ai_likelihood")
        row["rule_violations"] = s.get("rule_violations")
        if "_meta" in env and "index_state" in env["_meta"]:
            row["_meta"], _ = strongest_index_metadata([env])
        if env.get("error_code") == "INDEX_STALE":
            row["error_code"] = env["error_code"]
            row["error"] = env["error"]
            mark_index_stale_refusal(row)
        # Surface cache hit in the row so batch summary can compute hit-rate.
        row["cache_hit"] = bool(env.get("cache_hit"))
    except Exception as exc:  # noqa: BLE001 — defensive
        row["error"] = f"parse failed: {exc}"
    return row


def _run_batch_serial(
    paths,
    rules_file,
    block_threshold,
    high_callers,
    language_override,
    cache,
    cache_dir,
    accept,
):
    """Process the batch one file at a time. Deterministic order."""
    for idx, p in enumerate(paths, 1):
        row = _process_single_diff(
            str(p), rules_file, block_threshold, high_callers, language_override, cache, cache_dir
        )
        accept(row, idx)


def _run_batch_parallel(
    paths,
    rules_file,
    block_threshold,
    high_callers,
    language_override,
    cache,
    cache_dir,
    parallel,
    accept,
):
    """Process the batch via ProcessPoolExecutor. Order is completion-order, not input-order."""
    from concurrent.futures import ProcessPoolExecutor, as_completed

    with ProcessPoolExecutor(max_workers=parallel) as pool:
        future_to_path = {
            pool.submit(
                _process_single_diff,
                str(p),
                rules_file,
                block_threshold,
                high_callers,
                language_override,
                cache,
                cache_dir,
            ): p
            for p in paths
        }
        for idx, fut in enumerate(as_completed(future_to_path), 1):
            try:
                row = fut.result()
            except Exception as exc:  # noqa: BLE001 — surface worker crashes
                row = {"file": future_to_path[fut].name, "error": f"worker crashed: {exc}"}
            accept(row, idx)


def _emit_batch(
    ctx,
    *,
    batch_dir: str,
    rules_file: str | None,
    block_threshold: int,
    high_callers: int,
    language_override: str | None,
    json_mode: bool,
    gate: bool,
    parallel: int = 0,
    show_progress: bool = False,
    cache: bool = False,
    cache_dir: str | None = None,
    stream_jsonl: bool = False,
) -> None:
    """Run pr-analyze across every *.diff / *.patch in ``batch_dir``.

    Emits a summary envelope per file plus aggregate counts. Uses the
    existing CLI in-process via CliRunner so each file gets the full
    analysis pipeline (foundation + AI + rules + verdict).

    Performance options:

    * ``parallel`` — process N files concurrently using a process pool.
      Defaults to sequential (parallel=0) for deterministic order. Each
      worker runs an independent CliRunner invocation; pr-prep + pr-analyze
      are CPU-bound enough that 4-8x speedup is typical.
    * ``show_progress`` — emit a "Analysing N/M (file)..." stderr line per
      file so long batches don't feel hung.
    """
    base = Path(batch_dir)
    paths = sorted([*base.glob("*.diff"), *base.glob("*.patch")])

    per_file: list[dict] = []
    verdict_counts: dict[str, int] = {"INTENTIONAL": 0, "SAFE": 0, "REVIEW": 0, "BLOCK": 0}

    total = len(paths)

    def _accept(row: dict, idx: int) -> None:
        if show_progress and total > 0:
            click.echo(f"  [{idx}/{total}] {row.get('file', '?')} -> {row.get('verdict', 'ERROR')}", err=True)
        if stream_jsonl:
            # Emit each row as a JSONL line as soon as it's available so long
            # batches feel responsive — pipe-friendly for downstream tools.
            click.echo(_json.dumps(row, separators=(",", ":")))
        per_file.append(row)
        v = row.get("verdict")
        if v:
            verdict_counts[v] = verdict_counts.get(v, 0) + 1

    if parallel > 1 and total > 1:
        _run_batch_parallel(
            paths, rules_file, block_threshold, high_callers, language_override, cache, cache_dir, parallel, _accept
        )
    else:
        _run_batch_serial(
            paths, rules_file, block_threshold, high_callers, language_override, cache, cache_dir, _accept
        )

    worst_verdict = "SAFE"
    for v in ("BLOCK", "REVIEW", "SAFE", "INTENTIONAL"):
        if verdict_counts.get(v, 0) > 0:
            worst_verdict = v
            break

    cache_hits = sum(1 for r in per_file if r.get("cache_hit"))
    # W807 Pattern-2 empty-corpus fix: when no .diff/.patch files exist in
    # batch_dir, ``len(per_file) == 0`` and the worst-verdict scan stays at
    # its initialiser "SAFE" — producing a misleading
    # ``verdict: "batch worst: SAFE"`` that's indistinguishable from a real
    # batch that found zero blocking changes. Disclose the empty state
    # explicitly via a degenerate verdict + partial_success + closed-enum
    # state. LAW 4: terminal token ``files`` is in the concrete-noun anchor
    # set.
    if total == 0:
        summary = {
            "verdict": "No diff files found in batch_dir: 0 files",
            "files_processed": 0,
            "verdict_counts": verdict_counts,
            "worst_verdict": None,
            "batch_dir": str(base),
            "parallel_workers": parallel if parallel > 1 else 1,
            "cache_hits": 0,
            "cache_hit_rate": 0,
            "partial_success": True,
            "state": "empty_batch",
        }
    else:
        summary = {
            "verdict": f"batch worst: {worst_verdict}",
            "files_processed": len(per_file),
            "verdict_counts": verdict_counts,
            "worst_verdict": worst_verdict,
            "batch_dir": str(base),
            "parallel_workers": parallel if parallel > 1 else 1,
            "cache_hits": cache_hits,
            "cache_hit_rate": round(cache_hits / len(per_file), 3) if per_file else 0,
        }
    freshness_meta, degraded = strongest_index_metadata(per_file)
    stale_refusal = next((row for row in per_file if row.get("error_code") == "INDEX_STALE"), None)
    if degraded:
        summary["partial_success"] = True
    if stale_refusal:
        summary.update(
            verdict="Run `roam index` to refresh the stale index",
            state="stale_index",
            worst_verdict=None,
            partial_success=True,
        )
    bundle = {"summary": summary, "files": per_file}
    if stale_refusal:
        bundle.update(
            error_code="INDEX_STALE", status="stale_index", error=stale_refusal["error"], next_command="roam index"
        )

    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0
    pr_analyze_batch_envelope = json_envelope("pr-analyze", budget=token_budget, **bundle)
    pr_analyze_batch_envelope.setdefault("_meta", {}).update(freshness_meta)
    auto_log(pr_analyze_batch_envelope, action="pr-analyze", target=str(base))
    if stream_jsonl:
        # Per-file rows already emitted line-by-line above; finish with the
        # summary as the last JSONL line so consumers can detect end-of-stream.
        terminal = {"_summary": summary}
        if freshness_meta:
            terminal["_meta"] = freshness_meta
        if stale_refusal:
            terminal["error_code"] = "INDEX_STALE"
            mark_index_stale_refusal(terminal)
        click.echo(_json.dumps(terminal, separators=(",", ":")))
    elif json_mode:
        click.echo(to_json(pr_analyze_batch_envelope))
    else:
        if degraded and not os.environ.get("ROAM_NO_STALENESS_HINT"):
            hint = (freshness_meta.get("index_status") or {}).get("hint")
            if hint:
                click.echo(f"Warning: {hint}", err=True)
        click.echo(f"VERDICT: {summary['verdict']}")
        click.echo(f"  files processed: {len(per_file)}")
        click.echo(f"  counts: {verdict_counts}")
        if cache and per_file:
            click.echo(f"  cache hits:      {cache_hits}/{len(per_file)} ({summary['cache_hit_rate']:.0%})")
        click.echo()
        click.echo(f"{'File':<40}  {'Verdict':<12}  {'Risk':>5}  {'AI':>5}  {'Rules':>5}")
        click.echo("-" * 80)
        for row in per_file:
            v = row.get("verdict", "?")
            b = row.get("blast_radius") if row.get("blast_radius") is not None else "?"
            a = row.get("ai_likelihood", "?")
            r = row.get("rule_violations", "?")
            err = row.get("error", "")
            if err:
                click.echo(f"{row['file']:<40}  ERROR: {err[:30]}")
            else:
                click.echo(f"{row['file']:<40}  {str(v):<12}  {str(b):>5}  {str(a):>5}  {str(r):>5}")

    if stale_refusal:
        sys.exit(EXIT_ERROR)
    if gate and worst_verdict == "BLOCK":
        sys.exit(EXIT_GATE_BLOCK)


# ---------------------------------------------------------------- main command ---


@roam_capability(
    name="pr-analyze",
    category="workflow",
    summary="Analyse a PR diff for structural risk and AI-likelihood",
    maturity="stable",
    mcp_expose=True,
    mcp_preset=("core", "review"),
    side_effect=True,
    task_required=False,
    destructive=False,
    stale_sensitive=True,
    ai_safe=True,
    requires_index=True,
)
@click.command(name="pr-analyze")
@click.argument("commit_range", required=False, default=None)
@click.option(
    "--input",
    "input_file",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="Read diff from file instead of stdin / git diff.",
)
@click.option(
    "--diff-from-pr",
    "diff_from_pr",
    default=None,
    help="Fetch a GitHub PR diff via `gh pr diff` (e.g. https://github.com/o/r/pull/123). Requires gh CLI.",
)
@click.option("--staged", is_flag=True, help="Analyse staged changes.")
@click.option(
    "--rules",
    "rules_file",
    type=click.Path(),
    default=None,
    help="Path to rules.yml (default: auto-detect .roam/rules.yml).",
)
@click.option(
    "--rules-strict",
    is_flag=True,
    help="Fail (exit 5) if the rules file is missing or malformed; default tolerant.",
)
@click.option(
    "--intent",
    default=None,
    help="PR title or commit message — checked for the [intentional] marker.",
)
@click.option(
    "--block-threshold",
    type=int,
    default=85,
    show_default=True,
    help="Blast-radius score (0-100) at or above which the verdict becomes BLOCK.",
)
@click.option("--gate", is_flag=True, help="Exit 5 (gate failure) when the verdict is BLOCK.")
@click.option(
    "--high-callers",
    type=int,
    default=10,
    show_default=True,
    help="Direct-caller threshold passed through to critique.",
)
@click.option(
    "--explain",
    is_flag=True,
    help="Verbose human-readable rationale (concerns, evidence, next steps). Pair with --json for programmatic access.",
)
@click.option(
    "--quiet",
    is_flag=True,
    help="CI-friendly: VERDICT line only. Mutually exclusive with --explain. Use --json for programmatic data.",
)
@click.option(
    "--language",
    "language_override",
    type=click.Choice(
        ["python", "typescript", "javascript", "go", "rust", "java", "kotlin"],
        case_sensitive=False,
    ),
    default=None,
    help="Override auto-detected primary language (changes AI-likelihood signal weights).",
)
@click.option(
    "--with-reviewers/--no-reviewers",
    default=False,
    show_default=True,
    help="Suggest reviewers for the touched files (calls suggest-reviewers internally).",
)
@click.option(
    "--reviewers-top",
    type=int,
    default=3,
    show_default=True,
    help="Number of reviewers to suggest when --with-reviewers is set.",
)
@click.option(
    "--audit-trail",
    is_flag=True,
    help="Append an EU AI Act Article 12-shaped record to the audit trail (.roam/audit-trail.jsonl).",
)
@click.option(
    "--audit-trail-path",
    type=click.Path(),
    default=None,
    help=f"Override audit-trail JSONL path (default: {DEFAULT_AUDIT_TRAIL_PATH}).",
)
@click.option(
    "--batch",
    "batch_dir",
    type=click.Path(exists=True, file_okay=False),
    default=None,
    help="Process every *.diff / *.patch in this directory; emits a summary envelope per file.",
)
@click.option(
    "--cache/--no-cache",
    default=False,
    show_default=True,
    help=f"Cache envelopes by sha256(diff+rules+threshold) at {DEFAULT_CACHE_DIR}/. Repeats are instant.",
)
@click.option(
    "--cache-dir",
    type=click.Path(),
    default=None,
    help=f"Override cache directory (default: {DEFAULT_CACHE_DIR}).",
)
@click.option(
    "--parallel",
    type=int,
    default=0,
    show_default=True,
    help="Process batch files concurrently with N workers (0 = sequential, deterministic order).",
)
@click.option(
    "--progress",
    "show_progress",
    is_flag=True,
    help="Emit per-file progress lines to stderr while processing a batch.",
)
@click.option(
    "--stream-jsonl",
    "stream_jsonl",
    is_flag=True,
    help="Batch mode: emit each per-file row as a JSONL line as soon as it completes.",
)
@click.option(
    "--watch",
    "watch_seconds",
    type=int,
    default=0,
    help="Poll git diff every N seconds; re-run analysis when the diff changes. Ctrl-C to exit.",
)
@click.option(
    "--save-baseline",
    is_flag=True,
    help=f"Save the current envelope to {DEFAULT_BASELINE_PATH} for future drift comparison.",
)
@click.option(
    "--baseline",
    "baseline_path",
    type=click.Path(),
    default=None,
    help=f"Compare against the envelope at this path (default: {DEFAULT_BASELINE_PATH} if it exists).",
)
@click.pass_context
def pr_analyze_command(
    ctx,
    commit_range: str | None,
    input_file: str | None,
    diff_from_pr: str | None,
    staged: bool,
    rules_file: str | None,
    rules_strict: bool,
    intent: str | None,
    block_threshold: int,
    gate: bool,
    high_callers: int,
    explain: bool,
    quiet: bool,
    language_override: str | None,
    with_reviewers: bool,
    reviewers_top: int,
    audit_trail: bool,
    audit_trail_path: str | None,
    save_baseline: bool,
    baseline_path: str | None,
    batch_dir: str | None,
    cache: bool,
    cache_dir: str | None,
    parallel: int,
    show_progress: bool,
    stream_jsonl: bool,
    watch_seconds: int,
) -> None:
    """Analyse a PR diff for structural risk and AI-likelihood.

    Aggregates ``pr-prep`` (diff + critique + pr-risk) with AI-generated-
    change heuristics, ``.roam/rules.yml`` enforcement, and a verdict
    mapping (INTENTIONAL / SAFE / REVIEW / BLOCK) suitable for posting
    as a single GitHub PR comment.

    \b
    Examples:
      git diff | roam pr-analyze
      roam pr-analyze main..HEAD
      roam pr-analyze --staged --gate            # CI gate
      roam pr-analyze --input pr.diff --json     # automation

    The CLI engine behind Roam Agent Review.
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0
    ensure_index()

    # W607-AA -- substrate-CALL marker plumbing for cmd_pr_analyze. Mirrors the
    # canonical W607 template (latest landed: W607-Y cmd_critique / W607-Z
    # cmd_diff). Each substrate boundary inside the pr-analyze pipeline (diff
    # acquisition, pr-prep fan-out, AI-likelihood scoring, rules-yaml load,
    # rule check, prep-failure inspection, verdict decision, rationale build,
    # reviewers capture, drift apply) gets wrapped in ``_run_check`` so a
    # raise surfaces a structured ``pr_analyze_<phase>_failed:<exc_class>:<detail>``
    # marker on ``_w607aa_warnings_out`` -- the envelope still emits cleanly
    # with whatever signal the remaining substrates produced.
    #
    # The accumulator is intentionally distinct from any pre-existing
    # disclosure channel (e.g. ``rules_warnings`` / ``failed_subcommands``)
    # so the substrate-CALL axis (helper raised before producing its floor
    # value) stays separable from the data-shape axes already surfaced on
    # the envelope. Both feed the same envelope ``warnings_out`` field on
    # emission; ``partial_success`` flips when EITHER bucket is non-empty.
    _w607aa_warnings_out: list[str] = []

    def _run_check(phase, fn, *args, default=None, **kwargs):
        """Run one substrate helper with W607-AA marker emission.

        On a clean call the result is returned as-is. On an uncaught
        exception, surface a ``pr_analyze_<phase>_failed:<exc_class>:<detail>``
        marker via ``_w607aa_warnings_out`` and return *default* -- the
        envelope still emits cleanly with the remaining substrates.
        """
        try:
            return fn(*args, **kwargs)
        except StaleQueryIndexError:
            raise
        except Exception as exc:  # noqa: BLE001 -- top-level disclosure
            _w607aa_warnings_out.append(f"pr_analyze_{phase}_failed:{type(exc).__name__}:{exc}")
            return default

    # W607-BY -- ADDITIVE aggregation-phase plumbing on top of the W607-AA
    # substrate-CALL markers. W607-AA already wrapped the ten substrate-helper
    # boundaries (acquire_diff / capture_pr_prep / compute_ai_likelihood /
    # check_rules / inspect_prep_subcommand_failures / determine_verdict /
    # added_lines_by_file / capture_suggest_reviewers / build_rationale /
    # apply_drift); W607-BY extends marker coverage to the AGGREGATION-PHASE
    # boundaries that W607-AA left unguarded:
    #
    #   - ``score_classify``    -- map the composite pr-analyze verdict
    #                              (INTENTIONAL / SAFE / REVIEW / BLOCK /
    #                              NOCHANGES) onto the internal pr-analyze
    #                              4-tier risk vocabulary
    #                              (``low``/``medium``/``high``/``critical``).
    #                              Default=None drives the
    #                              ``score_classification: "unknown"``
    #                              sentinel (mirror of cmd_pr_risk W607-BU /
    #                              cmd_attest W607-BT score_classify
    #                              pattern).
    #   - ``score_normalize``   -- canonical W631 risk-LEVEL projection
    #                              (``normalize_risk_level`` + ``risk_rank``).
    #                              Pattern 3a discipline -- routes through
    #                              ``normalize_risk_level`` (the W631
    #                              canonical helper) NOT through a separate
    #                              inline severity map. Floors to ``"low"`` /
    #                              rank ``1`` so downstream comparators stay
    #                              non-null.
    #   - ``compute_verdict``   -- augmented verdict text build appending the
    #                              canonical ``(risk_level X)`` suffix
    #                              (LAW 6 standalone-parse). Floor must NOT
    #                              re-format ``risk_level_canonical`` -- the
    #                              same value that tripped the closure would
    #                              re-raise inside the default f-string (W978
    #                              first-hypothesis check: literal "low"
    #                              floor instead).
    #   - ``auto_log``          -- active-run ledger write (silent no-op if
    #                              no run is active, but the underlying
    #                              ``auto_log`` can still raise on HMAC chain
    #                              misshape or filesystem failures).
    #   - ``serialize_envelope`` -- ``json_envelope("pr-analyze", ...)``
    #                              projection.
    #
    # cmd_pr_analyze closes the PR-REVIEW COMPOSER TRIO with cmd_pr_risk
    # (W607-BU) and cmd_diff (W607-BP); all three are W607-plumbed end-to-end
    # on both the substrate-CALL layer AND the aggregation-phase layer.
    #
    # Marker family ``pr_analyze_*`` -- same family as W607-AA (additive,
    # not a separate prefix). Empty bucket -> byte-identical envelope.
    _w607by_warnings_out: list[str] = []

    def _run_check_by(phase: str, fn, *args, default=None, **kwargs):
        """Run one aggregation-phase boundary with W607-BY marker emission.

        Mirror of ``_run_check`` shape (same ``pr_analyze_<phase>_failed:``
        marker family) but writes into ``_w607by_warnings_out`` so the
        additive bucket stays distinguishable in tests + audits.
        """
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 -- top-level disclosure
            _w607by_warnings_out.append(f"pr_analyze_{phase}_failed:{type(exc).__name__}:{exc}")
            return default

    # B7 (C.1.ff) — --watch mode: re-run analysis whenever the working
    # tree's diff hash changes. Useful for live dogfooding during a
    # long refactor session. Ctrl-C exits cleanly.
    if watch_seconds > 0:
        _run_watch_loop(
            watch_seconds=watch_seconds,
            commit_range=commit_range,
            input_file=input_file,
            staged=staged,
            diff_from_pr=diff_from_pr,
        )
        return

    # P.6 — soft warning when --quiet + --json (--json wins, but be explicit).
    if quiet and json_mode:
        click.echo("Warning: --quiet ignored when --json is set (json envelope contains all data).", err=True)

    # P.9 — oversubscription warning when --parallel exceeds CPU count.
    if parallel > 1:
        import os as _os

        cpu = _os.cpu_count() or 1
        if parallel > cpu:
            click.echo(
                f"Warning: --parallel {parallel} > cpu_count {cpu}; oversubscription typically slows batches.",
                err=True,
            )

    # ---- batch mode short-circuits the normal pipeline ----
    if batch_dir:
        _emit_batch(
            ctx,
            batch_dir=batch_dir,
            rules_file=rules_file,
            block_threshold=block_threshold,
            high_callers=high_callers,
            language_override=language_override,
            json_mode=json_mode,
            gate=gate,
            parallel=parallel,
            show_progress=show_progress,
            cache=cache,
            cache_dir=cache_dir,
            stream_jsonl=stream_jsonl,
        )
        return

    _diff_source: list[str] = []
    _diff_fetch_errors: list[str] = []
    diff_text = _run_check(
        "acquire_diff",
        _acquire_diff,
        input_file,
        commit_range,
        staged,
        diff_from_pr=diff_from_pr,
        source_out=_diff_source,
        error_out=_diff_fetch_errors,
        default=None,
    )
    if diff_text is None:
        _diff_fetch_errors.append("diff_failed")
        diff_text = ""

    # Cache lookup — bypasses pr-prep (the slow part) on hit.
    cache_dir_path = Path(cache_dir) if cache_dir else DEFAULT_CACHE_DIR
    rules_path = Path(rules_file) if rules_file else (Path(".roam") / "rules.yml")
    external = _diff_source_is_external(_diff_source)
    empty_external = external and not diff_text.strip()
    index_identity = index_cache_identity() if cache and not _diff_fetch_errors else None
    if index_identity is not None and _serve_from_cache(
        diff_text,
        rules_path,
        block_threshold,
        language_override,
        cache_dir_path,
        json_mode=json_mode,
        quiet=quiet,
        gate=gate,
        token_budget=token_budget,
        index_identity=index_identity,
        external=external,
    ):
        return

    prep_payload = _run_check(
        "capture_pr_prep",
        _capture_pr_prep,
        commit_range,
        high_callers,
        staged=staged,
        diff_text=diff_text,
        diff_is_external=external,
        default={"summary": {}, "error": "capture_pr_prep_w607aa_default"},
    ) or {"summary": {}}
    ai = _run_check(
        "compute_ai_likelihood",
        _compute_ai_likelihood,
        diff_text,
        language_override=language_override,
        default={"score": 0, "signals": {}, "weights": {}},
    ) or {"score": 0, "signals": {}, "weights": {}}

    explicit_rules_path = rules_file is not None  # don't warn about default missing
    try:
        rules, rules_warnings = _load_rules_yaml(rules_path, strict=rules_strict)
    except ValueError as exc:
        # --rules-strict: surface the failure as a CI-friendly gate exit
        click.echo(f"VERDICT: rules-validate FAILED ({exc})", err=True)
        sys.exit(EXIT_GATE_BLOCK)

    # Suppress "missing" warning for the default path — only warn when the
    # user explicitly pointed at a path that doesn't exist.
    if not explicit_rules_path:
        rules_warnings = [w for w in rules_warnings if "not found" not in w]

    rule_violations = (
        _run_check(
            "check_rules",
            _check_rules,
            diff_text,
            rules,
            default=[],
        )
        or []
    )

    summary = prep_payload.get("summary") or {}
    blast_radius = int(summary.get("pr_risk_score") or 0)
    high_severity = int(summary.get("high_severity_findings") or 0)
    pr_prep_error = bool(prep_payload.get("error"))

    # Fix B (Pattern 2 from SYNTHESIS-2026-05-12): inspect the pr-prep
    # envelope for inner subcommand failure/no-changes BEFORE choosing a
    # verdict. Without this, pr-analyze would happily emit SAFE/READY
    # even when its internal `diff` step crashed or had nothing to look at.
    _inspect_result = _run_check(
        "inspect_prep_subcommand_failures",
        _inspect_prep_subcommand_failures,
        prep_payload,
        default=([], None, ""),
    )
    failed_subcommands, prep_state, prep_state_reason = (
        _inspect_result if _inspect_result is not None else ([], None, "")
    )

    # When the user supplied a diff out-of-band (--input / stdin /
    # --diff-from-pr) the working tree may legitimately be clean — but
    # we DO have content to analyse, so the inner "no_changes" signal
    # from pr-prep is not actionable for the user.
    has_diff_text = bool((diff_text or "").strip())
    if prep_state == "no_changes" and has_diff_text:
        prep_state = None
        prep_state_reason = ""
        failed_subcommands = []
    elif empty_external and not _diff_fetch_errors and prep_state is None:
        prep_state = "no_changes"
        prep_state_reason = "the supplied patch contains no changes"

    # W805-MM: when --diff-from-pr was given but the fetch failed (URL invalid
    # or gh command error), override prep_state so the verdict is NOT "NOCHANGES"
    # (indistinguishable from a legitimately-clean tree).  Add diff_source_error
    # to bundle_summary so machine consumers can distinguish a failed fetch from
    # a legitimately-empty diff.
    _diff_fetch_error: str | None = _diff_fetch_errors[0] if _diff_fetch_errors else None
    if _diff_fetch_error:
        prep_state = _diff_fetch_error  # "url_invalid" or "fetch_failed"
        prep_state_reason = f"diff acquisition failed: {_diff_fetch_error}"

    _verdict_result = _run_check(
        "determine_verdict",
        _determine_verdict,
        blast_radius=blast_radius,
        ai_likelihood=ai["score"],
        rule_violations=rule_violations,
        high_severity_findings=high_severity,
        intent=intent or "",
        block_threshold=block_threshold,
        pr_prep_error=pr_prep_error,
        default=("REVIEW", ["pr_analyze_determine_verdict_w607aa_default"]),
    )
    verdict, reasons = (
        _verdict_result if _verdict_result is not None else ("REVIEW", ["pr_analyze_determine_verdict_w607aa_default"])
    )

    # Override the verdict on no-changes / failed-subcommand. We do NOT
    # let the [intentional] marker bypass an empty diff — analysing
    # nothing should never report SAFE.
    if prep_state == "no_changes":
        verdict = "NOCHANGES"
        reasons = [prep_state_reason or "no changes to analyze"]
    elif prep_state in ("diff_failed", "url_invalid", "fetch_failed", "subcommand_failed"):
        if verdict in ("SAFE", "INTENTIONAL"):
            verdict = "REVIEW"
            reasons = []
        reasons = [prep_state_reason] + list(reasons)

    reviewers_payload: dict | None = None
    if with_reviewers:
        _touched_map = (
            _run_check(
                "added_lines_by_file",
                _added_lines_by_file,
                diff_text,
                default={},
            )
            or {}
        )
        touched_files = sorted(_touched_map.keys())
        if touched_files:
            reviewers_payload = _run_check(
                "capture_suggest_reviewers",
                _capture_suggest_reviewers,
                touched_files,
                reviewers_top,
                default=None,
            )

    rationale = _run_check(
        "build_rationale",
        _build_rationale,
        verdict=verdict,
        blast_radius=blast_radius,
        ai=ai,
        rule_violations=rule_violations,
        high_severity_findings=high_severity,
        reasons=reasons,
        intent=intent or "",
        reviewers_payload=reviewers_payload,
        prep_payload=prep_payload,
        default={"summary_text": "", "concerns": [], "next_steps": []},
    ) or {"summary_text": "", "concerns": [], "next_steps": []}

    bundle_summary: dict = {
        "verdict": verdict,
        # Legacy consumers treat blast_radius as the composite score.
        "blast_radius": summary.get("pr_risk_score"),
        "blast_radius_definition": "pr_risk_score_0_to_100",
        "pr_risk_score": summary.get("pr_risk_score"),
        "blast_radius_pct": (prep_payload.get("pr_risk") or {}).get("blast_radius_pct"),
        "ai_likelihood": ai["score"],
        "rule_violations": len(rule_violations),
        "high_severity_critique": high_severity,
        "reasons": reasons,
    }
    # Fix B (Pattern 2): expose the aggregated state and failed-subcommands
    # list so downstream consumers (PR bot, CI gate) can distinguish
    # "we found no risk" from "we couldn't compute one of the inputs".
    if prep_state:
        bundle_summary["state"] = prep_state
        # partial_success is True when ANY subcommand failed or no-changes:
        # the analysis is structurally incomplete in either case.
        bundle_summary["partial_success"] = prep_state != "no_changes" or verdict == "NOCHANGES"
    if failed_subcommands:
        bundle_summary["failed_subcommands"] = list(failed_subcommands)
    # W805-MM: surface the diff-from-pr fetch failure so machine consumers can
    # distinguish a failed fetch from a legitimately-empty diff.
    if _diff_fetch_error:
        bundle_summary["diff_source_error"] = _diff_fetch_error
        bundle_summary["diff_source"] = _diff_source[0] if _diff_source else "unknown"

    bundle = {
        "summary": bundle_summary,
        "rationale": rationale,
        "pr_prep": prep_payload,
        "ai_likelihood": ai,
        "rule_violations": rule_violations,
        "rules_loaded": len(rules),
        "rules_path": str(rules_path) if rules_path.exists() else None,
        "rules_warnings": rules_warnings,
        "intent": intent,
        "reviewers": reviewers_payload,
    }
    if failed_subcommands:
        bundle["failed_subcommands"] = list(failed_subcommands)

    # External patches can have no applicable local checks. Their index
    # observation still matters even when no individual check failed.
    index_meta, degraded = strongest_index_metadata([prep_payload])
    if degraded:
        _qualify_safe_verdict(bundle, index_meta["index_state"])
        verdict, reasons = bundle_summary["verdict"], bundle_summary["reasons"]

    # --- Baseline drift detection -----------------------------------------
    base_path = Path(baseline_path) if baseline_path else DEFAULT_BASELINE_PATH
    _drift_result = _run_check(
        "apply_drift",
        _apply_drift,
        bundle,
        base_path,
        verdict,
        reasons,
        default=(verdict, reasons),
    )
    verdict, reasons = _drift_result if _drift_result is not None else (verdict, reasons)

    if save_baseline:
        # Save AFTER drift logic so saved envelope reflects the post-drift verdict
        try:
            _save_baseline(base_path, bundle)
            bundle["baseline_saved"] = str(base_path)
        except OSError as exc:
            bundle["baseline_save_error"] = str(exc)

    if index_identity is not None:
        root = find_project_root()
        freshness = project_index_freshness(root, required=True)
        if freshness is not None and index_identity == index_cache_identity(root):
            cache_save_key = _cache_key(
                _CacheKeyInputs(diff_text, rules_path, block_threshold, language_override, external),
                index_identity=index_identity,
            )
            bundle["_meta"] = {
                "index_state": freshness.state,
                "index_changed_files": freshness.changed_files,
                "index_state_reason": freshness.reason,
            }
            _save_cache(cache_dir_path, cache_save_key, bundle)
            bundle["_meta"]["cache_saved_to"] = str(_cache_path(cache_dir_path, cache_save_key))

    if audit_trail:
        trail_path = Path(audit_trail_path) if audit_trail_path else DEFAULT_AUDIT_TRAIL_PATH
        verdict, reasons = _emit_audit_trail(
            bundle,
            trail_path,
            diff_text,
            intent,
            reviewers_payload,
            verdict,
            reasons,
        )
        # C.1.zz — Auto-run conformance check on the freshly-appended trail.
        # Surfaces "compliance posture is dropping" without a separate command.
        # Advisory only: never block on the conformance computation itself.
        _run_conformance_check_inline(bundle, trail_path)

    # W607-BY -- score_classify boundary. Map the composite pr-analyze
    # verdict (INTENTIONAL / SAFE / REVIEW / BLOCK / NOCHANGES) onto the
    # internal 4-tier risk vocabulary (low/medium/high/critical). The
    # bucketing logic is wrapped in ``_run_check_by`` so a future
    # closed-enum verdict refactor surfaces a marker rather than crashing
    # the envelope. Floors to ``None`` so the
    # ``score_classification: "unknown"`` sentinel disambiguates a degraded
    # outcome from a real ``"low"`` classification (mirror of cmd_pr_risk
    # W607-BU / cmd_attest W607-BT score_classify pattern).
    def _classify_pr_analyze_level(_verdict: str) -> str:
        if _verdict == "BLOCK":
            return "critical"
        if _verdict == "REVIEW":
            return "high"
        if _verdict in ("INTENTIONAL", "NOCHANGES"):
            return "low"
        # SAFE + any unknown verdict floors to ``low`` -- the W531 CI-safety
        # lesson: a typo'd / new verdict label MUST NOT promote a finding
        # into a CI-failing rank.
        return "low"

    _by_score_probe = _run_check_by(
        "score_classify",
        _classify_pr_analyze_level,
        verdict,
        default=None,
    )
    # When the BY probe raised (None floor), mark classification unknown.
    # Clean path -> classification is "classified". This sentinel rides
    # the summary block below alongside the canonical ``"low"`` floor.
    _score_classification_state = "unknown" if _by_score_probe is None else "classified"
    # Use the BY probe result when clean; on raise fall back to the
    # CI-safety floor ("low" per the W531 lesson).
    _pr_analyze_domain_level = _by_score_probe if _by_score_probe is not None else "low"

    # W607-BY -- score_normalize boundary. Wraps the canonical W631
    # ``normalize_risk_level`` + ``risk_rank`` projections so a future
    # signature change / closed-enum vocabulary drift surfaces a marker
    # rather than crashing the envelope. Floors to ``"low"`` / rank ``1`` so
    # downstream comparators stay non-null. Pattern 3a discipline: route
    # through ``normalize_risk_level`` (the W631 canonical helper) -- NOT
    # through a separate inline severity map.
    risk_level_canonical = _run_check_by(
        "score_normalize",
        lambda _level: normalize_risk_level(_level) or "low",
        _pr_analyze_domain_level,
        default="low",
    )
    risk_rank_int = _run_check_by(
        "score_normalize",
        risk_rank,
        risk_level_canonical,
        default=1,
    )

    # W607-BY -- compute_verdict boundary. Wraps the canonical augmented
    # verdict text build appending the canonical ``(risk_level X)`` suffix
    # (LAW 6 standalone-parse). Floor must NOT re-format
    # ``risk_level_canonical`` -- the same value that tripped the closure
    # (e.g. a __format__-raising sentinel under test) would re-raise inside
    # the default f-string. Use a literal "low" floor instead (LAW 6 still
    # holds: the line works standalone; the W631 floor is "low"). W978
    # first-hypothesis discipline mirror of cmd_pr_risk W607-BU /
    # cmd_attest W607-BT.
    def _build_augmented_verdict() -> str:
        return f"{verdict} (risk_level {risk_level_canonical})"

    augmented_verdict = _run_check_by(
        "compute_verdict",
        _build_augmented_verdict,
        default="pr-analyze completed (risk_level low)",
    )

    # W607-AA + W607-BY -- thread substrate-CALL markers AND aggregation-
    # phase markers onto BOTH summary.warnings_out and the top-level
    # envelope.warnings_out so consumers that read either surface see the
    # disclosure channel. ``partial_success`` flips when EITHER bucket is
    # non-empty -- mirrors the W607-BU / W607-BT bucket-merge pattern.
    # Both buckets share the ``pr_analyze_*`` marker family; the additive
    # W607-BY bucket stays distinguishable in tests + audits via its
    # phase names (score_classify / score_normalize / compute_verdict /
    # auto_log / serialize_envelope).
    _combined_warnings_out: list[str] = list(_w607aa_warnings_out) + list(_w607by_warnings_out)
    # Surface the augmented verdict (W607-BY compute_verdict) on the
    # summary block + the W641 canonical risk-LEVEL projection. The
    # W607-BY ``score_classification`` sentinel rides the summary too,
    # disambiguating degraded outcomes (`"unknown"`) from real
    # classifications (`"classified"`).
    bundle_summary["verdict"] = augmented_verdict
    # Machine-readable mirror of the bare verdict token, so consumers do not
    # have to string-parse the human sentence above. Same mirror discipline as
    # ``risk_level_canonical`` / ``risk_rank`` below. Derived THROUGH the
    # canonical sentence rather than from the ``verdict`` local, so the key is
    # absent exactly when the sentence is the degraded W607-BY floor -- a
    # consumer that reads ``verdict_code`` inherits the same fail-closed
    # behaviour as one that regex-matches ``verdict``.
    _verdict_code = parse_verdict_sentence(augmented_verdict)
    if _verdict_code is not None:
        bundle_summary["verdict_code"] = _verdict_code
    bundle_summary["risk_level_canonical"] = risk_level_canonical
    bundle_summary["risk_rank"] = risk_rank_int
    bundle_summary["score_classification"] = _score_classification_state
    # Top-level mirrors of summary.risk_level_canonical / summary.risk_rank
    # so consumers that read the top-level envelope head (without
    # descending into ``summary``) see the canonical bucket. Mirror of the
    # W641-followup contract across the risk-LEVEL emitter family.
    bundle["risk_level_canonical"] = risk_level_canonical
    bundle["risk_rank"] = risk_rank_int
    if _combined_warnings_out:
        bundle_summary["warnings_out"] = list(_combined_warnings_out)
        bundle_summary["partial_success"] = True
        bundle["warnings_out"] = list(_combined_warnings_out)

    # W607-BY -- serialize_envelope boundary. Wraps the envelope
    # serialization itself. A downstream schema-shape refactor that breaks
    # ``json_envelope("pr-analyze", ...)`` would otherwise crash AFTER all
    # substrate + aggregation signals were already gathered. Floor to a
    # minimal envelope stub so consumers still receive a parseable JSON
    # object with the marker attached + the canonical command name.
    # Mirror of cmd_pr_risk's W607-BU / cmd_attest's W607-BT / cmd_diff's
    # W607-BP serialize_envelope floor pattern.
    _envelope_floor: dict = {
        "command": "pr-analyze",
        "schema_version": ENVELOPE_SCHEMA_VERSION,
        "summary": {
            "verdict": augmented_verdict,
            "partial_success": True,
            "warnings_out": list(_combined_warnings_out),
        },
        "warnings_out": list(_combined_warnings_out),
    }
    pr_analyze_envelope = _run_check_by(
        "serialize_envelope",
        json_envelope,
        "pr-analyze",
        default=_envelope_floor,
        budget=token_budget,
        **bundle,
    )
    # W607-BY -- if ``serialize_envelope`` raised AFTER the combined
    # bucket was already snapshotted, the new
    # ``pr_analyze_serialize_envelope_failed:`` marker was appended to
    # ``_w607by_warnings_out`` and the floor stub carries only the old
    # combined list. Rebuild the floor stub's warnings_out so the new
    # marker reaches the JSON output. Clean path -> envelope is the real
    # json_envelope return value, no rebuild needed.
    if pr_analyze_envelope is _envelope_floor and _w607by_warnings_out:
        _combined_warnings_out = list(_w607aa_warnings_out) + list(_w607by_warnings_out)
        _envelope_floor["summary"]["warnings_out"] = list(_combined_warnings_out)
        _envelope_floor["warnings_out"] = list(_combined_warnings_out)
        pr_analyze_envelope = _envelope_floor

    # W607-BY -- auto_log boundary. Silent no-op if no active run; the
    # wrap surfaces HMAC chain-misshape / filesystem failures as
    # ``pr_analyze_auto_log_failed:...`` markers instead of crashing the
    # envelope after it was already built. Mirror of cmd_pr_risk's
    # W607-BU / cmd_attest's W607-BT / cmd_diff's W607-BP auto_log pattern.
    _run_check_by(
        "auto_log",
        auto_log,
        pr_analyze_envelope,
        action="pr-analyze",
        target=commit_range or intent or "",
        default=None,
    )
    # W607-BY -- if ``auto_log`` raised, rebuild the envelope so the
    # marker reaches the JSON output. Empty bucket (clean auto_log) ->
    # envelope stays byte-identical to the version already built above.
    _existing_summary_wo = bundle_summary.get("warnings_out") or []
    if _w607by_warnings_out and not any(m.startswith("pr_analyze_auto_log_failed:") for m in _existing_summary_wo):
        _combined_warnings_out = list(_w607aa_warnings_out) + list(_w607by_warnings_out)
        bundle_summary["warnings_out"] = list(_combined_warnings_out)
        bundle_summary["partial_success"] = True
        bundle["warnings_out"] = list(_combined_warnings_out)
        pr_analyze_envelope = _run_check_by(
            "serialize_envelope",
            json_envelope,
            "pr-analyze",
            default=_envelope_floor,
            budget=token_budget,
            **bundle,
        )
    if json_mode:
        click.echo(to_json(pr_analyze_envelope))
    elif quiet:
        echo_text_warnings(list(_w607aa_warnings_out) + list(_w607by_warnings_out))
        # CI-friendly mode: 1-line summary + reason if any. No tables, no breakdowns.
        click.echo(
            f"VERDICT: {verdict} (pr-risk {_risk_text(bundle_summary)}, ai {ai['score']}, rules {len(rule_violations)})"
        )
    else:
        echo_text_warnings(list(_w607aa_warnings_out) + list(_w607by_warnings_out))
        click.echo(f"VERDICT: {verdict}")
        click.echo()
        click.echo(f"  pr-risk:         {_risk_text(bundle_summary)}")
        if bundle_summary["blast_radius_pct"] is not None:
            click.echo(f"  blast radius:    {bundle_summary['blast_radius_pct']}%")
        click.echo(f"  ai-likelihood:   {ai['score']}/100")
        click.echo(f"  rule violations: {len(rule_violations)}")
        click.echo(f"  critique high:   {high_severity}")
        if rules:
            click.echo(f"  rules loaded:    {len(rules)} from {rules_path}")
        # C.1.zz — surface the conformance posture inline when --audit-trail was used.
        conf = (bundle.get("audit_trail") or {}).get("conformance") or {}
        if conf:
            score = conf.get("score", 0)
            passed = conf.get("checks_passed", 0)
            total = conf.get("checks_total", 6)
            warn = " (warning: dropped below 100)" if score < 100 else ""
            click.echo(f"  conformance:     {score}/100 ({passed}/{total} Article 12 checks){warn}")
        if rules_warnings:
            click.echo()
            click.echo(f"Rules warnings ({len(rules_warnings)}):")
            for w in rules_warnings[:5]:
                click.echo(f"  - {w}")
            if len(rules_warnings) > 5:
                click.echo(f"  ... and {len(rules_warnings) - 5} more")
            click.echo("  Tip: run `roam rules-validate` to lint the rule file before next push.")
        if reasons:
            click.echo()
            click.echo("Reasons:")
            for r in reasons:
                click.echo(f"  - {r}")
        # Polish: when BLOCK without intent, hint at the conscious-bypass syntax.
        if verdict == "BLOCK" and not (intent and _INTENTIONAL_RE.search(intent)):
            click.echo()
            click.echo(
                "Tip: if this BLOCK is conscious, re-run with "
                '`--intent "[intentional] <reason>"` to bypass the gate (audit trail still records it).'
            )
        if rule_violations:
            click.echo()
            click.echo("Rule violations:")
            for v in rule_violations[:5]:
                click.echo(f"  [{v['severity']}] {v['rule_id']}: {v['file']} -> {v['matched_import']}")
            if len(rule_violations) > 5:
                click.echo(f"  ... and {len(rule_violations) - 5} more (use --json for full list)")
        if ai["score"] >= 50:
            signals = ai.get("signals", {}) or {}
            weights = ai.get("weights", {}) or {}
            top_signals = sorted(signals.items(), key=lambda kv: -kv[1])[:3]
            if top_signals:
                click.echo()
                click.echo("Top AI-likelihood signals (signal -> weighted contribution):")
                for name, val in top_signals:
                    w = weights.get(name, 0)
                    contribution = val * w
                    click.echo(f"  {name}: {val}/100  ->  {contribution:.1f} pts (x{w:.2f} weight)")

        if explain:
            click.echo()
            click.echo("RATIONALE")
            click.echo("---------")
            click.echo(rationale["summary_text"])
            if rationale["concerns"]:
                click.echo()
                click.echo("Concerns:")
                for i, c in enumerate(rationale["concerns"], 1):
                    label = c["concern"]
                    if c.get("score") is not None:
                        label += f" ({c['score']}/100)"
                    click.echo(f"  {i}. {label}")
                    click.echo(f"     {c['evidence']}")
            if rationale["next_steps"]:
                click.echo()
                click.echo("Next steps:")
                for step in rationale["next_steps"]:
                    click.echo(f"  - {step}")

    # W1468: a gate may not authorize on a diff it could not read. BLOCK is
    # the risk answer; ``diff_failed`` is the absence of one, and exiting 0
    # there published "there is nothing to gate" about a substrate failure.
    if gate and (verdict == "BLOCK" or prep_state in ("diff_failed", "fetch_failed", "url_invalid")):
        sys.exit(EXIT_GATE_BLOCK)


# Back-compat for direct imports and the lazy CLI registry. The Click command
# name remains ``pr-analyze``; this alias is a command object, not a duplicate
# function symbol.
pr_analyze = pr_analyze_command
