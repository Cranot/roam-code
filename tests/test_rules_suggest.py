"""CLI tests for ``roam rules-suggest``.

``rules-suggest`` promotes the review-suggestion heuristics that used to be
buried inside ``roam pr-replay`` into a first-class advisory command. It runs
``roam postmortem`` over a commit range, aggregates by detector, and — for the
detector classes that recur — suggests a ``.roam/rules.yml`` body plus CI
gates.

These tests exercise the command end-to-end through the Click runner:

* the empty/no-recurring case (Pattern 1: JSON-on-empty must not crash),
* the JSON envelope contract, and
* the ``--write`` clobber-guard (refuses to overwrite without ``--force``).
"""

from __future__ import annotations

import json
import os
import subprocess

from click.testing import CliRunner

from roam.cli import cli
from roam.commands import cmd_rules_suggest

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _seed_repo(tmp_path):
    """Create a tiny git-tracked repo with a couple of commits, indexed."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n", encoding="utf-8")
    src = proj / "src"
    src.mkdir()
    (src / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=str(proj), capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=str(proj), capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(proj), capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(proj), capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(proj), capture_output=True)

    # A second commit so a range like HEAD~1..HEAD is valid.
    (src / "b.py").write_text("def beta():\n    return 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(proj), capture_output=True)
    subprocess.run(["git", "commit", "-m", "add b"], cwd=str(proj), capture_output=True)

    runner = CliRunner()
    old_cwd = os.getcwd()
    try:
        os.chdir(str(proj))
        result = runner.invoke(cli, ["index"], catch_exceptions=False)
        assert result.exit_code == 0, f"index failed: {result.output}"
    finally:
        os.chdir(old_cwd)
    return proj


def _run(args, cwd):
    """Invoke the CLI in-process at *cwd*; return (result, parsed_json_or_None)."""
    runner = CliRunner()
    old_cwd = os.getcwd()
    try:
        os.chdir(str(cwd))
        result = runner.invoke(cli, args, catch_exceptions=False)
    finally:
        os.chdir(old_cwd)
    parsed = None
    if "--json" in args and result.exit_code in (0, 2):
        raw = getattr(result, "stdout", None) or result.output
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
    return result, parsed


# ---------------------------------------------------------------------------
# Registration / importability
# ---------------------------------------------------------------------------


def test_observed_import_rule_roundtrips_and_rejects_a_one_commit_burst(tmp_path):
    proj = _seed_repo(tmp_path)
    for name in ("left", "right"):
        (proj / "src" / f"{name}.py").write_text(
            "from legacy.prices import lookup\nfrom legacy.prices import rate\n", encoding="utf-8"
        )
        subprocess.run(["git", "add", "src"], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-qm", name], cwd=proj, check=True)
    args = ["--json", "rules-suggest", "--review-import", "legacy.prices", "--write"]
    target = proj / ".roam" / "rules.yml"
    result, one = _run(args + ["--range", "HEAD~1..HEAD"], cwd=proj)
    assert result.exit_code == 0, result.output
    assert one["import_review"]["matched_commits"] == 1
    assert not one["summary"]["write"]["written"] and not target.exists()
    result, two = _run(args + ["--range", "HEAD~2..HEAD"], cwd=proj)
    assert result.exit_code == 0, result.output
    assert two["import_review"]["matched_commits"] == 2
    assert len(set(two["import_review"]["example_commits"])) == 2
    assert two["summary"]["write"]["written"]
    assert target.read_text(encoding="utf-8") == two["suggested_roam_rules_yml"]
    from roam.rules.engine import _parse_simple_yaml

    assert _parse_simple_yaml(target)["rules"][0]["forbidden_target_glob"] == "legacy.prices"
    for module, expected in (("legacy.prices", 1), ("legacy.prices_v2", 0)):
        (proj / "review.patch").write_text(
            "diff --git a/other.py b/other.py\n--- a/other.py\n+++ b/other.py\n"
            f"@@ -0,0 +1 @@\n+from {module} import price\n",
            encoding="utf-8",
        )
        result, check = _run(["--json", "rules-validate", "--against", "review.patch"], cwd=proj)
        assert result.exit_code == 0, result.output
        assert check["summary"]["dry_run_matches"] == expected
        assert check["summary"]["warnings_count"] == 0
        if expected:
            assert check["dry_run_violations"][0]["severity"] == "WARN"
    result, _ = _run(["rules-suggest", "--review-import", "legacy.*"], cwd=proj)
    assert result.exit_code == 2


def test_unscanned_history_is_not_a_clean_review(tmp_path):
    proj = _seed_repo(tmp_path)
    for scope, state in [("HEAD..HEAD", "no_commits_in_range"), ("no-such-ref..HEAD", "range_unavailable")]:
        result, _ = _run(["--json", "rules-suggest", "--range", scope, "--write"], cwd=proj)
        data = json.loads(result.stdout)
        assert data["summary"]["state"] == state
        assert data["summary"]["partial_success"] and data["summary"]["commits_scanned"] == 0
        assert data["suggested_ci_gates"] == [] and not data["summary"]["write"]["written"]
        assert not (proj / ".roam/rules.yml").exists()


def test_partial_history_keeps_observations_without_gate(tmp_path, monkeypatch):
    proj = _seed_repo(tmp_path)
    commits = [{"sha": c * 40, "kinds": ["impact x1"]} for c in "ab"]
    monkeypatch.setattr(
        cmd_rules_suggest,
        "_run_postmortem",
        lambda *a, **k: {
            "summary": {"commits_scanned": 2, "partial_success": True, "warnings_out": ["history truncated"]},
            "commits": commits,
        },
    )
    result, _ = _run(["--json", "rules-suggest", "--write"], cwd=proj)
    data = json.loads(result.stdout)
    assert data["summary"]["partial_success"]
    assert data["warnings_out"] == data["summary"]["warnings_out"] == ["history truncated"]
    text, _ = _run(["rules-suggest"], cwd=proj)
    assert "history truncated" in text.output
    assert data["recurring_risk_classes"][0]["class"] == "impact"
    assert not data["suggested_ci_gates"] and not data["summary"]["write"]["written"]


def test_scope_is_forwarded_by_mcp(tmp_path):
    import inspect

    from roam.mcp_server import roam_rules_suggest

    proj = _seed_repo(tmp_path)
    data = inspect.unwrap(roam_rules_suggest)(root=str(proj), commit_range="HEAD~1..HEAD")
    assert data["summary"]["range"] == "HEAD~1..HEAD"
    assert data["summary"]["commits_scanned"] == 1


def test_unknown_policy_cannot_be_invented_from_a_detector_count(tmp_path):
    from roam.commands.cmd_pr_replay import _aggregate_by_detector, _build_review_suggestions

    proj = _seed_repo(tmp_path)
    commits = [{"sha": c * 40, "kinds": ["clones-not-edited x2", "layer-violation x1"]} for c in "ab"]

    def build(rows):
        return _build_review_suggestions(by_detector=_aggregate_by_detector(rows), commits=rows, tier="sample")

    assert not build(commits[:1])["recurring_risk_classes"]
    assert not build(commits[:1])["suggested_ci_gates"]
    result = build(commits)
    assert "suggested_roam_rules_yml" not in result
    assert result["recurring_risk_classes"][0]["example_commits"] == ["a" * 40, "b" * 40]
    assert len(result["suggested_ci_gates"]) == 1
    (proj / "review.patch").write_text(
        "diff --git a/src/b.py b/src/b.py\n--- a/src/b.py\n+++ b/src/b.py\n"
        "@@ -1,2 +1,2 @@\n def beta():\n-    return 2\n+    return 3\n",
        encoding="utf-8",
    )
    gate = result["suggested_ci_gates"][0]["gate"].split()
    assert gate[:2] == ["roam", "critique"]
    observed, parsed = _run(["--json", *gate[1:]], cwd=proj)
    assert observed.exit_code == 0 and parsed["command"] == "critique", observed.output


def test_command_is_registered():
    """``rules-suggest`` is wired into the root CLI group."""
    assert "rules-suggest" in cli.list_commands(None)
    assert callable(cmd_rules_suggest.rules_suggest)


def test_help_invokes(tmp_path):
    result, _ = _run(["rules-suggest", "--help"], cwd=tmp_path)
    assert result.exit_code == 0, result.output
    assert "rules-suggest" in result.output


# ---------------------------------------------------------------------------
# Text output
# ---------------------------------------------------------------------------


def test_text_mode_on_range_no_crash(tmp_path):
    """Runs over a real range and prints a VERDICT line without crashing.

    A trivial repo has no recurring detector findings, so this exercises the
    clean 'no suggestions' path.
    """
    proj = _seed_repo(tmp_path)
    result, _ = _run(["rules-suggest", "--tier", "sample"], cwd=proj)
    assert result.exit_code == 0, result.output
    assert "VERDICT:" in result.output


def test_text_mode_no_recurring_findings_message(tmp_path):
    """The empty case prints a clean 'no suggestions' line, never a traceback."""
    proj = _seed_repo(tmp_path)
    setup, _ = _run(["clones", "--persist"], cwd=proj)
    assert setup.exit_code == 0, setup.output
    result, _ = _run(["rules-suggest", "--range", "HEAD~1..HEAD"], cwd=proj)
    assert result.exit_code == 0, result.output
    assert "no suggestions" in result.output.lower()


# ---------------------------------------------------------------------------
# JSON envelope
# ---------------------------------------------------------------------------


def test_json_envelope_shape(tmp_path):
    """``--json`` emits a well-formed envelope with the advisory keys (Pattern 1)."""
    proj = _seed_repo(tmp_path)
    result, parsed = _run(["--json", "rules-suggest", "--tier", "sample"], cwd=proj)
    assert result.exit_code == 0, result.output
    assert parsed is not None, f"non-JSON output: {result.output!r}"
    assert parsed["command"] == "rules-suggest"
    summary = parsed["summary"]
    assert "verdict" in summary
    assert summary["tier"] == "sample"
    assert "range" in summary
    # Advisory list keys default to [] on the empty path.
    assert parsed["suggested_ci_gates"] == []
    assert parsed["recurring_risk_classes"] == []
    assert parsed["suggested_rules_cover_detectors"] == []
    # No rules matched → explicit-null preview.
    assert parsed["suggested_roam_rules_yml"] is None


def test_bad_range_is_rejected(tmp_path):
    """A ``--range`` starting with ``-`` is rejected (argv-injection guard)."""
    proj = _seed_repo(tmp_path)
    result, _ = _run(["rules-suggest", "--range", "--upload-pack=evil"], cwd=proj)
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# --write clobber guard (the core safety requirement)
# ---------------------------------------------------------------------------


def test_write_refuses_to_clobber_without_force(tmp_path, monkeypatch):
    """--write must NOT overwrite an existing .roam/rules.yml without --force."""
    proj = _seed_repo(tmp_path)

    # Force a concrete rules preview so the write path is deterministic.
    rules_body = "rules:\n  - id: demo\n    detector: fan-out\n"
    monkeypatch.setattr(
        cmd_rules_suggest,
        "_gather_suggestions",
        lambda tier, commit_range: {
            "suggested_roam_rules_yml": rules_body,
            "suggested_ci_gates": [],
            "recurring_risk_classes": [{"class": "fan-out"}],
            "suggested_rules_cover_detectors": ["fan-out"],
            "replay_tier": tier,
        },
    )

    target = proj / ".roam" / "rules.yml"
    target.parent.mkdir(parents=True, exist_ok=True)
    sentinel = "# pre-existing user rules — must NOT be clobbered\n"
    target.write_text(sentinel, encoding="utf-8")

    # Without --force: refuse.
    result, _ = _run(["rules-suggest", "--write"], cwd=proj)
    assert result.exit_code == 0, result.output
    assert "not writing" in result.output.lower()
    assert target.read_text(encoding="utf-8") == sentinel  # untouched

    # With --force: overwrite.
    result, _ = _run(["rules-suggest", "--write", "--force"], cwd=proj)
    assert result.exit_code == 0, result.output
    assert target.read_text(encoding="utf-8") == rules_body


def test_write_creates_file_when_absent(tmp_path, monkeypatch):
    """--write creates .roam/rules.yml when it does not yet exist."""
    proj = _seed_repo(tmp_path)
    rules_body = "rules:\n  - id: demo\n    detector: fan-out\n"
    monkeypatch.setattr(
        cmd_rules_suggest,
        "_gather_suggestions",
        lambda tier, commit_range: {
            "suggested_roam_rules_yml": rules_body,
            "suggested_ci_gates": [],
            "recurring_risk_classes": [{"class": "fan-out"}],
            "suggested_rules_cover_detectors": ["fan-out"],
            "replay_tier": tier,
        },
    )
    target = proj / ".roam" / "rules.yml"
    # .roam exists (index) but rules.yml should not.
    if target.exists():
        target.unlink()
    result, _ = _run(["rules-suggest", "--write"], cwd=proj)
    assert result.exit_code == 0, result.output
    assert target.exists()
    assert target.read_text(encoding="utf-8") == rules_body
