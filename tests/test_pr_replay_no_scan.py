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
    # Configure the temporary repository once. Per-command identity on
    # the baseline alone leaves later commits without an author in CI.
    for args in (
        ["init", "-q"],
        ["config", "--local", "user.name", "Trial"],
        ["config", "--local", "user.email", "t@example.invalid"],
        ["config", "--local", "commit.gpgsign", "false"],
        ["commit", "--allow-empty", "-qm", "baseline"],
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


def test_history_preserves_actual_critique_high_and_medium_counts(tmp_path, monkeypatch):
    """Replay the same patches that produce a real exit-5 decision."""
    monkeypatch.chdir(tmp_path)
    git_init(tmp_path)
    path = tmp_path / "work.py"
    callers = "".join(
        f"\ndef task_{target}_{n}():\n    return {target}()\n"
        for target, count in (("primary", 21), ("secondary", 11))
        for n in range(count)
    )
    for value in (1, 2, 3):
        path.write_text(
            f"def primary():\n    return {value}\n\ndef secondary():\n    return {value}\n" + callers, encoding="utf-8"
        )
        git_commit(tmp_path)
    out, rc = index_in_process(tmp_path)
    assert rc == 0, out
    runner = CliRunner()
    persisted = runner.invoke(cli, ["--json", "clones", "--persist"])
    assert persisted.exit_code == 0, persisted.output
    patch = cmd_postmortem._diff_for_commit("HEAD", root=tmp_path)
    check = runner.invoke(cli, ["--json", "critique"], input=patch)
    assert check.exit_code == 5, check.output
    critique = json.loads(check.stdout)
    assert not critique["summary"]["partial_success"], critique["check_status"]
    assert critique["summary"]["high_severity"] == 1
    assert critique["severity_breakdown"]["medium"] == 1
    result = runner.invoke(cli, ["--json", "pr-replay", "--range", "HEAD~2..HEAD"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert [(row["high"], row["medium"]) for row in report["commits"]] == [(1, 1), (1, 1)]
    review = report["review_suggestions"]
    assert len(review["what_review_would_have_blocked"]) == 2
    assert review["recurring_risk_classes"][0]["class"] == "impact"
    assert len(review["recurring_risk_classes"][0]["example_commits"]) == 2
    assert "suggested_roam_rules_yml" not in review


def test_partial_critique_preserves_low_severity_and_withholds_recommendation(history, monkeypatch):
    def partial(diff, *, subject):
        return {
            "summary": {"high_severity": 0, "findings": 1, "partial_success": True},
            "findings": [{"check": "intent", "severity": "low"}],
            "severity_breakdown": {"high": 0, "medium": 0, "low": 1},
        }

    monkeypatch.setattr(cmd_postmortem, "_critique_diff", partial)
    for n in range(2):
        (history / "a.py").write_text(f"value = {n}\n", encoding="utf-8")
        # A failed fixture commit must fail here, before replay sees a short range.
        subprocess.run(["git", "add", "--", "a.py"], cwd=history, check=True, capture_output=True, timeout=15)
        subprocess.run(
            ["git", "commit", "-qm", f"update {n}"], cwd=history, check=True, capture_output=True, timeout=15
        )
    result = CliRunner().invoke(cli, ["--json", "pr-replay", "--range", "HEAD~2..HEAD"])
    data = json.loads(result.stdout)
    assert data["summary"]["partial_success"] is True
    assert "incomplete" in data["summary"]["verdict"].lower()
    assert "incomplete" in data["report_markdown"].lower()
    assert data["review_suggestions"]["suggested_ci_gates"] == []
    assert [(c["low"], c["medium"]) for c in data["commits"]] == [(1, 0), (1, 0)]


def test_postmortem_uses_each_historical_subject_for_intent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "base.py").write_text("value = 1\n", encoding="utf-8")
    git_init(tmp_path)
    for name, subject in (("earlier", "remove obsolete function"), ("later", "add a function")):
        (tmp_path / f"{name}.py").write_text(f"def {name}():\n    return 3\n", encoding="utf-8")
        git_commit(tmp_path, subject)
    out, rc = index_in_process(tmp_path)
    assert rc == 0, out
    runner = CliRunner()
    setup = runner.invoke(cli, ["clones", "--persist"])
    assert setup.exit_code == 0, setup.output
    result = runner.invoke(cli, ["--json", "postmortem", "HEAD~2..HEAD"])
    assert result.exit_code == 0, result.output
    rows = {c["subject"]: c["kinds"] for c in json.loads(result.stdout)["commits"]}
    assert rows["add a function"] == []
    assert rows["remove obsolete function"] == ["intent x1"]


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
    skipped = CliRunner().invoke(cli, ["--json", "pr-replay", "--range", "HEAD~1..HEAD"])
    incomplete = json.loads(skipped.stdout)
    assert incomplete["summary"]["partial_success"]
    assert "Clean window" not in incomplete["report_markdown"]
    persisted = CliRunner().invoke(cli, ["--json", "clones", "--persist"])
    assert persisted.exit_code == 0, persisted.output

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
