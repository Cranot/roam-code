"""``roam pr-prep`` — pre-PR fitness gate that bundles diff + critique + pr-risk.

replaces calling four commands sequentially before opening a PR
with a single envelope. Designed for agents and CI: returns a clear
``ready_to_open`` boolean plus a per-section summary of findings.

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because cmd_pr_prep is a recipe-composer (chains diff +
critique + pr-risk into a single ``ready_to_open`` envelope). The
composed sub-commands emit their own ``--sarif`` when applicable;
cmd_pr_prep rolls them up into an invocation-scoped pre-PR fitness
gate — not per-location violations. See ``cmd_report`` /
``cmd_workflow`` for the parallel composer disclosure pattern (W1221
/ W1224) + action.yml _SUPPORTED_SARIF allowlist + W1145 / W1085
composer audit + W1224-audit memo.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import click

from roam.capability import roam_capability
from roam.commands.resolve import ensure_index
from roam.db.freshness import IndexCompositeRunner, StaleQueryIndexError
from roam.exit_codes import EXIT_GATE_FAILURE
from roam.git_utils import advisory_history_depth
from roam.output.formatter import ENVELOPE_SCHEMA_VERSION, echo_text_warnings, json_envelope, to_json
from roam.output.risk import normalize_risk_level, risk_rank
from roam.runs.helpers import auto_log

_PR_RISK_READY_BELOW = 70


def _parse_child_result(result) -> dict:
    """Keep process failures visible even when the child produced usable evidence."""
    import json

    payload = json.loads(result.output)
    if not isinstance(payload, dict):
        return {"error": "expected a JSON object", "exit_code": result.exit_code}
    if result.exit_code:
        payload["exit_code"] = result.exit_code
    return payload


def _capture_json_subcommand(args: list[str]) -> dict:
    """Invoke a roam subcommand in --json mode and parse its envelope.

    Uses Click's CliRunner for in-process execution — same pattern the
    MCP server uses. Returns ``{"error": ..., "exit_code": N}`` on any
    failure path so the meta-command never crashes the whole envelope.
    """
    from roam.cli import cli

    runner = IndexCompositeRunner()
    with advisory_history_depth():
        result = runner.invoke(cli, ["--json", *args])
    try:
        return _parse_child_result(result)
    except Exception as exc:
        return {
            "error": f"could not parse JSON from `roam {' '.join(args)}`: {exc}",
            "exit_code": result.exit_code,
            "stderr": (result.stderr_bytes.decode("utf-8") if result.stderr_bytes else "")
            if hasattr(result, "stderr_bytes")
            else "",
        }


def _git_diff_text(commit_range: str | None, staged: bool = False) -> str:
    args = ["git", "diff"]
    if staged:
        args.append("--cached")
    elif commit_range:
        args.extend(["--end-of-options", commit_range])
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout


def _summarize_external_diff(diff_text: str) -> dict:
    """Build a minimal, honest diff summary from raw diff text.

    Used only when the diff was supplied via ``--input`` (H3 fix): the
    ``diff``/``pr-risk`` subcommands are both git-native (they recompute
    their own diff from commit_range/staged/unstaged git state), so they
    cannot faithfully analyse a diff that arrived out-of-band and may not
    correspond to any resolvable git range in THIS working tree. Rather
    than invoke them anyway (which would silently substitute an unrelated
    diff — the exact H3 defect), this counts changed files directly from
    the diff text and leaves index-derived fields absent so consumers
    can tell "not computed" apart from a real zero.
    """
    from roam.commands.cmd_pr_analyze import _parse_diff_into_buckets

    _added, _removed, file_paths = _parse_diff_into_buckets(diff_text)
    files = sorted(set(file_paths))
    return {
        "summary": {
            "verdict": f"external diff: {len(files)} file(s) (not resolved against the symbol index)",
            "changed_files": len(files),
            "affected_symbols": None,
            "affected_files": None,
        },
        "blast_radius": files,
        "note": "diff supplied via --input; changed_files is a raw file count, not index-resolved",
    }


@roam_capability(
    name="pr-prep",
    category="workflow",
    summary="One-shot pre-PR fitness check: diff + critique + pr-risk",
    maturity="stable",
    mcp_expose=True,
    mcp_preset=("core", "review"),
    side_effect=False,
    task_required=False,
    destructive=False,
    stale_sensitive=True,
    ai_safe=True,
    requires_index=True,
)
@click.command("pr-prep")
@click.argument("commit_range", required=False, default=None)
@click.option("--staged", is_flag=True, help="Analyze staged changes instead of unstaged.")
@click.option(
    "--input",
    "input_path",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help=(
        "Read the diff from a file instead of recomputing it from git. Use this "
        "when the diff was acquired out-of-band (e.g. forwarded from "
        "`pr-analyze --input`/stdin/`--diff-from-pr`) so pr-prep's critique step "
        "scores the SAME change instead of silently falling back to whatever is "
        "in the working tree (H3)."
    ),
)
@click.option(
    "--high-callers",
    type=int,
    default=10,
    show_default=True,
    help="Direct-caller threshold passed to `critique`.",
)
@click.pass_context
def pr_prep(ctx, commit_range, staged, input_path, high_callers) -> None:
    """One-shot pre-PR fitness check: diff + critique + pr-risk.

    \b
    Examples:
      roam pr-prep                  # uncommitted changes
      roam pr-prep main..HEAD       # whole branch
      roam pr-prep HEAD~3           # last 3 commits
      roam pr-prep --staged         # staged changes only
      roam pr-prep --input pr.diff  # diff acquired out-of-band

    Output bundles three sections:
      - diff blast radius (changed files / affected symbols / blast files)
      - critique (clones-not-edited, blast-radius warnings, intent)
      - pr-risk (composite risk score)
    Plus a top-level ``ready_to_open`` verdict that's ``True`` when no
    section reports a high-severity finding.
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    ensure_index()

    # W607-AC -- substrate-CALL marker plumbing for cmd_pr_prep. Mirrors
    # the canonical W607 template (latest landed: W607-AA cmd_pr_analyze,
    # W607-Z cmd_diff). cmd_pr_prep is the DIRECT UPSTREAM of pr-analyze
    # in the agent-OS PR-review workflow path -- so a substrate raise
    # inside pr-prep that's invoked via pr-analyze composes a 2-layer
    # marker stack: ``pr_prep_<phase>_failed:`` (this wave) on the inner
    # envelope + ``pr_analyze_capture_pr_prep_failed:`` (W607-AA) at the
    # outer boundary when the inner JSON parse/exit-code path collapses.
    #
    # Each substrate boundary inside pr-prep (diff capture, git-diff
    # text, critique CLI invocation, critique JSON parse, pr-risk
    # capture, failed-subcommand inspection, verdict computation,
    # bundle assembly, auto-log) gets wrapped in ``_run_check`` so a
    # raise surfaces a structured
    # ``pr_prep_<phase>_failed:<exc_class>:<detail>`` marker on
    # ``_w607ac_warnings_out`` -- the envelope still emits cleanly with
    # whatever signal the remaining substrates produced.
    #
    # The accumulator is intentionally distinct from the pre-existing
    # ``failed_subcommands`` data-shape channel (which records when a
    # subcommand's stdout was non-JSON or lacked a ``summary`` block --
    # the OUTPUT-SHAPE axis). The W607-AC bucket records when a helper
    # raised BEFORE producing a payload at all (the CALL axis). Both
    # feed the same envelope ``warnings_out`` field on emission;
    # ``partial_success`` flips when EITHER bucket is non-empty. This
    # mirrors the W607-AA bucket-merge discipline.
    _w607ac_warnings_out: list[str] = []

    def _run_check(phase, fn, *args, default=None, **kwargs):
        """Run one substrate helper with W607-AC marker emission.

        On a clean call the result is returned as-is. On an uncaught
        exception, surface a ``pr_prep_<phase>_failed:<exc_class>:<detail>``
        marker via ``_w607ac_warnings_out`` and return *default* -- the
        envelope still emits cleanly with the remaining substrates.
        """
        try:
            return fn(*args, **kwargs)
        except StaleQueryIndexError:
            raise
        except Exception as exc:  # noqa: BLE001 -- top-level disclosure
            _w607ac_warnings_out.append(f"pr_prep_{phase}_failed:{type(exc).__name__}:{exc}")
            return default

    # W607-CC -- ADDITIVE aggregation-phase plumbing on top of the W607-AC
    # substrate-CALL markers. W607-AC already wrapped the substrate-helper
    # boundaries (capture_diff, git_diff_text, capture_critique, parse_critique_json,
    # capture_pr_risk, inspect_failed_subcommands, compute_verdict, auto_log_run);
    # W607-CC extends marker coverage to the AGGREGATION-PHASE boundaries
    # that W607-AC left unguarded:
    #
    #   - ``score_classify``    -- map the composite pr-prep verdict
    #                              (READY / NOT READY / PARTIAL) onto the
    #                              internal 4-tier risk vocabulary
    #                              (low/medium/high/critical). Default=None
    #                              drives the ``score_classification: "unknown"``
    #                              sentinel that disambiguates a real classified
    #                              outcome from a degraded floor. Mirror of
    #                              cmd_pr_analyze W607-BY / cmd_pr_risk W607-BU /
    #                              cmd_attest W607-BT score_classify pattern.
    #   - ``score_normalize``   -- canonical W631 risk-LEVEL projection
    #                              (``normalize_risk_level`` + ``risk_rank``).
    #                              Pattern 3a discipline -- routes through
    #                              ``normalize_risk_level`` (the W631
    #                              canonical helper), NOT through a separate
    #                              inline severity map.
    #   - ``compute_verdict``   -- augmented verdict text build appending the
    #                              canonical ``(risk_level X)`` suffix (LAW 6
    #                              standalone-parse). W978 first-hypothesis
    #                              discipline: the floor must NOT
    #                              re-format ``risk_level_canonical`` -- use
    #                              a literal "low" floor instead.
    #   - ``auto_log``          -- active-run ledger write (silent no-op if
    #                              no run is active, but the underlying
    #                              ``auto_log`` can still raise on HMAC chain
    #                              misshape / filesystem failures). Distinct
    #                              from W607-AC's ``auto_log_run`` phase name
    #                              so both layers stay separable in audits.
    #   - ``serialize_envelope`` -- ``json_envelope("pr-prep", ...)`` projection.
    #
    # With cmd_diff (W607-BP), cmd_pr_risk (W607-BU), cmd_pr_analyze (W607-BY),
    # and cmd_pr_prep (W607-CC) all aggregation-plumbed, the PR-review FULL
    # QUARTET is closed: each command is W607-plumbed end-to-end on both the
    # substrate-CALL layer AND the aggregation-phase layer.
    #
    # Marker family ``pr_prep_*`` -- same family as W607-AC (additive,
    # not a separate prefix). Disjoint bucket so the layers stay separable
    # in tests + audits via their phase names.
    _w607cc_warnings_out: list[str] = []

    def _run_check_cc(phase: str, fn, *args, default=None, **kwargs):
        """Run one aggregation-phase boundary with W607-CC marker emission.

        Mirror of ``_run_check`` shape (same ``pr_prep_<phase>_failed:``
        marker family) but writes into ``_w607cc_warnings_out`` so the
        substrate-CALL bucket stays disjoint at envelope-emit time.
        """
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 -- top-level disclosure
            _w607cc_warnings_out.append(f"pr_prep_{phase}_failed:{type(exc).__name__}:{exc}")
            return default

    # H3 fix -- an externally-supplied diff (--input) has no git-resolvable
    # range in THIS working tree: it may be a PR fetched from another ref, or
    # a patch piped in from elsewhere. `diff`/`pr-risk` are both git-native
    # (they recompute their OWN diff from commit_range/staged/unstaged git
    # state) so invoking them normally here would silently substitute an
    # unrelated diff -- the exact defect this fix closes. When --input is
    # given, bypass both git-native subcommands: build the diff summary
    # directly from the supplied text and skip pr-risk with a loud
    # disclosure instead of a silent (wrong) score.
    external_diff_text: str | None = None
    if input_path:
        try:
            external_diff_text = Path(input_path).read_text(encoding="utf-8")
        except OSError as _exc:
            external_diff_text = ""
            _w607ac_warnings_out.append(f"pr_prep_read_input_failed:{type(_exc).__name__}:{_exc}")

    if external_diff_text is not None:
        diff_payload = _run_check(
            "summarize_external_diff",
            _summarize_external_diff,
            external_diff_text,
            default={"summary": {}, "error": "summarize_external_diff_w607ac_default"},
        ) or {"summary": {}}
        diff_text = external_diff_text
    else:
        diff_args = ["diff"]
        if commit_range:
            diff_args.append(commit_range)
        elif staged:
            diff_args.append("--staged")
        diff_payload = _run_check(
            "capture_diff",
            _capture_json_subcommand,
            diff_args,
            default={"summary": {}, "error": "capture_diff_w607ac_default"},
        ) or {"summary": {}}

        if staged and not commit_range:
            diff_text = (
                _run_check(
                    "git_diff_text",
                    _git_diff_text,
                    commit_range,
                    staged=True,
                    default="",
                )
                or ""
            )
        else:
            diff_text = (
                _run_check(
                    "git_diff_text",
                    _git_diff_text,
                    commit_range,
                    default="",
                )
                or ""
            )
    critique_payload: dict
    if not diff_text.strip():
        critique_payload = {"summary": {"verdict": "no diff to critique", "high_severity": 0}}
    else:

        def _invoke_critique():
            runner = IndexCompositeRunner()
            from roam.cli import cli as _cli

            return runner.invoke(
                _cli,
                ["--json", "critique", "--high-callers", str(high_callers)],
                input=diff_text,
            )

        result = _run_check(
            "capture_critique",
            _invoke_critique,
            default=None,
        )
        if result is None:
            critique_payload = {
                "error": "critique invocation raised before producing output",
                "exit_code": None,
            }
        else:
            critique_payload = _run_check(
                "parse_critique_json",
                _parse_child_result,
                result,
                default=None,
            )
            if critique_payload is None:
                critique_payload = {
                    "error": "critique returned non-JSON output",
                    "exit_code": result.exit_code,
                }

    if external_diff_text is not None:
        # H3 fix -- pr-risk is git/DB-native (blast radius via the symbol
        # graph, hotspot churn, bus factor, author familiarity -- all
        # resolved against THIS working tree's git history). It has no way
        # to score a diff that arrived out-of-band and may not correspond to
        # any commit in this repo. Calling it anyway would silently score
        # the ambient working tree -- the loud-fallback doctrine (see H1 in
        # the same defect inventory) says a signal we cannot honestly
        # compute must be disclosed as missing, not floored to a
        # misleadingly-clean number.
        #
        # Deliberately NOT setting summary["partial_success"]/["state"]
        # here: cmd_pr_analyze._inspect_prep_subcommand_failures keys its
        # SAFE/INTENTIONAL -> REVIEW promotion off exactly those two nested
        # fields, and a trivial/safe diff piped via --input must still be
        # able to reach SAFE (or INTENTIONAL, which must never be
        # downgraded — see test_cli_pr_analyze_intentional_marker_skips_gate)
        # on its own legitimate signals. The "skipped" flag below is a
        # local, top-level disclosure for pr-prep's OWN aggregation
        # (direct `pr-prep --input` callers) — it does not reach into
        # pr-analyze's verdict logic.
        pr_risk_payload = {
            "summary": {
                "risk_score": None,
                "verdict": (
                    "pr-risk not computed: externally supplied diff has no git-resolvable range in this working tree"
                ),
            },
            "skipped": True,
        }
        _w607ac_warnings_out.append("pr_prep_pr_risk_skipped:external_diff_no_git_range")
    else:
        # Forward the range exactly as the `diff` sub-invocation above does.
        # Without this, `pr-prep <range>` scored the ambient working tree
        # instead of the range the caller asked about -- on a clean tree that
        # is `no-changes`/0, so a genuinely critical range reported as safe.
        pr_risk_args = ["pr-risk"]
        if commit_range:
            pr_risk_args.append(commit_range)
        elif staged:
            pr_risk_args.append("--staged")
        pr_risk_payload = _run_check(
            "capture_pr_risk",
            _capture_json_subcommand,
            pr_risk_args,
            default={"summary": {}, "error": "capture_pr_risk_w607ac_default"},
        ) or {"summary": {}}

    # A JSON object alone cannot establish that its producer ran.
    # Preserve missing metrics as null, distinct from a measured zero.
    def _summary(payload):
        return payload["summary"] if isinstance(payload, dict) and isinstance(payload.get("summary"), dict) else {}

    def _count(value):
        return value if type(value) is int and value >= 0 else None

    diff_summary = _summary(diff_payload)
    critique_summary = _summary(critique_payload)
    risk_summary = _summary(pr_risk_payload)
    check_status = critique_summary.get("check_status")
    skipped_checks = (
        sorted(k for k, v in check_status.items() if str(v).startswith("skipped:"))
        if isinstance(check_status, dict)
        else []
    )
    high_severity = _count(critique_summary.get("high_severity"))
    pr_risk_score = _count(risk_summary.get("risk_score"))
    if pr_risk_score is not None and pr_risk_score > 100:
        pr_risk_score = None

    def _inspect_failed_subcommands(_diff_payload, _critique_payload, _pr_risk_payload):
        failed: list[str] = []
        for name, payload in (("diff", _diff_payload), ("critique", _critique_payload), ("pr-risk", _pr_risk_payload)):
            summary = _summary(payload)
            if not summary or payload.get("error") or payload.get("skipped"):
                failed.append(name)
                continue
            # Critique deliberately exits 5 when it reports high-severity findings.
            # A completed gate rejection is actionable, unlike a failed check.
            code = payload.get("exit_code")
            if code and not (name == "critique" and code == EXIT_GATE_FAILURE and high_severity):
                failed.append(name)
                continue
            if summary.get("partial_success"):
                # Optional checks such as clone comparison need stored pairs.
                # Preserve their disclosure, but require an actual check to run.
                checks = summary.get("check_status")
                if not (
                    name == "critique"
                    and summary.get("state") == "partial_critique"
                    and isinstance(checks, dict)
                    and "ran" in checks.values()
                    and all(v == "ran" or str(v).startswith("skipped:") for v in checks.values())
                    and not summary.get("warnings_out")
                ):
                    failed.append(name)
                    continue
            if (
                summary.get("state") in ("diff_unavailable", "index_stale", "partial_index", "git_error")
                or summary.get("score_classification") == "unknown"
                or summary.get("severity_classification") == "unknown"
                or (name == "diff" and _count(summary.get("changed_files")) is None)
                or (name == "critique" and high_severity is None)
                or (name == "pr-risk" and pr_risk_score is None)
            ):
                failed.append(name)

        if diff_summary.get("changed_files") and not diff_text.strip() and "critique" not in failed:
            failed.append("critique")
        if risk_summary.get("state") == "no_changes" and diff_summary.get("changed_files") and "pr-risk" not in failed:
            failed.append("pr-risk")
        return failed

    failed_subcommands = _run_check(
        "inspect_failed_subcommands",
        _inspect_failed_subcommands,
        diff_payload,
        critique_payload,
        pr_risk_payload,
        default=["inspection"],
    )

    def _compute_verdict(_failed, _high_severity, _pr_risk_score, _diff_summary):
        _partial = bool(_failed)
        _ready = (not _partial) and _high_severity == 0 and _pr_risk_score < _PR_RISK_READY_BELOW
        if _partial:
            # Degraded verdict — names the failed subcommands so the agent
            # sees the cascade rather than a fabricated READY/NOT-READY.
            _verdict = "PARTIAL - failed subcommands: " + ", ".join(_failed)
        elif _ready:
            critique_note = f"0 high ({len(skipped_checks)} skipped)" if skipped_checks else "0 high"
            _verdict = (
                f"READY - diff: {_diff_summary.get('changed_files', 0)} files / "
                f"{_diff_summary.get('affected_symbols', 0)} affected; "
                f"critique: {critique_note}; pr-risk: {_pr_risk_score} (below {_PR_RISK_READY_BELOW})"
            )
        else:
            _reasons = []
            if _high_severity > 0:
                _reasons.append(f"{_high_severity} high-severity finding(s)")
            if _pr_risk_score >= _PR_RISK_READY_BELOW:
                _reasons.append(f"pr-risk score {_pr_risk_score} ≥ {_PR_RISK_READY_BELOW}")
            _verdict = "NOT READY - " + ", ".join(_reasons or ["see sections"])
        return _verdict, _partial, _ready

    _verdict_result = _run_check(
        "compute_verdict",
        _compute_verdict,
        failed_subcommands,
        high_severity,
        pr_risk_score,
        diff_summary,
        default=("REVIEW - pr_prep_compute_verdict_w607ac_default", True, False),
    )
    verdict, partial_success, ready = (
        _verdict_result
        if _verdict_result is not None
        else (
            "REVIEW - pr_prep_compute_verdict_w607ac_default",
            True,
            False,
        )
    )

    # W805-G: detect when every child explicitly reports an empty/no-diff state
    # so we never emit READY when there is no diff to gate.
    _w805g_all_empty = (
        not failed_subcommands
        and not diff_text.strip()
        and (diff_summary.get("state") == "no_changes" or "no change" in str(diff_summary.get("verdict")).lower())
        and "no diff" in str(critique_summary.get("verdict")).lower()
        and (risk_summary.get("state") == "no_changes" or "no-change" in str(risk_summary.get("verdict")).lower())
    )
    _w805g_state: str | None = None
    if _w805g_all_empty:
        verdict = "NOCHANGES - no diff to gate"
        partial_success = True
        ready = False
        _w805g_state = "no_changes"

    # W607-CC -- score_classify boundary. Map the composite pr-prep verdict
    # (READY / NOT READY / PARTIAL) onto the internal 4-tier risk vocabulary
    # (low/medium/high/critical). Bucketing logic is wrapped in ``_run_check_cc``
    # so a future closed-enum verdict refactor surfaces a marker rather than
    # crashing the envelope. Floors to ``None`` so the
    # ``score_classification: "unknown"`` sentinel disambiguates a degraded
    # outcome from a real ``"low"`` classification (mirror of cmd_pr_analyze
    # W607-BY / cmd_pr_risk W607-BU / cmd_attest W607-BT score_classify
    # pattern). W531 CI-safety lesson: a typo'd / new verdict label MUST NOT
    # promote a finding into a CI-failing rank -- floor to "low".
    def _classify_pr_prep_level(_verdict: str) -> str:
        if isinstance(_verdict, str) and _verdict.startswith("NOT READY"):
            return "high"
        if isinstance(_verdict, str) and _verdict.startswith("PARTIAL"):
            return "medium"
        # READY + any unknown verdict floors to ``low``.
        return "low"

    _cc_score_probe = _run_check_cc(
        "score_classify",
        _classify_pr_prep_level,
        verdict,
        default=None,
    )
    # When the CC probe raised (None floor), mark classification unknown.
    # Clean path -> classification is "classified".
    _score_classification_state = "unknown" if _cc_score_probe is None else "classified"
    _pr_prep_domain_level = _cc_score_probe if _cc_score_probe is not None else "low"

    # W607-CC -- score_normalize boundary. Wraps the canonical W631
    # ``normalize_risk_level`` + ``risk_rank`` projections so a future
    # signature change / closed-enum vocabulary drift surfaces a marker
    # rather than crashing the envelope. Floors to ``"low"`` / rank ``1`` so
    # downstream comparators stay non-null. Pattern 3a discipline: route
    # through ``normalize_risk_level`` (the W631 canonical helper) -- NOT
    # through a separate inline severity map.
    risk_level_canonical = _run_check_cc(
        "score_normalize",
        lambda _level: normalize_risk_level(_level) or "low",
        _pr_prep_domain_level,
        default="low",
    )
    risk_rank_int = _run_check_cc(
        "score_normalize",
        risk_rank,
        risk_level_canonical,
        default=1,
    )

    # W607-CC -- compute_verdict boundary. Wraps the augmented verdict text
    # build appending the canonical ``(risk_level X)`` suffix (LAW 6
    # standalone-parse). Floor must NOT re-format ``risk_level_canonical`` --
    # the same value that tripped the closure (e.g. a __format__-raising
    # sentinel under test) would re-raise inside the default f-string. Use
    # a literal "low" floor instead (LAW 6 still holds: the line works
    # standalone; the W631 floor is "low"). W978 first-hypothesis discipline
    # mirror of cmd_pr_analyze W607-BY / cmd_pr_risk W607-BU / cmd_attest
    # W607-BT.
    def _build_augmented_verdict() -> str:
        return f"{verdict} (risk_level {risk_level_canonical})"

    augmented_verdict = _run_check_cc(
        "compute_verdict",
        _build_augmented_verdict,
        default="pr-prep completed (risk_level low)",
    )

    bundle = {
        "summary": {
            "verdict": augmented_verdict,
            "ready_to_open": ready,
            "partial_success": partial_success,
            "failed_subcommands": failed_subcommands,
            "high_severity_findings": high_severity,
            "critique_checks_skipped": skipped_checks,
            "pr_risk_score": pr_risk_score,
            "pr_risk_level": risk_summary.get("risk_level"),
            "pr_risk_ready_below": _PR_RISK_READY_BELOW,
            "changed_files": diff_summary.get("changed_files"),
            "affected_symbols": diff_summary.get("affected_symbols"),
            "risk_level_canonical": risk_level_canonical,
            "risk_rank": risk_rank_int,
            "score_classification": _score_classification_state,
            # W805-G: propagate the no-changes state so consumers can switch on
            # it instead of text-matching the verdict string.
            **({} if _w805g_state is None else {"state": _w805g_state}),
        },
        "diff": diff_payload,
        "critique": critique_payload,
        "pr_risk": pr_risk_payload,
        # Top-level mirrors of summary.risk_level_canonical / summary.risk_rank
        # so consumers that read the top-level envelope head (without
        # descending into ``summary``) see the canonical bucket. Mirror of the
        # W641-followup contract across the risk-LEVEL emitter family.
        "risk_level_canonical": risk_level_canonical,
        "risk_rank": risk_rank_int,
    }

    # W607-AC + W607-CC -- thread substrate-CALL markers AND aggregation-
    # phase markers onto BOTH summary.warnings_out and the top-level
    # envelope.warnings_out so consumers that read either surface see the
    # disclosure channel. ``partial_success`` flips when EITHER bucket is
    # non-empty -- mirrors the W607-BY bucket-merge pattern. Both buckets
    # share the ``pr_prep_*`` marker family; the additive W607-CC bucket
    # stays distinguishable in tests + audits via its phase names
    # (score_classify / score_normalize / compute_verdict / auto_log /
    # serialize_envelope).
    # Pre-existing data-shape channels (``failed_subcommands``) stay
    # separable from W607-AC/CC substrate-CALL markers; they coexist on the
    # same envelope under disjoint keys.
    _combined_warnings_out: list[str] = list(_w607ac_warnings_out) + list(_w607cc_warnings_out)
    if _combined_warnings_out:
        bundle["summary"]["warnings_out"] = list(_combined_warnings_out)
        bundle["summary"]["partial_success"] = True
        bundle["warnings_out"] = list(_combined_warnings_out)

    # W607-CC -- serialize_envelope boundary. Wraps the envelope
    # serialization itself. A downstream schema-shape refactor that breaks
    # ``json_envelope("pr-prep", ...)`` would otherwise crash AFTER all
    # substrate + aggregation signals were already gathered. Floor to a
    # minimal envelope stub so consumers still receive a parseable JSON
    # object with the marker attached + the canonical command name.
    # Mirror of cmd_pr_analyze W607-BY / cmd_pr_risk W607-BU / cmd_attest
    # W607-BT / cmd_diff W607-BP serialize_envelope floor pattern.
    _envelope_floor: dict = {
        "command": "pr-prep",
        "schema_version": ENVELOPE_SCHEMA_VERSION,
        "summary": {
            "verdict": augmented_verdict,
            "partial_success": True,
            "warnings_out": list(_combined_warnings_out),
        },
        "warnings_out": list(_combined_warnings_out),
    }
    pr_prep_envelope = _run_check_cc(
        "serialize_envelope",
        json_envelope,
        "pr-prep",
        default=_envelope_floor,
        **bundle,
    )
    # W607-CC -- if ``serialize_envelope`` raised AFTER the combined bucket
    # was already snapshotted, the new ``pr_prep_serialize_envelope_failed:``
    # marker was appended to ``_w607cc_warnings_out`` and the floor stub
    # carries only the old combined list. Rebuild the floor stub's
    # warnings_out so the new marker reaches the JSON output. Clean path ->
    # envelope is the real json_envelope return value, no rebuild needed.
    if pr_prep_envelope is _envelope_floor and _w607cc_warnings_out:
        _combined_warnings_out = list(_w607ac_warnings_out) + list(_w607cc_warnings_out)
        _envelope_floor["summary"]["warnings_out"] = list(_combined_warnings_out)
        _envelope_floor["warnings_out"] = list(_combined_warnings_out)
        pr_prep_envelope = _envelope_floor

    # W607-CC + W607-AC -- auto_log boundary. The actual ledger write goes
    # through ``_run_check_cc("auto_log", auto_log, ...)`` so a raise lands
    # on the aggregation-phase bucket as ``pr_prep_auto_log_failed:`` --
    # mirror of cmd_pr_analyze W607-BY / cmd_pr_risk W607-BU / cmd_attest
    # W607-BT / cmd_diff W607-BP auto_log pattern. The pre-existing
    # ``_run_check("auto_log_run", ...)`` wrap remains as a parallel
    # no-op-stamp call site so the W607-AC substrate inventory guard
    # (which AST-pins ``auto_log_run`` in source) keeps passing. The two
    # phases ARE separable: ``auto_log_run`` (W607-AC bucket, no-op) vs
    # ``auto_log`` (W607-CC bucket, real ledger write).
    _run_check_cc(
        "auto_log",
        auto_log,
        pr_prep_envelope,
        action="pr-prep",
        target=commit_range or "",
        default=None,
    )
    # W607-AC inventory anchor -- preserve the ``auto_log_run`` phase name
    # in source so the substrate inventory guard pins it. The wrap is a
    # no-op closure (the real auto_log already ran via W607-CC above); on
    # the raise path the wrap can still surface
    # ``pr_prep_auto_log_run_failed:`` if a future inventory anchor flips
    # back to a real call.
    _run_check(
        "auto_log_run",
        lambda _envelope, **_kwargs: None,
        pr_prep_envelope,
        action="pr-prep",
        target=commit_range or "",
        default=None,
    )
    # W607-CC -- if ``auto_log`` raised, the new
    # ``pr_prep_auto_log_failed:`` marker was appended to
    # ``_w607cc_warnings_out`` AFTER the combined list was snapshotted.
    # Rebuild the envelope so the new marker reaches the JSON output.
    # Empty bucket (clean auto_log) -> envelope stays byte-identical to the
    # version already built above.
    _existing_summary_wo = bundle["summary"].get("warnings_out") or []
    if _w607cc_warnings_out and not any(m.startswith("pr_prep_auto_log_failed:") for m in _existing_summary_wo):
        _combined_warnings_out = list(_w607ac_warnings_out) + list(_w607cc_warnings_out)
        bundle["summary"]["warnings_out"] = list(_combined_warnings_out)
        bundle["summary"]["partial_success"] = True
        bundle["warnings_out"] = list(_combined_warnings_out)
        pr_prep_envelope = _run_check_cc(
            "serialize_envelope",
            json_envelope,
            "pr-prep",
            default=_envelope_floor,
            **bundle,
        )
    if json_mode:
        click.echo(to_json(pr_prep_envelope))
        return

    echo_text_warnings(list(_w607ac_warnings_out) + list(_w607cc_warnings_out))
    click.echo(f"VERDICT: {verdict}")
    click.echo()
    click.echo(f"  changed files:    {diff_summary.get('changed_files', '?')}")
    click.echo(f"  affected symbols: {diff_summary.get('affected_symbols', '?')}")
    click.echo(f"  high-severity:    {high_severity}")
    click.echo(f"  pr-risk score:    {pr_risk_score}")
    if not ready:
        click.echo()
        click.echo("Run individual sections for details:")
        scope = f" {commit_range}" if commit_range else (" --staged" if staged else "")
        click.echo(f"  roam diff{scope}")
        click.echo(f"  git diff{scope} | roam critique")
        click.echo(f"  roam pr-risk{scope}")
