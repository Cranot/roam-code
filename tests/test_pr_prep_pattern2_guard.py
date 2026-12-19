"""Regression test for ``roam pr-prep`` Pattern-2 silent-fallback guard.

Pre-fix bug: ``pr-prep`` chained ``diff`` + ``critique`` + ``pr-risk``
and computed ``ready = high_severity == 0 and pr_risk_score < 70``. If
any of those subcommands returned a non-JSON error payload
(``{"error": ..., "exit_code": N}`` from ``_capture_json_subcommand``),
their summary dict was absent, ``high_severity`` and ``pr_risk_score``
silently defaulted to 0, and the verdict became ``READY`` — the
canonical Pattern-2 (silent fallback) shape called out in CLAUDE.md.

The guard now inspects each subcommand payload for a parseable
``summary`` block; when any are missing it sets
``partial_success: true``, lists the failed subcommands, and emits a
``PARTIAL —`` verdict instead of fabricating ``READY``.

This test exercises the verdict-builder shape directly by patching
``_capture_json_subcommand`` to return error envelopes. It does NOT
need an indexed corpus.
"""

from __future__ import annotations

import json as _json

import pytest
from click.testing import CliRunner

from roam.cli import cli

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


def _invoke_with_failed_subcommands(monkeypatch):
    """Run ``roam --json pr-prep`` with every subcommand returning an error envelope."""

    def fake_capture(args):
        return {"error": f"could not parse JSON from `roam {' '.join(args)}`", "exit_code": 1}

    def fake_git_diff(_commit_range):
        # Empty diff → critique step short-circuits to a synthetic
        # "no diff to critique" summary (so critique is NOT counted as
        # failed). Diff + pr-risk both fail via the patched
        # _capture_json_subcommand, which is enough to trigger the
        # Pattern-2 guard.
        return ""

    # Patch the three helpers cmd_pr_prep uses to gather subcommand
    # output. Returning the error shape on every call simulates the
    # cascade-failure case the guard now covers.
    import roam.commands.cmd_pr_prep as mod

    monkeypatch.setattr(mod, "_capture_json_subcommand", fake_capture)
    monkeypatch.setattr(mod, "_git_diff_text", fake_git_diff)

    # ensure_index is a no-op when the workspace already has an index;
    # patch it so the test doesn't need one.
    monkeypatch.setattr(mod, "ensure_index", lambda: None)

    runner = CliRunner()
    result = runner.invoke(cli, ["--json", "pr-prep"], catch_exceptions=False)
    return result


def test_pr_prep_pattern2_partial_when_subcommands_fail(monkeypatch):
    """Failing subcommands must not yield a READY verdict.

    Before the guard, ``ready_to_open`` would be ``True`` and the
    verdict would read ``READY — diff: 0 files / 0 affected; ...``
    despite all three subcommands having failed. After the guard:
    ``partial_success: true``, ``ready_to_open: false``, and the
    verdict names the failed subcommands.
    """
    result = _invoke_with_failed_subcommands(monkeypatch)
    assert result.exit_code == 0, result.output

    payload = _json.loads(result.output)
    summary = payload["summary"]

    assert summary["partial_success"] is True
    assert summary["ready_to_open"] is False
    failed = summary["failed_subcommands"]
    # ``diff`` and ``pr-risk`` go through ``_capture_json_subcommand``
    # (patched to return an error envelope), so both must be flagged.
    # ``critique`` takes the empty-diff short-circuit and produces a
    # synthetic summary — NOT counted as failed (intentional: empty
    # diff is not a critique failure).
    assert "diff" in failed
    assert "pr-risk" in failed
    assert summary["verdict"].startswith("PARTIAL")
    # The verdict must name at least one failed subcommand so an
    # agent reading only ``verdict`` (LAW 6) sees the cascade.
    assert any(name in summary["verdict"] for name in ("diff", "pr-risk"))


def test_pr_prep_clean_path_unchanged(monkeypatch):
    """The clean-path verdict is unchanged when every subcommand parses.

    Guard must not regress the happy path: when every subcommand
    returns a parseable ``summary`` block, ``partial_success`` is
    ``False`` and the verdict goes through the normal READY /
    NOT-READY branch.
    """

    def fake_capture(args):
        if args[0] == "diff":
            return {"summary": {"verdict": "no changes", "changed_files": 0, "affected_symbols": 0}}
        if args[0] == "pr-risk":
            return {"summary": {"verdict": "low", "risk_score": 12}}
        # Defensive default for any other subcommand.
        return {"summary": {"verdict": "ok"}}

    import roam.commands.cmd_pr_prep as mod

    monkeypatch.setattr(mod, "_capture_json_subcommand", fake_capture)
    monkeypatch.setattr(mod, "_git_diff_text", lambda _r: "")  # empty diff → critique skipped
    monkeypatch.setattr(mod, "ensure_index", lambda: None)

    runner = CliRunner()
    result = runner.invoke(cli, ["--json", "pr-prep"], catch_exceptions=False)
    assert result.exit_code == 0, result.output

    payload = _json.loads(result.output)
    summary = payload["summary"]
    assert summary["partial_success"] is False
    assert summary["failed_subcommands"] == []
    assert summary["ready_to_open"] is True
    assert summary["verdict"].startswith("READY")


@pytest.mark.parametrize(
    "risk_summary",
    [
        {},
        {"risk_score": None},
        {"risk_score": True},
        {"risk_score": -1},
        {"risk_score": 101},
        {"risk_score": "0"},
        {"risk_score": 0, "partial_success": True},
        {"risk_score": 0, "state": "index_stale"},
        {"risk_score": 0, "score_classification": "unknown"},
    ],
)
def test_incomplete_risk_never_approves(monkeypatch, risk_summary):
    import roam.commands.cmd_pr_prep as mod

    def fake_capture(args):
        if args[0] == "diff":
            return {"summary": {"changed_files": 1, "affected_symbols": 0}}
        return {"summary": risk_summary}

    monkeypatch.setattr(mod, "_capture_json_subcommand", fake_capture)
    monkeypatch.setattr(mod, "_git_diff_text", lambda _r: "")
    monkeypatch.setattr(mod, "ensure_index", lambda: None)
    result = CliRunner().invoke(cli, ["--json", "pr-prep"], catch_exceptions=False)
    assert result.exit_code == 0
    summary = _json.loads(result.output)["summary"]
    assert summary["partial_success"] and not summary["ready_to_open"]
    assert "pr-risk" in summary["failed_subcommands"]
    assert summary["verdict"].startswith("PARTIAL")
    if risk_summary.get("risk_score") is None:
        assert summary["pr_risk_score"] is None


def test_pr_review_on_deleted_and_unavailable_ranges(tmp_path, monkeypatch):
    from tests.conftest import git_commit, git_init, index_in_process

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".gitignore").write_text(".roam/\n")
    (tmp_path / "core.py").write_text("def f():\n    return 1\n")
    (tmp_path / "old.py").write_text("def old():\n    return 2\n")
    # A same-named survivor must never stand in for the deleted file.
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "old.py").write_text("def other():\n    return 3\n")
    git_init(tmp_path)
    (tmp_path / "core.py").write_text("def f():\n    return 4\n")
    git_commit(tmp_path, "edit")
    (tmp_path / "old.py").unlink()
    git_commit(tmp_path, "remove")
    output, rc = index_in_process(tmp_path)
    assert rc == 0, output
    runner = CliRunner()

    def invoke(cmd, scope):
        result = runner.invoke(cli, ["--json", cmd, scope], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        return _json.loads(result.output)

    for scope in ("HEAD~1..HEAD", "HEAD~3..HEAD"):
        report = invoke("pr-prep", scope)
        summary = report["summary"]
        assert summary["partial_success"] and not summary["ready_to_open"]
        assert "pr-risk" in summary["failed_subcommands"]
        assert summary["pr_risk_score"] is None
        assert report["pr_risk"]["summary"]["risk_score"] is None
        assert report["pr_risk"]["summary"]["partial_success"]
        assert summary["verdict"].startswith("PARTIAL")
        analysis = invoke("pr-analyze", scope)["summary"]
        assert analysis["verdict_code"] == "REVIEW"
        assert analysis["pr_risk_score"] is None
        assert analysis["blast_radius"] is None
        assert analysis["blast_radius_pct"] is None
        assert "all signals below review thresholds" not in analysis["reasons"]

    mixed = invoke("pr-prep", "HEAD~2..HEAD")
    assert mixed["summary"]["partial_success"] and not mixed["summary"]["ready_to_open"]
    assert mixed["diff"]["summary"]["partial_success"]
    assert mixed["diff"]["summary"]["changed_files_total"] == 2
    assert mixed["diff"]["unmapped_files"] == ["old.py"]
    assert mixed["pr_risk"]["summary"]["changed_files_total"] == 2
    assert mixed["pr_risk"]["summary"]["changed_files"] == 1
    assert mixed["pr_risk"]["unmapped_files"] == ["old.py"]
    assert [row["path"] for row in mixed["pr_risk"]["per_file"]] == ["core.py"]
    assert invoke("pr-prep", "HEAD..HEAD")["summary"]["state"] == "no_changes"
    valid = invoke("pr-prep", "HEAD~2..HEAD~1")["summary"]
    assert valid["changed_files"] == 1
    assert not valid["partial_success"]
    assert valid["failed_subcommands"] == []
    analysis = invoke("pr-analyze", "HEAD~2..HEAD~1")
    assert analysis["summary"]["pr_risk_score"] == valid["pr_risk_score"]
    assert analysis["summary"]["blast_radius_pct"] == analysis["pr_prep"]["pr_risk"]["blast_radius_pct"]
    assert analysis["summary"]["blast_radius_definition"] == "pr_risk_score_0_to_100"


@pytest.mark.parametrize("failed", ["diff", "critique", "pr-risk", "gate", "empty_gate", None])
def test_review_checks_process_exit_even_for_parseable_children(monkeypatch, failed):
    from types import SimpleNamespace

    import roam.commands.cmd_pr_prep as mod

    def invoke(self, cli, args, **kwargs):
        name = args[1]
        summary = {
            "diff": {"changed_files": 1, "affected_symbols": 0},
            "pr-risk": {"risk_score": 57, "risk_level": "high"},
            "critique": {
                "high_severity": 6 if failed == "gate" else 0,
                "partial_success": True,
                "state": "partial_critique",
                "check_status": {"impact": "ran", "clones-not-edited": "skipped:no_clone_pairs"},
            },
        }[name]
        code = 2 if failed == name else 0
        if failed in ("gate", "empty_gate") and name == "critique":
            code = 5
        return SimpleNamespace(output=_json.dumps({"summary": summary}), exit_code=code)

    monkeypatch.setattr(mod.IndexCompositeRunner, "invoke", invoke)
    monkeypatch.setattr(mod, "_git_diff_text", lambda _r: "diff --git a/core.py b/core.py")
    monkeypatch.setattr(mod, "ensure_index", lambda: None)
    result = CliRunner().invoke(cli, ["--json", "pr-prep"], catch_exceptions=False)
    assert result.exit_code == 0
    data = _json.loads(result.output)
    summary = data["summary"]
    if failed == "gate":
        assert not summary["ready_to_open"]
        assert not summary["partial_success"]
        assert summary["failed_subcommands"] == []
        assert summary["verdict"].startswith("NOT READY")
        assert summary["high_severity_findings"] == 6
        assert data["critique"]["exit_code"] == 5
    elif failed == "empty_gate":
        assert not summary["ready_to_open"]
        assert summary["failed_subcommands"] == ["critique"]
    elif failed:
        assert not summary["ready_to_open"]
        assert summary["partial_success"]
        assert summary["failed_subcommands"] == [failed]
        assert data[failed.replace("-", "_")]["exit_code"] == 2
    else:
        assert summary["ready_to_open"]
        assert summary["critique_checks_skipped"] == ["clones-not-edited"]
        assert "1 skipped" in summary["verdict"]
        assert summary["pr_risk_level"] == "high"
        assert summary["pr_risk_ready_below"] == 70
