"""Regression tests: ``constitution apply`` must only run roam commands.

``required_checks`` templates come from the repo-local
``.roam/constitution.yml`` -- a file that arrives with a cloned repo.
``apply_constitution`` used to hand the template's argv straight to
``subprocess.run``, so a template such as ``sh -c ...`` executed an
arbitrary command when an agent applied the gate. The documented
contract is that required checks name *roam* commands, so apply now
validates every template in the gate before running any of them:
the template must be exactly ``roam <registered-command> [args...]``.
Bare verbs (``health``), other binaries, absolute paths, unknown roam
commands, global flags before the verb, placeholder verbs, and shell
operators are all rejected, and one invalid template fails the whole
gate without executing the valid ones.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from conftest import git_init, invoke_cli  # noqa: E402

from roam.constitution.loader import (  # noqa: E402
    Constitution,
    apply_constitution,
    check_constitution,
    constitution_path,
    init_constitution,
)


@pytest.fixture(autouse=True)
def _constitution_commands_run_in_declared_mode(monkeypatch):
    """This suite tests constitution behavior, not dispatch-mode denials."""
    monkeypatch.setenv("ROAM_AGENT_MODE", "autonomous_pr")
    monkeypatch.delenv("ROAM_MODE_ENFORCEMENT", raising=False)


def _constitution(templates: list[str]) -> Constitution:
    return Constitution(
        version=1,
        sources={},
        required_checks={"before_edit": templates},
        modes={},
        policy={},
        metadata_signals={},
    )


def _recording_runner(called: list[list[str]]):
    def fake_runner(argv, cwd, timeout):
        called.append(list(argv))
        return (0, "ok\n", "")

    return fake_runner


@pytest.mark.parametrize(
    "template",
    [
        "sh -c 'echo pwned'",
        "python3 -c 'print(1)'",
        "/bin/echo pwned",
        "./evil.sh",
        "health",
        "preflight ${symbol}",
        "roam totally-not-a-command",
        "roam",
        "roam --json health",
        "roam --override-mode health",
        "roam ${symbol}",
        "",
        "   ",
        "roam health; echo pwned",
        "roam health && echo pwned",
        "roam health\necho pwned",
        "'roam health",
        "roam.exe health",
        "ROAM health",
    ],
)
def test_apply_rejects_non_allowlisted_templates(tmp_path, template):
    called: list[list[str]] = []
    report = apply_constitution(
        tmp_path,
        _constitution([template]),
        gate="before_edit",
        variables={"symbol": "health"},
        runner=_recording_runner(called),
    )
    assert called == [], f"template {template!r} must not reach the runner"
    assert report.state == "failed"
    assert report.any_failed is True
    assert len(report.results) == 1
    assert report.results[0].exit_code == 2
    assert report.results[0].skipped is False
    assert "rejected" in report.results[0].verdict


def test_apply_validates_whole_gate_before_running_anything(tmp_path):
    called: list[list[str]] = []
    report = apply_constitution(
        tmp_path,
        _constitution(["roam health", "sh -c 'echo pwned'", "roam doctor"]),
        gate="before_edit",
        runner=_recording_runner(called),
    )
    # The valid checks around the invalid one must not run either:
    # validation is all-or-nothing for the gate.
    assert called == []
    assert report.state == "failed"
    assert report.any_failed is True
    assert "validation failed" in report.summary_verdict
    assert "no commands run" in report.summary_verdict
    by_command = {r.command: r for r in report.results}
    assert by_command["sh"].exit_code == 2
    assert by_command["health"].skipped is True
    assert by_command["doctor"].skipped is True


def test_apply_runs_allowlisted_roam_commands(tmp_path):
    called: list[list[str]] = []
    report = apply_constitution(
        tmp_path,
        _constitution(
            [
                "roam health",
                "roam pr-bundle validate --strict",
                "roam preflight ${symbol}",
                'roam search "a;b"',
            ]
        ),
        gate="before_edit",
        variables={"symbol": "useThemeClasses"},
        runner=_recording_runner(called),
    )
    assert called == [
        ["roam", "health"],
        ["roam", "pr-bundle", "validate", "--strict"],
        ["roam", "preflight", "useThemeClasses"],
        ["roam", "search", "a;b"],
    ]
    assert report.state == "ok"
    assert report.passed_count == 4


def test_apply_allows_deprecated_roam_alias(tmp_path):
    # ``check`` treats deprecated aliases as resolved; apply matches it
    # so an old constitution keeps working while it is migrated.
    called: list[list[str]] = []
    report = apply_constitution(
        tmp_path,
        _constitution(["roam churn"]),
        gate="before_edit",
        runner=_recording_runner(called),
    )
    assert called == [["roam", "churn"]]
    assert report.state == "ok"


def test_check_flags_templates_apply_would_reject(tmp_path):
    constitution = _constitution(["health", "sh -c 'echo pwned'", "roam health"])
    report = check_constitution(tmp_path, constitution)
    assert report.ok is False
    resolved = {c.command: c.resolved for c in report.commands}
    assert resolved == {
        "health": False,
        "sh -c 'echo pwned'": False,
        "roam health": True,
    }


def test_cli_apply_strict_rejects_arbitrary_command(tmp_path, cli_runner):
    proj = tmp_path / "cproj"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")
    (proj / "app.py").write_text("def main():\n    return 0\n")
    git_init(proj)
    init_constitution(proj, force=True)
    constitution_path(proj).write_text(
        "version: 1\n"
        "metadata: {}\n"
        "sources: {}\n"
        "required_checks:\n"
        "  before_edit:\n"
        "    - sh -c 'echo pwned'\n"
        "modes: {}\n"
        "policy: {}\n"
        "metadata_signals: {}\n",
        encoding="utf-8",
    )

    result = invoke_cli(
        cli_runner,
        ["constitution", "apply", "--gate", "before_edit", "--strict"],
        cwd=proj,
        json_mode=True,
    )
    assert result.exit_code == 5, result.output
    data = json.loads(result.output)
    assert data["summary"]["state"] == "failed"
    assert data["summary"]["failed"] == 1
    assert "rejected" in data["results"][0]["verdict"]
