"""The output-side verify MODE: config / freedom / auto-select / toggle.

These exercise the selection layer that combines conservative default checks
with diff-sensitive auto-selection.
"""

from __future__ import annotations

import json

import click
import pytest

from roam.commands.cmd_verify import (
    _ALL_CHECKS,
    _DEFAULT_CHECKS,
    _compute_composite,
    _is_import_resolution_source_path,
    auto_select_checks,
    load_verify_config,
    resolve_selected_checks,
    write_verify_enabled,
)


def test_config_defaults_when_absent(tmp_path):
    cfg = load_verify_config(tmp_path)
    assert cfg["enabled"] is True
    assert cfg["checks"] is None
    assert cfg["auto"] is False


def test_toggle_off_then_on(tmp_path):
    write_verify_enabled(tmp_path, False)
    assert load_verify_config(tmp_path)["enabled"] is False
    write_verify_enabled(tmp_path, True)
    assert load_verify_config(tmp_path)["enabled"] is True


def test_config_checks_filtered_and_threshold(tmp_path):
    (tmp_path / ".roam").mkdir()
    (tmp_path / ".roam" / "verify.yaml").write_text("checks: [syntax, bogus, naming]\nthreshold: 90\n")
    cfg = load_verify_config(tmp_path)
    assert cfg["checks"] == ["syntax", "naming"]  # unknown 'bogus' dropped
    assert cfg["threshold"] == 90


def test_auto_select_python_source(tmp_path, monkeypatch):
    monkeypatch.delenv("ROAM_VERIFY_DEAD", raising=False)
    monkeypatch.delenv("ROAM_VERIFY_N1", raising=False)
    sel = auto_select_checks(["src/foo.py"])
    assert {"naming", "imports", "error_handling", "syntax"} <= set(sel)
    assert {"dead", "n1"} <= set(sel)
    assert "dead" not in _DEFAULT_CHECKS
    assert "n1" not in _DEFAULT_CHECKS


def test_auto_select_test_only_skips_naming(tmp_path):
    # a test file is not "non-test source" → naming/duplicates not unlocked,
    # but it's still .py so the Python checks run.
    sel = auto_select_checks(["tests/test_foo.py"])
    assert "naming" not in sel
    assert "syntax" in sel


def test_auto_select_docs_unlocks_command_examples(tmp_path):
    sel = auto_select_checks(["docs/command-reference.md"])
    assert "command_examples" in sel
    assert "claims" in sel
    assert "command_examples" not in _DEFAULT_CHECKS
    assert "claims" not in _DEFAULT_CHECKS


def test_import_resolution_source_path_filter():
    assert _is_import_resolution_source_path("src/app.py")
    assert _is_import_resolution_source_path("frontend/App.tsx")
    assert _is_import_resolution_source_path("app/Models/User.php")

    assert not _is_import_resolution_source_path("README.md")
    assert not _is_import_resolution_source_path("action.yml")
    assert not _is_import_resolution_source_path("pyproject.toml")


def test_resolve_precedence(tmp_path):
    cfg = {"enabled": True, "checks": ["naming"], "auto": False, "threshold": None}
    # explicit --checks wins
    assert resolve_selected_checks("syntax,duplicates", False, cfg, []) == ["duplicates", "syntax"]
    # --auto wins over config.checks
    assert {"syntax", "error_handling"} <= set(resolve_selected_checks(None, True, cfg, ["a.py"]))
    # config.checks when neither flag set
    assert resolve_selected_checks(None, False, cfg, []) == ["naming"]
    # nothing set → the conservative defaults, not higher-FP structural checks.
    empty = {"enabled": True, "checks": None, "auto": False, "threshold": None}
    assert resolve_selected_checks(None, False, empty, []) == list(_DEFAULT_CHECKS)
    assert "complexity" not in resolve_selected_checks(None, False, empty, [])
    assert "taint" not in resolve_selected_checks(None, False, empty, [])
    # `--checks all` opts into every available check incl. complexity + cycles
    assert resolve_selected_checks("all", False, empty, []) == list(_ALL_CHECKS)


@pytest.mark.parametrize("value", ["test", "test,syntax", "syntax,", ",syntax", "syntax,,tests", "", " ", "all,syntax"])
def test_explicit_checks_never_fall_back(value):
    with pytest.raises(click.UsageError, match="INVALID_OPTIONS.*--checks"):
        resolve_selected_checks(value, True, {"checks": ["syntax"]}, ["app.py"])


def test_explicit_checks_preserve_order_and_deduplicate():
    assert resolve_selected_checks(" tests, syntax,tests ", True, {}, []) == ["syntax", "tests"]
    assert resolve_selected_checks(" ALL ", True, {}, []) == list(_ALL_CHECKS)


@pytest.mark.parametrize(
    "args",
    [
        ["--checks", "test,syntax", "--summary"],
        ["--checks", "test", "--checks", "syntax"],
        ["--checks", "syntax,", "--report"],
        ["--checks", "", "--off"],
    ],
)
def test_invalid_checks_refused_before_index_or_toggle(tmp_path, monkeypatch, cli_runner, args):
    from roam.cli import cli

    monkeypatch.chdir(tmp_path)
    result = cli_runner.invoke(cli, ["--json", "verify", *args])
    assert result.exit_code == 2, result.output
    output = json.loads(result.stdout)
    assert output["error_code"] == "INVALID_OPTIONS"
    assert output["summary"]["state"] == "invalid_checks"
    assert output["summary"]["checks_run"] == []
    assert output["summary"]["partial_success"] is True
    assert output["summary"]["verification_complete"] is False
    assert output["_meta"]["cacheable"] is False
    assert not (tmp_path / ".roam" / "verify.yaml").exists()
    assert not (tmp_path / ".roam" / "index.db").exists()


def test_explicit_checks_text_error_names_misspelling(tmp_path, monkeypatch, cli_runner):
    from roam.cli import cli

    monkeypatch.chdir(tmp_path)
    result = cli_runner.invoke(cli, ["verify", "--checks", "test,syntax"])
    assert result.exit_code == 2, result.output
    assert "INVALID_OPTIONS" in result.output and "'test'" in result.output and "--checks" in result.output
    assert "Did you mean 'tests'?" in " ".join(result.output.split())


def test_repeated_checks_retain_explicit_test_requirement(tmp_path, monkeypatch, cli_runner):
    from roam.cli import cli

    monkeypatch.chdir(tmp_path)
    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")
    indexed = cli_runner.invoke(cli, ["index"])
    assert indexed.exit_code == 0, indexed.output
    result = cli_runner.invoke(cli, ["--json", "verify", "--checks", "tests", "--checks", "syntax", "app.py"])
    assert result.exit_code == 5, result.output
    summary = json.loads(result.stdout)["summary"]
    assert summary["checks_run"] == ["syntax", "tests"]
    assert "tests_incomplete" in summary["incomplete_reasons"]


def test_structural_checks_available_and_opt_in():
    # complexity + cycles exist as checks but are NOT in the default set
    assert "complexity" in _ALL_CHECKS and "cycles" in _ALL_CHECKS
    assert "complexity" not in _DEFAULT_CHECKS and "cycles" not in _DEFAULT_CHECKS
    # auto unlocks them on a Python edit (that's when they regress)
    sel = auto_select_checks(["src/foo.py"])
    assert "complexity" in sel and "cycles" in sel


def test_restore_loss_check_is_advisory_by_default():
    # restore_loss is conservative enough for the default surface, while the
    # Python-edit auto tier remains focused on diff-sensitive checks.
    sel = auto_select_checks(["src/foo.py"])
    assert "restore_loss" in _ALL_CHECKS
    assert "restore_loss" in _DEFAULT_CHECKS
    assert "restore_loss" not in sel


def test_tests_check_auto_on_by_default_env_reversible(monkeypatch):
    # the EXECUTABLE-signal check is available, NOT in the always-on default
    # set, but auto-selected by default on a Python edit (the impacted-test run
    # is the #1 signal a behavioral regression trips even when static is green).
    # Reversible: ROAM_VERIFY_TESTS=0 takes it back out of auto.
    from roam.commands.cmd_verify import _ALL_CHECKS, _DEFAULT_CHECKS

    assert "tests" in _ALL_CHECKS
    assert "tests" not in _DEFAULT_CHECKS
    monkeypatch.delenv("ROAM_VERIFY_TESTS", raising=False)
    assert "tests" in auto_select_checks(["src/foo.py"])  # default ON
    monkeypatch.setenv("ROAM_VERIFY_TESTS", "1")
    assert "tests" in auto_select_checks(["src/foo.py"])
    monkeypatch.setenv("ROAM_VERIFY_TESTS", "0")  # kill switch
    assert "tests" not in auto_select_checks(["src/foo.py"])
    # --all and explicit --checks unlock it regardless of the env default
    assert "tests" in resolve_selected_checks("all", False, {}, [])
    assert resolve_selected_checks("tests", False, {}, []) == ["tests"]


def test_breaking_guardrail_auto_on_by_default_env_reversible(monkeypatch):
    # the breaking-change guardrail is auto-selected by default on a Python edit
    # and fully reversible via ROAM_VERIFY_BREAKING.
    from roam.commands.cmd_verify import _ALL_CHECKS, _DEFAULT_CHECKS

    assert "breaking" in _ALL_CHECKS and "breaking" not in _DEFAULT_CHECKS
    monkeypatch.delenv("ROAM_VERIFY_BREAKING", raising=False)
    assert "breaking" in auto_select_checks(["src/foo.py"])  # default ON
    monkeypatch.setenv("ROAM_VERIFY_BREAKING", "0")
    assert "breaking" not in auto_select_checks(["src/foo.py"])


def test_taint_gate_opt_in_only(monkeypatch):
    # taint is FP-prone: available + explicit/--all selectable, but auto only
    # when ROAM_VERIFY_TAINT=1 (default OFF).
    from roam.commands.cmd_verify import _ALL_CHECKS

    assert "taint" in _ALL_CHECKS
    monkeypatch.delenv("ROAM_VERIFY_TAINT", raising=False)
    assert "taint" not in auto_select_checks(["src/foo.py"])  # default OFF
    monkeypatch.setenv("ROAM_VERIFY_TAINT", "1")
    assert "taint" in auto_select_checks(["src/foo.py"])
    assert "taint" in resolve_selected_checks("all", False, {}, [])


def test_pytest_failure_parsing():
    from roam.commands.cmd_verify import _PYTEST_FAIL_RE

    out = (
        "tests/test_a.py::test_one PASSED\n"
        "FAILED tests/test_b.py::test_two - assert 1 == 2\n"
        "ERROR tests/test_c.py::test_three\n"
    )
    nodes = sorted(set(_PYTEST_FAIL_RE.findall(out)))
    assert nodes == ["tests/test_b.py::test_two", "tests/test_c.py::test_three"]


def test_composite_renormalizes_over_subset():
    cats = {"naming": {"score": 100}, "syntax": {"score": 0}}
    # weights naming 0.25 + syntax 0.15 = 0.40 → (25 + 0) / 0.40 = 62.5 → 62
    assert _compute_composite(cats, ["naming", "syntax"]) == 62
    # default (all checks, all perfect) unchanged
    assert _compute_composite({c: {"score": 100} for c in _ALL_CHECKS}) == 100
