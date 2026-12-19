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


def test_verify_promotes_a_real_directory_reader_over_possible_launches(project_factory, monkeypatch):
    from roam.commands import cmd_affected_tests
    from roam.commands.cmd_verify import _MAX_TEST_FILES

    reader = "tests/test_z_contract.py"
    decoys = [f"tests/test_a_{idx:02d}.py" for idx in range(_MAX_TEST_FILES)]
    root = project_factory(
        {
            "lib/jobs/tax.py": "def rate(): return 10\n",
            reader: (
                "from pathlib import Path\n"
                "def test_sources():\n"
                "    for file in Path('lib').rglob('*.py'):\n"
                "        assert 'return 99' not in file.read_text()\n"
            ),
            **{p: "def test_other(): assert True\n" for p in decoys},
        }
    )
    monkeypatch.chdir(root)
    (root / "lib/jobs/tax.py").write_text("def rate(): return 99\n")

    def possible_launches(*args, **kwargs):
        return [
            dict(file=p, symbol=None, symbol_kind=None, kind="CLI_POSSIBLE", hops=None, via="run")
            for p in [*decoys, reader]
        ]

    monkeypatch.setattr(cmd_affected_tests, "_gather_affected_tests", possible_launches)
    code, data = verify("lib/jobs/tax.py")
    assert code == 5
    category = data["categories"]["tests"]
    assert category["capped"] and not data["summary"]["verification_complete"]
    assert category["test_execution"]["failures"] == 1
    assert category["test_execution"]["passed"] == _MAX_TEST_FILES - 1
    assert category["execution_state"] == "failed"
    assert category["test_selection"]["targeted"][0] == {
        "file": reader,
        "kind": "FILE_INPUT",
        "via": "lib/jobs/tax.py",
    }
    assert category["test_selection"]["deferred_count"] == 1
    assert category["tests_total_impacted"] == len(decoys) + 1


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
    assert category["execution_state"] == "incomplete"
    assert category["tests_failed"] == 0
    assert category["score"] == 0 and not data["summary"]["verification_complete"]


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


def test_uninspected_js_import_cannot_discard_usable_python_tests(project_factory, monkeypatch):
    from roam.languages import js_imports

    root = project_factory(
        {
            "src/fees.ts": "export const fees = { daily: 2 }\n",
            "tests/side.test.js": "import '../src/fees'\nit('starts', () => {})\n",
            "tests/test_fee.py": "def test_fee(): assert 1 + 1 == 2\n",
        }
    )
    monkeypatch.chdir(root)
    code, data = verify("src/fees.ts", "tests/test_fee.py")
    assert code == 5
    assert data["categories"]["tests"]["unsupported_test_files"] == ["tests/side.test.js"]

    def missing_parser(*args, **kwargs):
        raise js_imports.JsImportSyntaxUnavailable("syntax unavailable")

    monkeypatch.setattr(js_imports, "js_module_specifiers", missing_parser)
    code, data = verify("src/fees.ts", "tests/test_fee.py")
    assert code == 5 and not data["summary"]["verification_complete"]
    category = data["categories"]["tests"]
    assert category["test_execution"]["passed"] == 1
    assert category["test_selection"]["uninspected"] == ["tests/side.test.js"]
    assert category["execution_state"] == "incomplete"
    assert category["score"] == 0


def test_capped_launch_counts_cover_deferred_and_unsupported_files(project_factory, monkeypatch):
    from roam.commands import cmd_affected_tests, cmd_verify

    named = "tests/test_named.py"
    wildcard = [f"tests/test_any_{i:02}.py" for i in range(28)]
    root = project_factory(
        {
            "core.py": "def api(): return 1\n",
            **{path: "def test_api(): assert True\n" for path in [named, *wildcard]},
            "tests/side.test.js": "it('runs', () => {})\n",
        }
    )
    monkeypatch.chdir(root)

    def launchers(*args, **kwargs):
        return [
            {"file": path, "kind": "CLI_POSSIBLE", "via": "api" if path == named else "_COMMANDS[*]"}
            for path in [named, *wildcard, "tests/side.test.js"]
        ]

    monkeypatch.setattr(cmd_verify, "_MAX_TEST_FILES", 2)
    monkeypatch.setattr(cmd_affected_tests, "_gather_affected_tests", launchers)
    code, data = verify("core.py")
    assert code == 5
    category = data["categories"]["tests"]
    selection = category["test_selection"]
    assert selection["targeted"][0]["file"] == named
    assert category["test_execution"]["passed"] == 2
    assert len(selection["deferred_sample"]) == 25
    assert selection["deferred_by_kind"] == {"cli_possible": 27}
    assert selection["cli_wildcard_files"] == {"targeted": 1, "deferred": 27, "unsupported": 1}
    assert selection["unsupported_count"] == 1
    assert category["tests_total_impacted"] == (
        category["tests_targeted"] + selection["deferred_count"] + selection["unsupported_count"]
    )
    text = CliRunner().invoke(cli, ["verify", "--checks", "tests", "--verbose", "core.py"])
    assert text.exit_code == 5, text.output
    assert "27 deferred, 1 unsupported" in text.stdout
    assert "Unresolved CLI launches" in text.stdout
    assert "tests/side.test.js (unsupported)" in text.stdout
