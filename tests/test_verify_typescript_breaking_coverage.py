"""Verify reports the limits of TypeScript caller-compatibility evidence."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from roam.cli import cli

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


@pytest.fixture
def project(project_factory, monkeypatch):
    root = project_factory(
        {
            "ui.ts": "export function isPlainKey(key: string) { return key.length > 0; }\n",
            "uses.ts": "import { isPlainKey } from './ui';\nexport const active = isPlainKey('k');\n",
            "api.py": "def calculate(value):\n    return value\n",
            "consumer.py": "from api import calculate\n\ndef run():\n    return calculate(1)\n",
        }
    )
    monkeypatch.chdir(root)
    return root


def change_typescript(project, extra):
    (project / "ui.ts").write_text(
        f"export function isPlainKey(key: string, {extra}) {{ return key.length > 0; }}\n", encoding="utf-8"
    )


def verify(*args, json_mode=True):
    argv = ["--json", "verify"] if json_mode else ["verify"]
    result = CliRunner().invoke(cli, [*argv, *args])
    assert result.exit_code in (0, 5), (result.output, result.exception)
    return result.exit_code, json.loads(result.stdout) if json_mode else result.output


@pytest.mark.parametrize("extra,expected_code", [("extra: string", 5), ("extra?: string", 0)])
@pytest.mark.parametrize("mode", [[], ["--auto"]])
def test_default_and_auto_bound_their_pass_without_rejecting_compatible_edits(project, extra, expected_code, mode):
    change_typescript(project, extra)
    code, data = verify(*mode, "ui.ts")
    assert code == expected_code, data["summary"]
    coverage = data["summary"]["typescript_call_compatibility"]
    if expected_code:
        assert data["summary"]["verification_complete"] is False
        assert data["summary"]["verdict"].startswith("FAIL")
        assert "typescript_call_compatibility_unverified" in data["summary"]["incomplete_reasons"]
        assert coverage["arity_increases"][0]["symbol"] == "isPlainKey"
    else:
        assert data["summary"]["verdict"] == "PASS"
        assert coverage["state"] == "not_assessed"
    assert data["summary"]["typescript_call_compatibility"]["target_file_count"] == 1
    assert any("TypeScript" in risk for risk in data["agent_contract"]["risks"])


@pytest.mark.parametrize("mode", [[], ["--summary"], ["--report"]])
def test_text_qualifies_the_verdict_in_each_display_mode(project, mode):
    change_typescript(project, "extra: string")
    code, output = verify(*mode, "ui.ts", json_mode=False)
    assert code == (0 if "--report" in mode else 5)
    assert "TypeScript call compatibility" in output
    assert "type check" in output


def test_explicit_typescript_breaking_check_is_incomplete(project):
    change_typescript(project, "extra: string")
    code, data = verify("--checks", "breaking", "ui.ts")
    assert code == 5
    assert data["summary"]["verification_complete"] is False
    assert "breaking_incomplete" in data["summary"]["incomplete_reasons"]
    assert data["categories"]["breaking"]["score"] == 0
    assert "TypeScript" in data["categories"]["breaking"]["unavailable_reason"]
    assert data["categories"]["breaking"]["violation_count"] == 0


@pytest.mark.parametrize("mixed", [False, True])
def test_real_python_violation_survives_mixed_scope(project, mixed):
    (project / "api.py").write_text("def calculate(value, factor):\n    return value * factor\n", encoding="utf-8")
    targets = ["api.py"]
    if mixed:
        change_typescript(project, "extra?: string")
        targets.append("ui.ts")
    code, data = verify("--checks", "breaking", *targets)
    assert code == 5
    breaking = data["categories"]["breaking"]
    assert any(v["hard_block"] and "calculate" in v["message"] for v in breaking["violations"])
    assert data["summary"]["verification_complete"] is (not mixed)
    assert ("breaking_incomplete" in data["summary"].get("incomplete_reasons", [])) is mixed


@pytest.mark.parametrize(
    "signature",
    [
        "key: string, extra = 'x'",
        "key: string, ...extra: string[]",
        "this: void, key: string",
        "key: string, extra: void",
    ],
)
def test_compatible_parameter_forms_do_not_raise_an_arity_gap(project, signature):
    (project / "ui.ts").write_text(f"export function isPlainKey({signature}) {{ return true; }}\n", encoding="utf-8")
    code, data = verify("ui.ts")
    assert code == 0
    assert data["summary"]["typescript_call_compatibility"]["arity_increases"] == []


def test_overload_and_explicit_syntax_are_not_automatic_arity_gates(project):
    (project / "ui.ts").write_text(
        "export function isPlainKey(key: string): boolean;\n"
        "export function isPlainKey(key: string, extra: string = '') { return true; }\n",
        encoding="utf-8",
    )
    assert verify("ui.ts")[0] == 0
    change_typescript(project, "extra: string")
    code, data = verify("--checks", "syntax", "ui.ts")
    assert code == 0
    assert data["summary"]["checks_run"] == ["syntax"]


def test_staged_only_default_discovers_the_change_and_does_not_claim_callers_are_broken(project):
    import subprocess

    change_typescript(project, "extra: string")
    (project / "uses.ts").write_text(
        "import { isPlainKey } from './ui';\nexport const active = isPlainKey('k', 'x');\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "ui.ts", "uses.ts"], cwd=project, check=True)
    code, data = verify("--auto")
    assert code == 5
    coverage = data["summary"]["typescript_call_compatibility"]
    assert (
        coverage["baseline_commit"]
        == subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=project, text=True).strip()
    )
    assert coverage["target_file_count"] == 2
    assert coverage["arity_file_states"] == {"compared": 1, "no_comparable_export": 1}
    gap = next(v for v in data["violations"] if v.get("symbol") == "isPlainKey")
    assert "unverified" in gap["message"]
    assert "type check" in gap["fix"]


def test_comparison_counts_unparsed_and_missing_baselines(project):
    from roam.commands import cmd_verify

    (project / "added.ts").write_text("export const v = 1;\n", encoding="utf-8")
    (project / "ui.ts").write_text("export function isPlainKey(\n", encoding="utf-8")
    paths = ["added.ts", "ui.ts"]
    coverage = cmd_verify._typescript_call_coverage(project, paths, True)
    assert coverage["arity_file_states"] == {"no_baseline_file": 1, "unparsed_file": 1}
    assert coverage["target_file_count"] == 2
    assert not coverage["arity_increases"]


def test_auto_cap_cannot_mask_a_late_required_parameter(project, monkeypatch):
    from roam.commands import cmd_verify
    from tests.conftest import git_commit

    monkeypatch.setattr(cmd_verify, "_MAX_BREAKING_FILES", 1)
    (project / "aaa.ts").write_text("export const used = false;\n", encoding="utf-8")
    git_commit(project)
    change_typescript(project, "extra: string")
    code, data = verify("--auto", "aaa.ts", "ui.ts")
    assert code == 5
    assert data["summary"]["typescript_call_compatibility"]["arity_increases"][0]["symbol"] == "isPlainKey"

    (project / "aaa.ts").write_text("export const used = true;\n", encoding="utf-8")
    code, data = verify("--auto", "aaa.ts", "ui.ts")
    assert code == 5
    assert data["summary"]["verification_complete"] is False
    assert "typescript_arity_scan_incomplete" in data["summary"]["incomplete_reasons"]


def test_auto_opt_out_preserves_explicit_breaking_request(project, monkeypatch):
    monkeypatch.setenv("ROAM_VERIFY_BREAKING", "0")
    change_typescript(project, "extra: string")
    code, data = verify("--auto")
    assert code == 0
    assert data["summary"]["typescript_call_compatibility"]["arity_file_states"] == {"not_requested": 1}
    code, data = verify("--checks", "breaking")
    assert code == 5 and not data["summary"]["verification_complete"]
