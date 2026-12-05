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
