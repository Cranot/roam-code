"""Suggest a patch review from recurring history or replay a chosen import rule.

SARIF is deliberately NOT emitted. Historical matches support a proposal
for review. They do not establish an active rule or a violation in the current tree.
Use text or JSON to inspect the scope and example commits.
"""

from __future__ import annotations

import re
from pathlib import Path

import click

from roam.capability import roam_capability
from roam.commands.cmd_pr_replay import (
    _TIERS,
    _aggregate_by_detector,
    _build_review_suggestions,
    _is_safe_commit_range,
    _run_postmortem,
)
from roam.db.connection import find_project_root
from roam.output.formatter import json_envelope, to_json

_RULES_PATH = Path(".roam") / "rules.yml"


def _resolve_range(tier: str, commit_range: str | None) -> str:
    """Mirror ``pr-replay``'s range resolution exactly.

    Absent ``--range``, default to ``HEAD~N..HEAD`` where ``N`` is the tier's
    ``default_count`` (sample=5, team=30, deep=90). An explicit ``--range`` is
    validated against the argv-injection guard and used as-is.
    """
    tier_meta = _TIERS[tier]
    if commit_range is None:
        return f"HEAD~{tier_meta['default_count']}..HEAD"
    if not _is_safe_commit_range(commit_range):
        raise click.UsageError(
            f"--range value must not start with '-' (got {commit_range!r}); "
            "use a git revspec like 'HEAD~30..HEAD', 'v1.0..main', or a branch name."
        )
    return commit_range


def _gather_suggestions(tier: str, commit_range: str) -> dict:
    """Preserve postmortem scope even when no detector rows are available."""
    postmortem = _run_postmortem(commit_range, limit=100) or {}
    summary = postmortem.get("summary") or {}
    commits = postmortem.get("commits") or []
    scanned = summary.get("commits_scanned", 0)
    partial = bool(
        not commits
        or scanned != len(commits)
        or summary.get("partial_success")
        or postmortem.get("partial_success")
        or postmortem.get("_parse_error")
    )
    suggestions = (
        _build_review_suggestions(by_detector=_aggregate_by_detector(commits), commits=commits, tier=tier) or {}
    )
    if partial:
        suggestions["suggested_ci_gates"] = []
    suggestions["scan"] = {
        "commits_scanned": scanned,
        "state": (summary.get("state") or "replay_unavailable")
        if not commits
        else "incomplete"
        if partial
        else "observed",
        "partial_success": partial,
        "commit_limit": 100,
        "warnings_out": summary.get("warnings_out", []),
    }
    return suggestions


def _review_import(commit_range: str, module: str) -> dict:
    """Try a user-selected WARN policy through the same matcher as pr-analyze."""
    from roam.commands.cmd_postmortem import _diff_for_commit, _git_log_in_range
    from roam.commands.cmd_rules_validate import _validate_rule
    from roam.commands.pr_analyze.rules import _check_rules

    if not re.fullmatch(r"[a-zA-Z0-9_@.][a-zA-Z0-9_@./-]{0,199}", module):
        raise click.BadParameter("Choose one module name without wildcards.", param_hint="--review-import")
    rule = {
        "id": "review-import",
        "description": f"Review added imports of {module}",
        "pattern": "import_from",
        "source_glob": "**",
        "forbidden_target_glob": module,
        "severity": "WARN",
    }
    errors, _ = _validate_rule(rule, 0)
    if errors:
        raise click.UsageError(" ".join(errors))
    root = find_project_root()
    state = "observed"
    try:
        commits = _git_log_in_range(commit_range, limit=101, root=root)
    except RuntimeError:
        commits = []
        state = "range_unavailable"
    else:
        if not commits:
            state = "no_commits_in_range"
        elif len(commits) > 100:
            state = "commit_limit_reached"

    matches = {}
    unobserved = 0
    for commit in commits[:100]:
        sha = commit["sha"]
        patch = _diff_for_commit(sha, root=root)
        if not patch.strip():
            # git show can be empty for merges and empty commits, or fail.
            unobserved += 1
            continue
        hits = _check_rules(patch, [rule])
        if hits:
            matches[sha] = len(hits)
    if unobserved and state == "observed":
        state = "incomplete"

    result = {
        "scan": {
            "commits_scanned": min(len(commits), 100) - unobserved,
            "commit_limit": 100,
            "unobserved_diffs": unobserved,
            "state": state,
            "partial_success": state != "observed",
        },
        "import_review": {
            "module": module,
            "matched_commits": len(matches),
            "matched_lines": sum(matches.values()),
            "example_commits": list(matches)[:2],
            "scope": "Added lines matched by the pr-analyze import_from rule across all paths. Review the intended policy.",
        },
    }
    if len(matches) >= 2 and state == "observed":
        # Quote all values, including module names that look like YAML scalars.
        result["suggested_roam_rules_yml"] = (
            "rules:\n  - " + "\n    ".join(f'{key}: "{value}"' for key, value in rule.items()) + "\n"
        )
    return result


@roam_capability(
    name="rules-suggest",
    category="health",
    summary="Review recurring findings or test a chosen import rule against history",
    inputs=["git commit range"],
    outputs=["suggested_roam_rules_yml", "suggested_ci_gates", "verdict"],
    examples=[
        "roam rules-suggest",
        "roam rules-suggest --range v1.0..main",
        "roam --json rules-suggest --tier team",
        "roam rules-suggest --review-import legacy.prices --write",
    ],
    tags=["rules", "ci", "history", "advisory"],
    ai_safe=True,
    requires_index=False,
    maturity="beta",
    mcp_expose=True,
    # side_effect is True ONLY because of --write; the default invocation is
    # read-only (runs postmortem over history, prints suggestions).
    side_effect=True,
    task_required=False,
    destructive=False,
    stale_sensitive=False,
)
@click.command("rules-suggest")
@click.option(
    "--tier",
    type=click.Choice(list(_TIERS.keys()), case_sensitive=False),
    default="team",
    show_default=True,
    help=(
        "History window when --range is not given. ``sample`` scans 5 commits, "
        "``team`` 30, ``deep`` 90. --range overrides this."
    ),
)
@click.option(
    "--range",
    "commit_range",
    default=None,
    help=(
        "Explicit git commit range (e.g. ``HEAD~30..HEAD``, ``v1.0..main``). "
        "Overrides the commit count implied by --tier."
    ),
)
@click.option(
    "--review-import",
    metavar="MODULE",
    help="Test one literal import target on up to 100 commits instead of running the detector replay. "
    "Suggest a WARN rule for all paths only after matches in two distinct commits.",
)
@click.option(
    "--write",
    is_flag=True,
    default=False,
    help="Write a supported --review-import preview to .roam/rules.yml. Existing files require --force.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Allow --write to overwrite an existing .roam/rules.yml.",
)
@click.pass_context
def rules_suggest(ctx, tier, commit_range, review_import, write, force):
    """Review repeated findings, or try --review-import MODULE before --write."""
    json_mode = bool(ctx.obj and ctx.obj.get("json"))
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0

    tier = tier.lower()
    commit_range = _resolve_range(tier, commit_range)
    suggestions = (
        _review_import(commit_range, review_import)
        if review_import is not None
        else _gather_suggestions(tier, commit_range)
    )
    scan = suggestions.get("scan", {})
    review = suggestions.get("import_review")

    rules_yaml = suggestions.get("suggested_roam_rules_yml")
    ci_gates = suggestions.get("suggested_ci_gates", [])
    recurring = suggestions.get("recurring_risk_classes", [])
    covered = suggestions.get("suggested_rules_cover_detectors", [])

    # ------------------------------------------------------------------
    # --write: persist the preview, guarded against clobbering.
    # ------------------------------------------------------------------
    write_result: dict | None = None
    if write:
        write_result = _do_write(rules_yaml, force=force, json_mode=json_mode)
        # In text mode _do_write already echoed its outcome; on refusal / no
        # rules we still fall through to print the (empty) suggestion block
        # in JSON mode so the envelope carries the reason.

    if scan.get("partial_success"):
        reason = {
            "range_unavailable": "Git could not enumerate the requested range",
            "no_commits_in_range": "The selected range contains no commits",
            "commit_limit_reached": "The selected range exceeds 100 commits",
        }.get(scan["state"], "History review incomplete")
        verdict = f"{reason}. Observed commits: {scan['commits_scanned']}. Recommendations withheld."
    elif review:
        action = "Review the proposed WARN rule" if rules_yaml else "A suggestion requires two distinct commits"
        verdict = (
            f"{review['module']} matched in {review['matched_commits']} of {scan['commits_scanned']} commits. {action}."
        )
    elif recurring:
        verdict = f"{len(recurring)} recurring detector classes. Inspect the example commits before choosing a rule."
    else:
        verdict = "No suggestions. No detector appeared in two observed commits."

    summary = {
        "verdict": verdict,
        "recurring_class_count": len(recurring or []),
        "covered_detector_count": len(covered or []),
        "ci_gate_count": len(ci_gates or []),
        "range": commit_range,
        "tier": tier,
        **scan,
    }
    if write_result is not None:
        summary["write"] = write_result

    if json_mode:
        click.echo(
            to_json(
                json_envelope(
                    "rules-suggest",
                    summary=summary,
                    **({"warnings_out": scan["warnings_out"]} if scan.get("warnings_out") else {}),
                    suggested_roam_rules_yml=rules_yaml,
                    import_review=review,
                    suggested_ci_gates=ci_gates or [],
                    recurring_risk_classes=recurring or [],
                    suggested_rules_cover_detectors=covered or [],
                    budget=token_budget,
                )
            )
        )
        return

    # ------------------------------------------------------------------
    # Text mode.
    # ------------------------------------------------------------------
    click.echo(f"VERDICT: {verdict}")
    click.echo("")
    for warning in scan.get("warnings_out", [])[:5]:
        click.echo(warning)

    if review:
        click.echo(review["scope"])
    for row in [review] if review else recurring:
        if not review:
            click.echo(f"{row['class']} in {row.get('commits_with_finding', 0)} commits")
        for sha in row.get("example_commits", []):
            click.echo(f"  git show {sha}")
    if not rules_yaml and not ci_gates:
        return

    click.echo("### Suggested .roam/rules.yml")
    click.echo("")
    if rules_yaml:
        click.echo(rules_yaml.rstrip())
    else:
        click.echo("Choose an import with --review-import MODULE to test a specific policy.")
    click.echo("")

    click.echo("### Suggested CI gates")
    click.echo("")
    if ci_gates:
        for gate in ci_gates[:10]:
            rationale = gate.get("rationale", "")
            if rationale:
                click.echo(f"# {rationale}")
            click.echo(gate.get("gate", ""))
    else:
        click.echo("_No gate suggestions available._")


def _do_write(rules_yaml: str | None, *, force: bool, json_mode: bool) -> dict:
    """Persist ``rules_yaml`` to ``.roam/rules.yml``, guarded against clobber.

    Returns a small result dict describing what happened (``written`` bool +
    ``path`` + ``reason``). In text mode it also echoes a human line.
    """
    root = find_project_root()
    target = root / _RULES_PATH

    if not rules_yaml:
        reason = "no supported rule preview. Test a chosen target with --review-import MODULE"
        if not json_mode:
            click.echo(f"Not writing {target}: {reason}.")
            click.echo("")
        return {"written": False, "path": str(target), "reason": reason}

    if target.exists() and not force:
        reason = "file exists (pass --force to overwrite)"
        if not json_mode:
            click.echo(f"Not writing {target}: {reason}.")
            click.echo("")
        return {"written": False, "path": str(target), "reason": reason}

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rules_yaml, encoding="utf-8")
    if not json_mode:
        click.echo(f"Wrote suggested rules to {target}")
        click.echo("")
    return {"written": True, "path": str(target), "reason": "ok"}
