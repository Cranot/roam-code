"""Verify preserves the scope of impacted tests that pytest cannot run."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from roam.cli import cli

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


@pytest.fixture
def mixed_project(project_factory, monkeypatch):
    root = project_factory(
        {
            "price.js": "export function total(qty) { return qty + 1; }\n",
            "price.test.js": "import {total} from './price.js';\nexport function check() { return total(2); }\n",
            "batch.py": "def twice(qty):\n    return qty * 2\n",
            "test_batch.py": "from batch import twice\n\ndef test_total():\n    assert twice(2) == 4\n",
        }
    )
    monkeypatch.chdir(root)
    return root


def verify(*files):
    run = CliRunner().invoke(cli, ["--json", "verify", "--checks", "tests", *files])
    assert run.exit_code in (0, 5), (run.output, run.exception)
    return run.exit_code, json.loads(run.stdout)


@pytest.mark.parametrize("target", ["price.js", "price.test.js"])
def test_native_test_is_not_an_empty_passing_pytest_check(mixed_project, target):
    code, data = verify(target)
    assert code == 5, data["summary"]
    assert data["summary"]["verification_complete"] is False
    category = data["categories"]["tests"]
    assert category["unsupported_test_files"] == ["price.test.js"]
    assert category["tests_total_impacted"] == 1
    assert category["tests_targeted"] == 0
    assert "test_execution" not in category


def test_mixed_check_retains_executed_pytest_and_unrun_native_test(mixed_project):
    code, data = verify("price.test.js", "test_batch.py")
    assert code == 5, data["summary"]
    category = data["categories"]["tests"]
    assert category["tests_total_impacted"] == 2
    assert category["tests_targeted"] == category["test_execution"]["passed"] == 1
    assert category["unsupported_test_files"] == ["price.test.js"]
    assert "tests_incomplete" in data["summary"]["incomplete_reasons"]


def test_python_only_check_still_passes(mixed_project):
    code, data = verify("batch.py")
    assert code == 0, data["summary"]
    category = data["categories"]["tests"]
    assert category["tests_total_impacted"] == category["tests_targeted"] == 1
    assert category["test_execution"]["passed"] == 1


def test_static_type_fixture_cannot_borrow_a_passing_pytest_result(project_factory, monkeypatch):
    root = project_factory(
        {
            "pyproject.toml": '[tool.mypy]\nfiles = ["tests/typing"]\n',
            "tests/typing/check_value.py": "from typing import assert_type\nassert_type(3, str)\n",
            "tests/test_value.py": "def test_value():\n    assert 3 == 3\n",
        }
    )
    monkeypatch.chdir(root)
    code, data = verify("tests/test_value.py", "tests/typing/check_value.py")
    assert code == 5, data["summary"]
    category = data["categories"]["tests"]
    assert category["unsupported_test_files"] == ["tests/typing/check_value.py"]
    assert category["tests_total_impacted"] == 2
    assert category["tests_targeted"] == category["test_execution"]["passed"] == 1


def test_native_gap_preserves_a_real_python_failure(mixed_project):
    (mixed_project / "test_batch.py").write_text("def test_total():\n    assert 2 == 3\n", encoding="utf-8")
    code, data = verify("price.test.js", "test_batch.py")
    assert code == 5
    category = data["categories"]["tests"]
    assert category["test_execution"]["failures"] == 1
    assert category["unsupported_test_files"] == ["price.test.js"]
    assert category["execution_state"] == "failed"


def test_verify_runs_literal_reader_and_preserves_unreadable_input(project_factory, monkeypatch):
    root = project_factory(
        {
            "lib/values.py": "def fee(): return 10\n",
            "tests/test_contract.py": (
                "from pathlib import Path\n"
                "def test_literal(): assert 'return 10' in Path('lib/values.py').read_text()\n"
            ),
            "tests/test_other.py": "def test_unrelated(): assert False\n",
        }
    )
    monkeypatch.chdir(root)
    code, data = verify("lib/values.py")
    assert code == 0
    category = data["categories"]["tests"]
    assert category["test_execution"]["passed"] == 1
    assert category["test_selection"]["targeted"] == [
        {"file": "tests/test_contract.py", "kind": "FILE_INPUT", "via": "lib/values.py"}
    ]
    text = CliRunner().invoke(cli, ["verify", "--checks", "tests", "--verbose", "lib/values.py"])
    assert text.exit_code == 0, text.output
    assert "tests/test_contract.py (FILE_INPUT via lib/values.py)" in text.stdout
    (root / "lib/values.py").write_text("def fee(): return 11\n")
    code, data = verify("lib/values.py")
    assert code == 5
    assert data["categories"]["tests"]["test_execution"]["failures"] == 1
    (root / "tests/test_other.py").write_text(
        "from pathlib import Path\ndef broken(: Path('lib/values.py').read_text()\n"
    )
    (root / "lib/values.py").write_text("def fee(): return 10\n")
    code, data = verify("lib/values.py")
    assert code == 5
    category = data["categories"]["tests"]
    assert category["test_execution"]["passed"] == 1
    assert category["test_selection"]["uninspected"] == ["tests/test_other.py"]
    assert data["summary"]["verification_complete"] is False


def test_explicit_tests_check_cannot_pass_without_candidates(project_factory, monkeypatch):
    root = project_factory({"billing.py": "def total(): return 42\n"})
    monkeypatch.chdir(root)
    code, data = verify("billing.py")
    assert code == 5
    category = data["categories"]["tests"]
    assert category["no_impacted_tests"]
    assert category["tests_total_impacted"] == category["tests_targeted"] == 0
    assert "test_execution" not in category
    assert not data["summary"]["verification_complete"]


def test_changed_definition_reaches_pytest_before_file_cap(project_factory, monkeypatch):
    from roam.commands.cmd_verify import _MAX_TEST_FILES

    original = "def other(): return 2\n\ndef total():\n    return 3\n"
    root = project_factory(
        {
            "prices.py": original,
            "tests/test_z_total.py": "from prices import total\ndef test_total(): assert total() == 3\n",
            **{
                f"tests/test_a_{idx:02d}.py": f"from prices import other\ndef test_other_{idx}(): assert other() == 2\n"
                for idx in range(_MAX_TEST_FILES)
            },
        }
    )
    monkeypatch.chdir(root)
    (root / "prices.py").write_text(original.replace("return 3", "return 4"))
    code, data = verify("prices.py")
    assert code == 5
    category = data["categories"]["tests"]
    assert category["capped"] and not data["summary"]["verification_complete"]
    assert category["test_execution"]["failures"] == 1
    assert category["test_execution"]["passed"] == _MAX_TEST_FILES - 1
    selection = category["test_selection"]
    assert selection["targeted"][0] == {
        "file": "tests/test_z_total.py",
        "kind": "DIRECT",
        "via": "prices.py:total",
    }
    assert len(selection["targeted"]) == _MAX_TEST_FILES
    assert selection["deferred_count"] == 1
    assert selection["deferred_sample"] == [f"tests/test_a_{_MAX_TEST_FILES - 1:02d}.py"]
    assert category["tests_total_impacted"] == _MAX_TEST_FILES + 1


def test_explicit_lines_prioritize_direct_tests_without_displacing_a_changed_test(project_factory, monkeypatch):
    from roam.commands import cmd_verify

    root = project_factory(
        {
            "values.py": "def alpha(): return 1\ndef beta(): return 2\n",
            "test_a.py": "from values import alpha\ndef test_a(): assert alpha() == 1\n",
            "test_b.py": "from values import beta\ndef test_b(): assert beta() == 2\n",
            "test_changed.py": "def test_changed(): pass\n",
        }
    )
    monkeypatch.chdir(root)
    monkeypatch.setattr(cmd_verify, "_MAX_TEST_FILES", 2)
    code, data = verify("values.py", "test_changed.py", "--changed-lines", "values.py:2")
    assert code == 5
    category = data["categories"]["tests"]
    assert category["test_execution"]["passed"] == 2
    assert category["test_selection"]["targeted"] == [
        {"file": "test_changed.py", "kind": "CHANGED_TEST"},
        {"file": "test_b.py", "kind": "DIRECT", "via": "values.py:beta"},
    ]
    assert category["test_selection"]["deferred_sample"] == ["test_a.py"]
    assert not data["summary"]["verification_complete"]


def test_pure_deletion_does_not_promote_the_surviving_neighbor():
    from roam.commands.cmd_verify import _collect_changed_line_ranges

    diff = "+++ b/values.py\n@@ -3,1 +2,0 @@\n-    return 3\n"
    assert _collect_changed_line_ranges(diff, additions_only=True) == {}
    assert _collect_changed_line_ranges(diff) == {"values.py": {2}}


def test_quoted_path_cannot_lend_its_change_to_previous_file():
    from roam.commands.cmd_verify import _collect_changed_line_ranges

    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"
        'diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\n'
        '--- "a/caf\\303\\251.py"\n+++ "b/caf\\303\\251.py"\n@@ -4 +4 @@\n-a\n+b\n'
        "diff --git a/drop.py b/drop.py\n--- a/drop.py\n+++ /dev/null\n@@ -2 +0,0 @@\n-a\n"
    )
    assert _collect_changed_line_ranges(diff) == {"a.py": {1}, "café.py": {4}}
