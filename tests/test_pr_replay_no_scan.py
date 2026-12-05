"""No-scan replay must not classify absent history as low-risk evidence."""

from __future__ import annotations

import json
import subprocess

import pytest
from click.testing import CliRunner

from roam.cli import cli
from roam.commands import cmd_postmortem, cmd_pr_replay
from roam.exit_codes import EXIT_PARTIAL
from tests.conftest import git_commit, git_init, index_in_process

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


@pytest.fixture
def history(tmp_path, monkeypatch):
    # Real isolated Git distinguishes an invalid revision from a valid empty
    # range. Indexing is irrelevant to this pre-analysis refusal boundary.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cmd_postmortem, "ensure_index", lambda: None)
    monkeypatch.setattr(cmd_pr_replay, "ensure_index", lambda: None)
    for args in (
        ["init", "-q"],
        [
            "-c",
            "user.name=Trial",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-qm",
            "baseline",
        ],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, timeout=15)
    return tmp_path


@pytest.mark.parametrize("command", ["postmortem", "pr-replay"])
@pytest.mark.parametrize(
    "revision,state", [("HEAD~5..HEAD", "range_unavailable"), ("HEAD..HEAD", "no_commits_in_range")]
)
def test_no_scan_names_input_state(history, command, revision, state):
    args = ["--json", command]
    args += [revision] if command == "postmortem" else ["--tier", "sample", "--range", revision]
    result = CliRunner().invoke(cli, args)
    data = json.loads(result.output)
    assert data["summary"]["state"] == state
    assert data["summary"]["partial_success"] is True
    assert data["summary"]["commits_scanned"] == 0
    if command == "pr-replay":
        assert result.exit_code == EXIT_PARTIAL
        assert data["summary"]["risk_level_canonical"] is None
        assert data["summary"]["risk_rank"] is None
        assert "clean window" not in data["report_markdown"].lower()


def test_sample_without_history_reports_partial_in_text(history):
    result = CliRunner().invoke(cli, ["pr-replay", "--tier", "sample"])
    assert "PR Replay unavailable" in result.output
    assert "No risk assessment was made" in result.output
    assert result.exit_code == EXIT_PARTIAL


def test_empty_range_names_no_replay_once(history):
    args = ["pr-replay", "--range", "HEAD..HEAD"]
    runner = CliRunner()
    text = runner.invoke(cli, args)
    structured = runner.invoke(cli, ["--json", *args])
    assert text.exit_code == structured.exit_code == EXIT_PARTIAL
    assert text.stdout.count("No replay performed:") == 1
    verdict = json.loads(structured.stdout)["summary"]["verdict"]
    assert verdict == "No replay performed: requested range contains no commits"


def test_sample_with_nonempty_clean_range_succeeds(tmp_path, monkeypatch):
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("ROAM_DB_DIR", str(tmp_path / "db"))
    app = project / "app.py"
    app.write_text("def main():\n    return 1\n", encoding="utf-8")
    git_init(project)
    app.write_text("def main():\n    return 2\n", encoding="utf-8")
    git_commit(project)
    out, rc = index_in_process(project, "--force")
    assert rc == 0, out

    result = CliRunner().invoke(cli, ["--json", "pr-replay", "--tier", "sample", "--range", "HEAD~1..HEAD"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["summary"]["commits_scanned"] == len(data["commits"]) == 1
    assert data["summary"]["commits_with_findings"] == 0
    assert "Clean window" in data["report_markdown"]


def test_sample_counts_all_commits_in_a_merge_range(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("ROAM_DB_DIR", str(tmp_path / "db"))
    (root / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    git_init(root)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True, timeout=15).strip()

    main = git("branch", "--show-current")
    git("checkout", "-qb", "side")
    (root / "change.py").write_text("VALUE = 1\n", encoding="utf-8")
    git_commit(root)
    git("checkout", "-q", main)
    git("-c", "user.name=Trial", "-c", "user.email=t@example.invalid", "merge", "--no-ff", "--no-edit", "side")
    revision = "HEAD~1..HEAD"
    assert git("rev-list", "--count", revision) == "2"
    assert git("rev-list", "--first-parent", "--count", revision) == "1"
    out, rc = index_in_process(root)
    assert rc == 0, out
    result = CliRunner().invoke(cli, ["--json", "pr-replay", "--tier", "sample", "--range", revision])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["summary"]["commits_scanned"] == len(data["commits"]) == 2
    report = data["report_markdown"]
    assert "Commits replayed: **2**" in report
    assert "Per-commit breakdown" in report
    assert "PRs replayed" not in report
    assert "Five PRs only" not in report
    assert "Upgrade to a paid" not in report
    assert "High-severity findings:" in report
    assert "would block CI" not in report


def test_no_scan_withholds_requested_deliverables(history):
    output = history / "report.md"
    result = CliRunner().invoke(cli, ["--json", "pr-replay", "--tier", "sample", "--output", str(output)])
    data = json.loads(result.output)
    assert not output.exists()
    assert data["summary"]["output_path"] is None
    assert data["summary"]["partial_success"] is True


def test_no_scan_preserves_existing_deliverable(history):
    output = history / "report.md"
    output.write_text("previous reviewed report", encoding="utf-8")
    result = CliRunner().invoke(cli, ["--json", "pr-replay", "--tier", "sample", "--output", str(output)])
    assert json.loads(result.output)["summary"]["partial_success"] is True
    assert output.read_text(encoding="utf-8") == "previous reviewed report"


def test_no_scan_paid_outputs_and_rehearsal_are_withheld(history):
    # Intentional tmp_path writes exercise every advertised output boundary;
    # no PDF renderer, customer file, or external service should be reached.
    output = history / "report.md"
    evidence = history / "evidence.json"
    companion = history / "companion.md"
    pdf = history / "report.pdf"
    bundle = history / "bundle"
    result = CliRunner().invoke(
        cli,
        [
            "--json",
            "pr-replay",
            "--tier",
            "team",
            "--client",
            "Synthetic trial",
            "--output",
            str(output),
            "--pdf",
            str(pdf),
            "--evidence",
            str(evidence),
            "--markdown",
            str(companion),
            "--evidence-bundle",
            str(bundle),
        ],
    )
    assert json.loads(result.output)["summary"]["partial_success"] is True
    assert not any(path.exists() for path in (output, evidence, companion, pdf, bundle))
    assert not (history / ".roam/engagements.jsonl").exists()
    rehearsal = CliRunner().invoke(cli, ["--json", "pr-replay", "--tier", "team", "--rehearsal"])
    assert json.loads(rehearsal.output)["summary"]["partial_success"] is True
    assert not (history / "internal/engagements").exists()


@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("git", 30)])
def test_git_execution_failure_is_not_empty_history(monkeypatch, failure):
    def unavailable(*args, **kwargs):
        raise failure

    monkeypatch.setattr(cmd_postmortem.subprocess, "run", unavailable)
    with pytest.raises(RuntimeError, match="enumeration unavailable"):
        cmd_postmortem._git_log_in_range("HEAD")


def test_valid_commit_enumeration_is_preserved(history):
    commits = cmd_postmortem._git_log_in_range("HEAD", limit=5)
    assert len(commits) == 1
    assert commits[0]["subject"] == "baseline"
