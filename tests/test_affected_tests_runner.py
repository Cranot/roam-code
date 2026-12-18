"""Affected-test suggestions use repository evidence and real test cases."""

import json
import os
import subprocess

import pytest

from tests.conftest import git_init, index_in_process, invoke_cli


def test_python_self_checks_stay_review_only(project_factory, cli_runner):
    root = project_factory(
        {
            "catalog.py": (
                "def total(x): return x + 1\n"
                "def selftest():\n    assert total(1) == 2\n"
                "def selftest_helper(): return total(8)\n"
            ),
            "desk_selftest_orders.py": (
                "def exercise():\n    import catalog\n    return catalog.total(2)\n"
                "if __name__ == '__main__': exercise()\n"
            ),
            "selftest_type.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import catalog\n",
            "selftest_fake.py": "def run(): return 'import catalog'\n",
            "selftest_other.py": "import other.catalog\n",
            "ordinary.py": "import catalog\n",
        }
    )

    def scan(*args):
        result = invoke_cli(cli_runner, [*args, "catalog.py:total"], cwd=root)
        assert result.exit_code == 0, result.output
        return result.stdout

    for cmd in ("affected-tests", "test-map"):
        data = json.loads(scan("--json", cmd))
        assert "review" in data["summary"]["verdict"].lower()
        hints = {r["file"]: r for r in data["review_suggestions"]}
        assert set(hints) == {"catalog.py", "desk_selftest_orders.py"}
        assert hints["catalog.py"]["caller_line"] == 3
        assert hints["catalog.py"]["caller_symbol"] == "selftest"
        assert hints["desk_selftest_orders.py"]["module"] == "catalog"
        assert "desk_selftest_orders.py" in scan(cmd)
        if cmd == "affected-tests":
            assert data["tests"] == data["test_commands"] == data["test_files"] == []
            assert "selftest" not in scan(cmd, "--command")
        else:
            assert data["direct_tests"] == []


@pytest.fixture
def mixed_tests(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    for path, source in {
        "storage.ts": "export function useStorage() {}\n",
        "storage.test.ts": (
            "import { useStorage } from './storage'\nconst KEY = 'key'\nit('string', () => {\n  useStorage()\n})\n"
        ),
        "main.py": "def transform(): pass\n",
        "test_main.py": ("from main import transform\ndef test_transform():\n    transform()\n"),
        "package.json": json.dumps(
            {
                "scripts": {"test": "nr test:unit", "test:unit": "vitest"},
                "devDependencies": {"vitest": "^3", "playwright": "^1"},
            }
        ),
        "pytest.ini": "[pytest]\n",
        "ruff.toml": '[lint]\nselect = ["F401"]\n',
    }.items():
        (tmp_path / path).write_text(source, encoding="utf-8")
    git_init(tmp_path)
    output, status = index_in_process(tmp_path)
    assert status == 0, output
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_workflow_read_survives_mixed_edit(project_factory, cli_runner):
    workflow = ".github/workflows/release.yml"
    root = project_factory(
        {
            "pytest.ini": "[pytest]\n",
            workflow: "name: release\n",
            "main.py": "def twice(x): return x * 2\n",
            "tests/test_math.py": "from main import twice\ndef test_math(): assert twice(2) == 4\n",
            "tests/test_release.py": (
                "from pathlib import Path\n"
                "def test_release():\n"
                "    root = Path(__file__).resolve().parents[1]\n"
                "    assert 'release' in (root / '.github/workflows/release.yml').read_text()\n"
            ),
            "tests/test_noise.py": (
                "from pathlib import Path\n"
                "def test_noise(tmp_path):\n"
                "    # Path('.github/workflows/release.yml').read_bytes()\n"
                "    (tmp_path / '.github/workflows/release.yml').read_text()\n"
                "    Path('.github/workflows/release.yml').write_text('example')\n"
                "    Path('other/release.yml').read_bytes()\n"
            ),
        }
    )
    for name in (workflow, "main.py"):
        with (root / name).open("a") as out:
            out.write("# comment\n")
    subprocess.run(["git", "add", "--", workflow, "main.py"], cwd=root, check=True, timeout=15)
    output, status = index_in_process(root)
    assert status == 0, output

    def scan(*args):
        result = invoke_cli(cli_runner, list(args), cwd=root)
        assert result.exit_code == 0, result.output
        return result.stdout

    d = json.loads(scan("--json", "affected-tests", "--staged"))
    assert set(d["test_files"]) == {"tests/test_math.py", "tests/test_release.py"}
    assert d["summary"]["file_input"] == 1
    assert [(t["file"], t["via"]) for t in d["tests"] if t["kind"] == "FILE_INPUT"] == [
        ("tests/test_release.py", workflow)
    ]
    assert d["partial_success"] and d["unverified_config_paths"] == [workflow]
    assert "tests/test_release.py" in scan("affected-tests", "--staged", "--command")
    sarif = json.loads(scan("--sarif", "affected-tests", workflow))
    assert any(r["ruleId"] == "affected-tests/file-input" for r in sarif["runs"][0]["results"])


def test_literal_reader_not_fixture_or_documentation(project_factory, cli_runner):
    root = project_factory(
        {
            "pyproject.toml": "[project]\nname='demo'\n",
            "tests/test_contract.py": (
                "from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
                "def test_contract(): return (ROOT / 'pyproject.toml').read_bytes()\n"
            ),
            "tests/test_fixture.py": (
                "from pathlib import Path\n"
                "def test_fixture(tmp_path):\n"
                "    (tmp_path / 'pyproject.toml').read_text()\n"
                "    Path('pyproject.toml').write_text('')\n"
            ),
        }
    )
    d = json.loads(invoke_cli(cli_runner, ["--json", "affected-tests", "pyproject.toml"], cwd=root).stdout)
    assert d["test_files"] == ["tests/test_contract.py"]
    assert d["summary"]["partial_success"]


def test_node_source_reader_and_runner(project_factory, cli_runner):
    root = project_factory(
        {
            "public/client.js": "export const version = 1;\n",
            "test/merge.test.mjs": (
                "import { test } from 'node:test';\nimport fs from 'node:fs';\n"
                "const s = fs.readFileSync(new URL('../public/client.js', import.meta.url), 'utf8');\n"
                "test('client', () => s);\n"
            ),
            "test/other.test.mjs": (
                "import fs from 'node:fs';\n"
                "// fs.readFileSync(new URL('../public/client.js', import.meta.url));\n"
                "fs.readFileSync(new URL('./public/client.js', import.meta.url));\n"
            ),
        }
    )
    d = json.loads(invoke_cli(cli_runner, ["--json", "affected-tests", "public/client.js"], cwd=root).stdout)
    assert d["test_files"] == ["test/merge.test.mjs"]
    assert d["tests"][0]["kind"] == "FILE_INPUT"
    assert d["test_commands"][0]["command"] == "node --test test/merge.test.mjs"


def test_subprocess_input_requires_a_literal_path_and_default_cwd(project_factory, cli_runner):
    root = project_factory(
        {
            "sample/example.py": "value = 1\n",
            "tests/test_style.py": "import subprocess\ndef test_style(): subprocess.run(['ruff', 'check', 'sample/example.py'])\n",
            "tests/test_other.py": "import subprocess\ndef test_other(): subprocess.run(['ruff', 'sample/example.py'], cwd='other')\n",
        }
    )
    d = json.loads(invoke_cli(cli_runner, ["--json", "affected-tests", "sample/example.py"], cwd=root).stdout)
    assert d["test_files"] == ["tests/test_style.py"]
    assert d["tests"][0]["via"] == "sample/example.py"


def test_input_scan_discloses_unparseable_reader_and_keeps_good_reader(project_factory, cli_runner):
    root = project_factory(
        {
            "lib/input.py": "value = 1\n",
            "test_ok.py": "from pathlib import Path\ndef test_read(): Path('lib/input.py').read_text()\n",
            "test_bad.py": "from pathlib import Path\ndef test_bad(: Path('lib/input.py').read_text()\n",
        }
    )
    result = invoke_cli(cli_runner, ["--json", "affected-tests", "lib/input.py"], cwd=root)
    assert result.exit_code == 0, result.output
    d = json.loads(result.stdout)
    assert d["test_files"] == ["test_ok.py"]
    assert d["summary"]["partial_success"]
    assert d["uninspected_test_paths"] == ["test_bad.py"]


def test_node_runner_does_not_override_project_setup(tmp_path):
    from roam.output.test_commands import affected_test_commands

    test = "sample.test.mjs"
    (tmp_path / test).write_text("import test from 'node:test';\ntest('one', () => {});\n")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "npm run build && node --test"}}))
    assert affected_test_commands(tmp_path, [test]) == ([], [test])
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / test).write_text("// import test from 'node:test';\n")
    assert affected_test_commands(tmp_path, [test]) == ([], [test])


def test_imported_project_root_reader_is_a_candidate(project_factory, cli_runner):
    root = project_factory(
        {
            "pyproject.toml": "[project]\nname='demo'\n",
            "paths.py": "from pathlib import Path\ndef repo_root(): return Path(__file__).parent\n",
            "test_reader.py": (
                "from paths import repo_root\nROOT = repo_root()\n"
                "def test_read(): assert (ROOT / 'pyproject.toml').read_text()\n"
            ),
            "test_other.py": (
                "from paths import repo_root\n"
                "def test_read(): assert (repo_root('other') / 'pyproject.toml').read_text()\n"
            ),
        }
    )
    d = json.loads(invoke_cli(cli_runner, ["--json", "affected-tests", "pyproject.toml"], cwd=root).stdout)
    assert d["test_files"] == ["test_reader.py"]


def test_input_bindings_follow_local_imports_and_shadowing():
    from roam.commands.cmd_affected_tests import _python_file_inputs

    source = (
        "from pathlib import Path\n"
        "def test_fixture(Path): Path('fixture.txt').read_text()\n"
        "def test_local():\n"
        "    from helpers import repo_root\n"
        "    (repo_root() / 'expected.txt').read_text()\n"
        "def test_elsewhere(repo_root): (repo_root() / 'other.txt').read_bytes()\n"
    )
    targets = {"expected.txt", "fixture.txt", "other.txt"}
    assert _python_file_inputs(source, "tests/test_reads.py", targets) == {"expected.txt"}


def test_affected_tests_help_example_runs(mixed_tests, cli_runner):
    help_result = invoke_cli(cli_runner, ["affected-tests", "--help"])
    example = next(line.strip() for line in help_result.stdout.splitlines() if "roam affected-tests --staged" in line)
    actual = invoke_cli(cli_runner, example.split()[1:])
    assert actual.exit_code == 0, actual.output


def test_affected_tests_json_command_keeps_runner_fields(mixed_tests, cli_runner):
    plain = invoke_cli(cli_runner, ["affected-tests", "transform", "--command"])
    assert plain.exit_code == 0
    assert "pytest test_main.py" in plain.stdout.splitlines()

    result = invoke_cli(cli_runner, ["--json", "affected-tests", "transform", "--command"])
    assert result.exit_code == 0
    commands = json.loads(result.stdout)["test_commands"]
    assert [entry["command"] for entry in commands] == ["pytest test_main.py"]


def test_static_type_fixture_keeps_graph_evidence_without_a_pytest_command(project_factory, cli_runner):
    root = project_factory(
        {
            "pyproject.toml": '[tool.pytest.ini_options]\ntestpaths=["tests"]\n[tool.mypy]\nfiles=["tests/typing"]\n',
            "core.py": "class Base:\n    pass\n",
            "tests/typing/check_value.py": (
                "from typing import assert_type\nfrom core import Base\n"
                "class Derived(Base):\n    pass\nassert_type(Derived(), Derived)\n"
            ),
        }
    )
    path = "tests/typing/check_value.py"
    result = invoke_cli(cli_runner, ["--json", "affected-tests", "core.py"], cwd=root)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert path in data["test_files"]
    assert data["test_commands"] == []
    assert data["unknown_runner_files"] == [path]


@pytest.mark.parametrize(
    ("source", "extra_config"),
    [
        ("def test_real_case():\n    assert True\n", ""),
        ("import unittest\nclass Case(unittest.TestCase):\n    def test_api(self): pass\n", ""),
        ("def check_api(): pass\n", 'python_files=["check_*.py"]\npython_functions=["check_*"]\n'),
        ("def check_api(): pass\n", 'python_functions=["check_*"]\n'),
    ],
)
def test_typecheck_and_pytest_target_keeps_runnable_evidence(tmp_path, source, extra_config):
    from roam.output.test_commands import affected_test_commands

    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\n" + extra_config + '[tool.pyright]\ninclude=["tests/typing"]\n',
        encoding="utf-8",
    )
    target = "tests/typing/check_value.py"
    path = tmp_path / target
    path.parent.mkdir(parents=True)
    path.write_text("from typing import assert_type\nassert_type(3, int)\n" + source, encoding="utf-8")
    commands, unknown = affected_test_commands(tmp_path, [target])
    assert [entry["files"] for entry in commands] == [[target]]
    assert unknown == []


@pytest.mark.parametrize("with_code", [False, True])
def test_config_selection_is_explicitly_incomplete_even_with_candidates(mixed_tests, cli_runner, with_code):
    (mixed_tests / "ruff.toml").write_text('[lint]\nselect = ["F821"]\n', encoding="utf-8")
    files = ["ruff.toml"]
    if with_code:
        (mixed_tests / "main.py").write_text("def transform(): return 42\n", encoding="utf-8")
        files.append("main.py")
    subprocess.run(["git", "add", "--", *files], cwd=mixed_tests, check=True, timeout=15)
    output, status = index_in_process(mixed_tests)
    assert status == 0, output

    def scan(*args):
        result = invoke_cli(cli_runner, list(args))
        assert result.exit_code == 0, result.output
        return result.stdout

    data = json.loads(scan("--json", "affected-tests", "--staged"))
    assert data["summary"]["selection_scope"] == "static_candidates"
    assert data["summary"]["partial_success"] and data["partial_success"]
    assert data["unverified_config_paths"] == ["ruff.toml"]
    assert "configuration" in data["summary"]["verdict"].lower()
    assert data["test_files"] == (["test_main.py"] if with_code else [])
    assert "no tests affected" not in data["summary"]["verdict"].lower()
    assert "configuration" in scan("affected-tests", "--staged").lower()
    lines = scan("affected-tests", "--staged", "--command").splitlines()
    assert any(line.startswith("#") and "configuration" in line.lower() for line in lines)
    assert [line for line in lines if not line.startswith("#")] == (["pytest test_main.py"] if with_code else [])
    sarif = json.loads(scan("--sarif", "affected-tests", "--staged"))
    assert "configuration" in json.dumps(sarif["runs"][0]["invocations"]).lower()


def test_explicit_config_and_source_selection_remain_distinct(mixed_tests, cli_runner):
    config = invoke_cli(cli_runner, ["--json", "affected-tests", "ruff.toml"])
    assert config.exit_code == 0
    data = json.loads(config.stdout)
    assert data["unverified_config_paths"] == ["ruff.toml"]
    assert data["summary"]["partial_success"]
    normal = invoke_cli(cli_runner, ["--json", "affected-tests", "main.py"])
    assert normal.exit_code == 0
    known = json.loads(normal.stdout)
    assert "unverified_config_paths" not in known
    assert known["test_files"] == ["test_main.py"]


def test_empty_selection_makes_no_skip_claim(project_factory, cli_runner):
    root = project_factory({"unlinked.py": "def unused(): return 42\n"})
    result = invoke_cli(cli_runner, ["--json", "affected-tests", "unlinked.py"], cwd=root)
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert not data["test_files"]
    assert "no test candidates" in data["summary"]["verdict"].lower()
    assert "runtime inputs" in data["summary"]["verdict"].lower()


def test_affected_tests_staged_empty_with_explicit_target(mixed_tests, cli_runner):
    result = invoke_cli(cli_runner, ["--json", "affected-tests", "transform", "--staged"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["test_files"] == ["test_main.py"]


def test_affected_tests_missing_explicit_file_is_structured(mixed_tests, cli_runner):
    result = invoke_cli(cli_runner, ["--json", "affected-tests", "absent_module.py"])
    assert result.exit_code != 0
    summary = json.loads(result.stdout)["summary"]
    assert summary["partial_success"] is True
    assert "absent_module.py" in summary["verdict"]


@pytest.mark.parametrize("stage_known", [False, True], ids=["unindexed", "mixed"])
def test_staged_paths_use_exact_index_matches(project_factory, cli_runner, stage_known):
    project = project_factory(
        {
            "nested/fresh.py": "def different(): return 1\n",
            "core.py": "def known(): return 1\n",
            "tests/test_known.py": "from core import known\ndef test_known(): assert known() == 1\n",
            "tests/test_different.py": "from nested.fresh import different\ndef test_different(): assert different() == 1\n",
            "pytest.ini": "[pytest]\n",
        }
    )
    # Stage a new root file that has a suffix match in the existing index.
    (project / "fresh.py").write_text("def distinct(): return 2\n", encoding="utf-8")
    staged = ["fresh.py"]
    if stage_known:
        (project / "core.py").write_text("def known(): return 2\n", encoding="utf-8")
        staged.append("core.py")
    subprocess.run(["git", "add", "--", *staged], cwd=project, check=True, timeout=15)

    result = invoke_cli(cli_runner, ["--json", "affected-tests", "--staged"], cwd=project)
    data = json.loads(result.stdout)
    assert data["summary"]["unindexed_staged_files"] == 1
    assert data["unindexed_staged_paths"] == ["fresh.py"]
    assert data["summary"]["partial_success"] is True
    assert data["test_files"] == (["tests/test_known.py"] if stage_known else [])


def test_staged_tests_survive_missing_index_and_keep_helpers_separate(mixed_tests, cli_runner):
    files = {
        "tests/orders.test.ts": "it('saves', () => {})\n",
        "tests/Feature/OrderTest.php": "<?php class OrderTest { function testSave() {} }\n",
        "tests/Support/Writer.php": "<?php class Writer {}\n",
        "tests/helpers.ts": "export const id = 1\n",
        "tests/test_lost.py": "def test_lost(): pass\n",
    }
    for path, body in files.items():
        file = mixed_tests / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(body, encoding="utf-8")
    subprocess.run(["git", "add", "--", *files], check=True)
    (mixed_tests / "tests/test_lost.py").unlink()
    result = invoke_cli(cli_runner, ["--json", "affected-tests", "--staged"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["test_files"] == ["tests/Feature/OrderTest.php", "tests/orders.test.ts"]
    assert data["summary"]["changed_test"] == 2
    assert data["summary"]["partial_success"]
    assert data["summary"]["unindexed_staged_files"] == 5
    assert "2 test candidates" in data["summary"]["verdict"]
    assert all(t["kind"] == "CHANGED_TEST" and t["hops"] == 0 and t["via"] for t in data["tests"])
    assert {r["file"]: r["reason"] for r in data["staged_test_reviews"]} == {
        "tests/Support/Writer.php": "support_or_unclassified",
        "tests/helpers.ts": "support_or_unclassified",
        "tests/test_lost.py": "unavailable",
    }
    assert data["unknown_runner_files"] == ["tests/Feature/OrderTest.php"]
    text = invoke_cli(cli_runner, ["affected-tests", "--staged"]).stdout
    assert "CHANGED_TEST" in text and "tests/test_lost.py" in text
    commands = invoke_cli(cli_runner, ["affected-tests", "--staged", "--command"]).stdout
    assert "vitest" in commands and "orders.test.ts" in commands
    assert "helpers.ts" not in commands and "test_lost.py" not in commands


def test_staged_deletion_excludes_restored_file_from_graph_candidates(mixed_tests, cli_runner):
    # A removed Git path can still exist in the working tree.
    subprocess.run(["git", "rm", "--cached", "--", "test_main.py"], check=True)
    (mixed_tests / "main.py").write_text("def transform(): return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "--", "main.py"], check=True)
    data = json.loads(invoke_cli(cli_runner, ["--json", "affected-tests", "--staged"]).stdout)
    assert data["summary"]["partial_success"]
    assert data["test_files"] == data["test_commands"] == []
    assert data["staged_test_reviews"] == [{"file": "test_main.py", "reason": "deleted"}]


def test_staged_test_precedes_graph_expansion_and_bounds_review_list(mixed_tests, cli_runner):
    for path in ["main.py", "storage.ts", "storage.test.ts"]:
        with (mixed_tests / path).open("a", encoding="utf-8") as handle:
            handle.write("\n")
    (mixed_tests / "tests").mkdir()
    for i in range(10):
        (mixed_tests / "tests" / f"helper{i}.ts").write_text("export const id = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "--", "main.py", "storage.ts", "storage.test.ts", "tests"], check=True)
    data = json.loads(invoke_cli(cli_runner, ["--json", "affected-tests", "--staged"]).stdout)
    assert data["test_files"] == ["storage.test.ts", "test_main.py"]
    assert [t["kind"] for t in data["tests"]] == ["CHANGED_TEST", "DIRECT"]
    assert data["summary"]["staged_test_reviews"] == 10
    assert data["summary"]["staged_test_reviews_omitted"] == 2
    assert len(data["staged_test_reviews"]) == 8


def test_affected_tests_git_read_failure_is_distinct_from_empty(mixed_tests, cli_runner):
    # Break only this disposable project's Git index. Roam's SQLite index remains intact.
    (mixed_tests / ".git/index").write_bytes(b"invalid index")
    result = invoke_cli(cli_runner, ["--json", "affected-tests", "--staged"])
    data = json.loads(result.stdout)
    summary = data["summary"]
    assert summary["state"] == "git_error"
    assert summary["git_error"]
    assert summary["partial_success"] is True
    assert "no staged changes" not in summary["verdict"].lower()


@pytest.mark.parametrize("stage", ["clean", "git_error", "unindexed", "mixed"])
def test_staged_sarif_distinguishes_empty_from_incomplete(mixed_tests, cli_runner, stage):
    if stage == "git_error":
        (mixed_tests / ".git/index").write_bytes(b"invalid index")
    elif stage in {"unindexed", "mixed"}:
        (mixed_tests / "new_source.py").write_text("def extra(): pass\n", encoding="utf-8")
        files = ["new_source.py"]
        if stage == "mixed":
            (mixed_tests / "main.py").write_text("def transform(): return 42\n", encoding="utf-8")
            files.append("main.py")
        subprocess.run(["git", "add", "--", *files], cwd=mixed_tests, check=True, timeout=15)

    result = invoke_cli(cli_runner, ["--sarif", "affected-tests", "--staged"])
    run = json.loads(result.stdout)["runs"][0]
    notices = [
        notice["message"]["text"]
        for invocation in run.get("invocations", [])
        for notice in invocation.get("toolExecutionNotifications", [])
    ]
    if stage == "clean":
        assert notices == []
    elif stage == "git_error":
        assert any("git" in notice.lower() for notice in notices), notices
    else:
        assert any("index" in notice.lower() for notice in notices), notices
    paths = {r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] for r in run["results"]}
    assert paths == ({"test_main.py"} if stage == "mixed" else set())


def test_typescript_uses_vitest_and_python_uses_pytest(mixed_tests, cli_runner):
    js = invoke_cli(cli_runner, ["affected-tests", "useStorage"])
    py = invoke_cli(cli_runner, ["affected-tests", "transform"])
    assert js.exit_code == py.exit_code == 0, (js.output, py.output)
    assert "test_main.py::test_transform" in py.output
    assert "Run: pytest test_main.py" in py.output
    assert "Run: npx vitest run storage.test.ts" in js.output


def test_typescript_constant_is_not_a_named_test(mixed_tests, cli_runner):
    result = invoke_cli(cli_runner, ["--json", "affected-tests", "useStorage"])
    assert result.exit_code == 0, result.output
    tests = json.loads(result.output)["tests"]
    assert [(test["file"], test["symbol"], test["kind"]) for test in tests] == [
        ("storage.test.ts", None, "DIRECT"),
    ]


def test_unconfigured_typescript_does_not_guess_pytest(mixed_tests, cli_runner):
    (mixed_tests / "package.json").write_text('{"scripts": {"test": "echo jest"}}', encoding="utf-8")
    result = invoke_cli(cli_runner, ["affected-tests", "useStorage", "--command"])
    assert result.exit_code == 0, result.output
    # Contract change: editing a project file after indexing now prints a stale-index warning on stderr;
    # the command line is read from stdout.
    assert result.stdout.strip() == "# Unknown test runner for: storage.test.ts"


def test_preflight_suggests_vitest_for_typescript(mixed_tests, cli_runner):
    result = invoke_cli(cli_runner, ["preflight", "useStorage"])
    assert result.exit_code == 0, result.output
    assert "Suggested tests: npx vitest run storage.test.ts" in result.output


@pytest.mark.parametrize(
    ("scripts", "config", "contents", "runner", "command"),
    [
        (
            {"test": "vitest"},
            "vitest.config.ts",
            "import { configDefaults, defineConfig } from 'vitest/config';\n"
            "export default defineConfig({test: {exclude: [...configDefaults.exclude, 'e2e/**']}});",
            "vitest",
            "npx vitest run storage.test.ts",
        ),
        (
            {"test:unit": "vitest storage.test.ts", "test:e2e": "playwright test"},
            None,
            None,
            "vitest",
            "npx vitest run storage.test.ts",
        ),
        (
            {},
            "jest.config.js",
            "module.exports = {testMatch: ['**/__tests__/**/*.?([mc])[jt]s?(x)', "
            "'**/?(*.)+(spec|test).?([mc])[jt]s?(x)']};",
            "jest",
            "npx jest --runTestsByPath storage.test.ts",
        ),
    ],
    ids=["vitest-default-excludes", "unit-and-e2e-scripts", "jest-default-testmatch"],
)
def test_preflight_suggests_runner_for_common_js_layouts(
    mixed_tests, cli_runner, scripts, config, contents, runner, command
):
    from roam.output.test_commands import affected_test_commands

    (mixed_tests / "package.json").write_text(json.dumps({"scripts": scripts}), encoding="utf-8")
    if config:
        (mixed_tests / config).write_text(contents, encoding="utf-8")

    result = invoke_cli(cli_runner, ["preflight", "useStorage"])
    assert result.exit_code == 0, result.output
    assert f"Suggested tests: {command}" in result.output

    if runner == "jest":
        files = ["__tests__/nested/helper.cts", "spec.test.mjs", "bare.test.jsx", "src/helper.ts"]
        commands, unknown = affected_test_commands(mixed_tests, files)
        assert commands[0]["files"] == files[:-1]
        assert unknown == files[-1:]
    else:
        path = "e2e/storage.test.ts"
        commands, unknown = affected_test_commands(mixed_tests, [path])
        if config:
            assert (commands, unknown) == ([], [path])
        else:
            assert commands[0]["runner"] == "playwright"
            assert unknown == []


def test_preflight_keeps_legacy_command_for_non_pytest_runner(mixed_tests, cli_runner):
    result = invoke_cli(cli_runner, ["--json", "preflight", "useStorage"])
    assert result.exit_code == 0, result.output
    tests = json.loads(result.stdout)["tests"]
    assert tests["pytest_command"] == "npx vitest run storage.test.ts"
    assert tests["test_commands"][0]["command"] == tests["pytest_command"]


def test_attest_reports_signed_command_and_runner_metadata(mixed_tests, cli_runner):
    from hashlib import sha256

    source = mixed_tests / "main.py"
    source.write_text("def transform(): return 1\n", encoding="utf-8")
    result = invoke_cli(cli_runner, ["--json", "attest", "--sign"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    evidence = payload["evidence"]
    tests = evidence["tests"]
    assert tests["command"] == "pytest test_main.py"
    assert tests["test_run"]["test_commands"][0]["command"] == tests["command"]
    assert (
        payload["attestation"]["content_hash"]
        == "sha256:" + sha256(json.dumps(evidence, sort_keys=True, default=str).encode()).hexdigest()
    )

    result = invoke_cli(cli_runner, ["attest", "--format", "markdown"])
    assert result.exit_code == 0, result.output
    assert "- `pytest test_main.py`" in result.stdout
    assert "test_commands" not in result.stdout


@pytest.mark.parametrize(
    ("package", "expected"),
    [
        (
            {"scripts": {"test": "cross-env NODE_OPTIONS='--max-old-space-size=4096' npx jest"}},
            "npx jest --runTestsByPath storage.test.ts",
        ),
        ({"devDependencies": {"mocha": "^11"}}, "npx mocha storage.test.ts"),
        ({"scripts": {"test:e2e": "echo ready && playwright test"}}, r"npx playwright test 'storage\.test\.ts$'"),
        ({"scripts": {"test": 'echo ";" jest'}}, "# Unknown test runner for: storage.test.ts"),
        ({"scripts": {"test": "echo ready # ; jest"}}, "# Unknown test runner for: storage.test.ts"),
        ({"scripts": {"test": 'echo " && jest'}}, "# Unknown test runner for: storage.test.ts"),
        ({"scripts": {"test": "vitest && jest"}}, "# Unknown test runner for: storage.test.ts"),
    ],
)
def test_script_and_dependency_evidence(mixed_tests, cli_runner, package, expected):
    (mixed_tests / "package.json").write_text(json.dumps(package), encoding="utf-8")
    result = invoke_cli(cli_runner, ["affected-tests", "useStorage", "--command"])
    assert result.exit_code == 0, result.output
    # Contract change on Windows: command mode used to print the bare command.
    # A POSIX shell comment now identifies the required shell and keeps the command copyable.
    if os.name == "nt" and not expected.startswith("#"):
        expected = "# Run in a POSIX shell\n" + expected
    # Contract change: editing a project file after indexing now prints a stale-index warning on stderr;
    # the command line is read from stdout.
    assert "\n".join(result.stdout.splitlines()) == expected


def test_diff_suggests_the_repository_runner(mixed_tests, cli_runner):
    with (mixed_tests / "storage.ts").open("a", encoding="utf-8") as source:
        source.write("export const changed = 1\n")
    text = invoke_cli(cli_runner, ["diff", "--tests"])
    assert text.exit_code == 0, text.output
    assert "npx vitest run storage.test.ts" in text.output
    assert "pytest storage.test.ts" not in text.output
    data = json.loads(invoke_cli(cli_runner, ["--json", "diff", "--tests"]).output)
    tests = data["affected_tests"]
    assert [entry["runner"] for entry in tests["test_commands"]] == ["vitest"]
    assert tests["pytest_command"] == ""
    assert tests["unknown_runner_files"] == []


def test_plan_suggests_the_repository_runner(mixed_tests, cli_runner):
    text = invoke_cli(cli_runner, ["plan", "--symbol", "useStorage"])
    assert text.exit_code == 0, text.output
    assert "npx vitest run storage.test.ts" in text.output
    assert "pytest storage.test.ts" not in text.output
    data = json.loads(invoke_cli(cli_runner, ["--json", "plan", "--symbol", "useStorage"]).output)
    tests = data["tests"]
    assert [entry["runner"] for entry in tests["test_commands"]] == ["vitest"]
    assert tests["pytest_command"] == ""
    python = json.loads(invoke_cli(cli_runner, ["--json", "plan", "--symbol", "transform"]).output)
    assert python["tests"]["pytest_command"] == "pytest test_main.py"


@pytest.mark.parametrize(
    ("manifest", "metadata", "files", "runner", "command"),
    [
        (
            "go.mod",
            "module example.test/repo",
            ["app_test.go", "sub/api_test.go", "sub/db_test.go"],
            "go",
            "go test . ./sub",
        ),
        ("Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"', ["tests/app.rs"], "cargo", "cargo test"),
        ("Gemfile", 'gem "rspec"', ["spec/app_spec.rb"], "rspec", "bundle exec rspec spec/app_spec.rb"),
        (
            "web/package.json",
            '{"scripts":{"test":"vitest"}}',
            ["web/a b.test.ts"],
            "vitest",
            "(cd ./web && npx vitest run 'a b.test.ts')",
        ),
        (
            "pyproject.toml",
            '[project.optional-dependencies]\ntest = ["pytest>=8"]',
            ["tests/test_app.py"],
            "pytest",
            "pytest tests/test_app.py",
        ),
    ],
)
def test_runner_command_controls(tmp_path, manifest, metadata, files, runner, command):
    from roam.output.test_commands import affected_test_commands

    config = tmp_path / manifest
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(metadata, encoding="utf-8")
    commands, unknown = affected_test_commands(tmp_path, files)
    assert unknown == []
    assert commands == [{"runner": runner, "command": command, "shell": "posix", "files": files}]


@pytest.mark.parametrize(
    ("evidence", "contents"),
    [
        ("setup.cfg", "[tool:pytest]\n"),
        ("tox.ini", "[pytest]\n"),
        ("tests/conftest.py", ""),
        ("requirements-dev.txt", "# development\nPyTest >= 8\n"),
        ("requirements/test.txt", "pytest[extra]>=8\n"),
        ("requirements-dev.in", "pytest>=8\n"),
        ("pyproject.toml", '[tool.poetry.group.dev.dependencies]\npytest = "^8"\n'),
        ("pyproject.toml", '[tool.poetry.dev-dependencies]\npytest = "^8"\n'),
        ("pyproject.toml", '[tool.hatch.envs.test]\ndependencies = ["pytest>=8"]\n'),
    ],
)
def test_pytest_evidence_from_other_configurations(tmp_path, evidence, contents):
    from roam.output.test_commands import test_run_fields

    config = tmp_path / evidence
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(contents, encoding="utf-8")
    fields = test_run_fields(tmp_path, ["tests/test_app.py"])
    assert fields["pytest_command"] == "pytest tests/test_app.py"
    assert fields["unknown_runner_files"] == []


@pytest.mark.parametrize("manifest", ["gemfile", "gemspec", "standalone-gemspec"])
def test_rspec_rails_and_gemspec_dependencies(tmp_path, manifest):
    from roam.output.test_commands import affected_test_commands

    if manifest == "gemfile":
        (tmp_path / "Gemfile").write_text('gem "rspec-rails"\n', encoding="utf-8")
    else:
        if manifest == "gemspec":
            (tmp_path / "Gemfile").write_text("gemspec\n", encoding="utf-8")
        (tmp_path / "app.gemspec").write_text(
            'Gem::Specification.new do |spec|\n  spec.add_development_dependency "rspec", "~> 3"\nend\n',
            encoding="utf-8",
        )
    commands, unknown = affected_test_commands(tmp_path, ["spec/app_spec.rb"])
    assert unknown == []
    prefix = "rspec" if manifest == "standalone-gemspec" else "bundle exec rspec"
    assert commands[0]["runner"] == "rspec"
    assert commands[0]["command"] == f"{prefix} spec/app_spec.rb"


@pytest.mark.parametrize("evidence", ["script-name", "e2e-script", "playwright-config", "script-glob"])
def test_javascript_runner_follows_each_file(tmp_path, evidence):
    from roam.output.test_commands import affected_test_commands

    scripts = {"test": "vitest"}
    if evidence in {"script-name", "e2e-script"}:
        scripts["test:e2e" if evidence == "script-name" else "e2e"] = "playwright test"
    elif evidence == "playwright-config":
        (tmp_path / "playwright.config.ts").write_text(
            'export default defineConfig({testDir: "./e2e"});', encoding="utf-8"
        )
    else:
        scripts["test:browser"] = 'mocha "e2e/**/*.spec.ts"'
    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts}), encoding="utf-8")

    files = ["src/unit.test.ts", "e2e/login.spec.ts"]
    commands, unknown = affected_test_commands(tmp_path, files)
    assert unknown == []
    assert [(entry["runner"], entry["files"]) for entry in commands] == [
        ("vitest", files[:1]),
        ("mocha" if evidence == "script-glob" else "playwright", files[1:]),
    ]


@pytest.mark.parametrize(
    ("scripts", "files", "expected_runners", "unknown_files"),
    [
        ({"test:unit": "vitest"}, ["src/a.test.ts"], [("vitest", ["src/a.test.ts"])], []),
        (
            {"test:unit": "vitest", "test:e2e": "playwright test"},
            ["unit/a.test.ts", "e2e/login.spec.ts"],
            [("vitest", ["unit/a.test.ts"]), ("playwright", ["e2e/login.spec.ts"])],
            [],
        ),
        (
            {"test:unit": "vitest", "test:integration": "jest"},
            ["src/a.test.ts", "tests/api/b.test.ts"],
            [],
            ["src/a.test.ts", "tests/api/b.test.ts"],
        ),
        (
            {"test:unit": "vitest --dir src", "test:e2e": "playwright test"},
            ["src/a.test.ts", "tests/smoke.spec.ts"],
            [],
            ["src/a.test.ts", "tests/smoke.spec.ts"],
        ),
    ],
    ids=["sole-unit-script", "labeled-paths", "unscoped-integration", "unscoped-e2e"],
)
def test_unit_runner_requires_scope_with_multiple_scripts(tmp_path, scripts, files, expected_runners, unknown_files):
    from roam.output.test_commands import affected_test_commands

    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts}), encoding="utf-8")
    commands, unknown = affected_test_commands(tmp_path, files)
    assert ([(entry["runner"], entry["files"]) for entry in commands], unknown) == (expected_runners, unknown_files)


@pytest.mark.parametrize("script", ["karma start", "react-scripts test", "node --test"])
def test_explicit_unknown_runner_supersedes_dev_dependencies(tmp_path, script):
    from roam.output.test_commands import affected_test_commands

    package = {"scripts": {"test": script}, "devDependencies": {"mocha": "^11"}}
    (tmp_path / "package.json").write_text(json.dumps(package), encoding="utf-8")
    assert affected_test_commands(tmp_path, ["app.test.js"]) == ([], ["app.test.js"])


@pytest.mark.parametrize(
    ("runner", "argument"),
    [("jest", "./-a b.test.ts"), ("playwright test", r"(^|/)-a\ b\.test\.ts$")],
)
def test_suggested_commands_declare_shell_and_protect_leading_dash(tmp_path, runner, argument):
    import shlex

    from roam.output.test_commands import affected_test_commands

    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": runner}}), encoding="utf-8")
    commands, unknown = affected_test_commands(tmp_path, ["-a b.test.ts"])
    assert unknown == []
    assert shlex.split(commands[0]["command"])[-1] == argument
    assert commands[0]["shell"] == "posix"


@pytest.mark.parametrize("args", [["diff", "--tests"], ["plan", "--symbol", "useStorage"]])
def test_unknown_runner_is_separate_from_run_commands(mixed_tests, cli_runner, args):
    (mixed_tests / "package.json").write_text('{"scripts":{"test":"karma start"}}', encoding="utf-8")
    with (mixed_tests / "storage.ts").open("a", encoding="utf-8") as source:
        source.write("export const changed = 1\n")
    result = invoke_cli(cli_runner, args)
    assert result.exit_code == 0, result.output
    assert "Unknown test runner for: storage.test.ts" in result.output
    assert "Run: Unknown test runner" not in result.output
    if args[0] == "plan":
        assert "   Runner detection: Unknown test runner" in result.output


def test_compile_probe_preserves_non_pytest_commands(mixed_tests, cli_runner, monkeypatch):
    from roam.plan import compiler

    result = invoke_cli(cli_runner, ["--json", "affected-tests", "useStorage"])
    assert result.exit_code == 0, result.output
    affected = json.loads(result.output)
    monkeypatch.setattr(compiler, "_run_roam", lambda *args, **kwargs: affected)
    probe = compiler._probe_test_impact_for_task("which tests cover `useStorage`?", [], str(mixed_tests))
    assert probe["test_impact"]["test_commands"] == affected["test_commands"]
    assert probe["test_impact"]["test_commands"][0]["runner"] == "vitest"
    assert probe["test_impact"]["pytest_command"] == ""
    assert "`test_commands`" in probe["test_impact_definition"]


def test_windows_text_identifies_posix_test_commands(mixed_tests, cli_runner, monkeypatch):
    from roam.output import test_commands

    monkeypatch.setattr(test_commands, "_WINDOWS", True, raising=False)
    with (mixed_tests / "storage.ts").open("a", encoding="utf-8") as source:
        source.write("export const changed = 1\n")
    for args in (
        ["affected-tests", "useStorage"],
        ["preflight", "useStorage"],
        ["plan", "--symbol", "useStorage"],
        ["diff", "--tests"],
    ):
        text = invoke_cli(cli_runner, args)
        assert text.exit_code == 0, text.output
        assert "npx vitest run storage.test.ts (POSIX shell)" in text.output
    result = invoke_cli(cli_runner, ["affected-tests", "useStorage", "--command"])
    # Contract change: editing a project file after indexing now prints a stale-index warning on stderr;
    # the command line is read from stdout.
    assert result.stdout.splitlines() == ["# Run in a POSIX shell", "npx vitest run storage.test.ts"]


def test_compile_refreshes_runner_after_manifest_edit(mixed_tests):
    from roam.plan import compiler

    manifest = mixed_tests / "package.json"
    task = "which tests cover `useStorage`?"
    for runner in ("jest", "vitest"):
        manifest.write_text(json.dumps({"scripts": {"test": runner}}), encoding="utf-8")
        probe = compiler._probe_test_impact_for_task(task, [], str(mixed_tests))
        assert probe["test_impact"]["test_commands"][0]["runner"] == runner


def test_dynamic_auxiliary_script_does_not_hide_unit_runner(tmp_path):
    from roam.output.test_commands import affected_test_commands

    package = {"scripts": {"test": "vitest", "test:e2e": "runner=$(select_runner)"}}
    (tmp_path / "package.json").write_text(json.dumps(package), encoding="utf-8")
    unit, e2e = "src/unit.test.ts", "e2e/login.spec.ts"
    commands, unknown = affected_test_commands(tmp_path, [unit, e2e])
    assert [entry["command"] for entry in commands] == ["npx vitest run src/unit.test.ts"]
    assert unknown == [e2e]


def test_preflight_budget_keeps_commands_when_affected_paths_are_large():
    from roam.output.formatter import budget_truncate_json

    files = [f"tests/test_preflight_scenario_{index}.py" for index in range(500)]
    commands = [{"runner": "pytest", "command": f"pytest {files[0]}", "shell": "posix", "files": files[:1]}]
    envelope = {
        "command": "preflight",
        "summary": {"verdict": "Review affected tests"},
        "tests": {"total": len(files), "test_files": files, "test_commands": commands},
    }

    limited = budget_truncate_json(envelope, 500)
    assert limited["tests"]["test_commands"] == commands
    assert limited["tests"]["total"] == len(files)
    emitted = len(limited["tests"]["test_files"])
    assert 0 < emitted < len(files)
    assert limited["tests"]["test_files"] == files[:emitted]
    assert limited["summary"]["emitted_counts"]["tests.test_files"] == emitted
    assert limited["summary"]["partial_success"] is True
    assert budget_truncate_json(envelope, 0)["tests"]["test_files"] == files


def test_django_feature_review_stays_out_of_selected_tests(project_factory, cli_runner):
    """A view can use a feature that an API test exercises through a URL."""
    api_test = "def test_patch(client): assert client.patch('/update/').status_code == 200\n"
    view = (
        "from common.custom_fields import validate_payload\n"
        "from common.models import load_customer\n"
        "def update(data):\n"
        "    load_customer()\n"
        "    return validate_payload(data)\n"
    )
    files = {
        "pytest.ini": "[pytest]\n",
        "manage.py": "from django.core.management import execute_from_command_line\n",
        "common/custom_fields.py": "def validate_payload(data): return data\ndef other_function(): pass\n",
        "common/models.py": "def load_customer(): pass\n",
        "leads/views/edit.py": view + "def patch(data):\n    return validate_payload(data)\n",
        "leads/views/other.py": view,
        "leads/csv_import.py": view,
        "leads/submissions.py": view,
        "leads/tests/test_models.py": api_test,
        "cases/views.py": view,
        "accounts/views.py": view,
        "accounts/tests/test_custom_fields.py": (
            "from common.custom_fields import validate_payload\ndef test_direct(): validate_payload({})\n"
        ),
        "unrelated/views.py": "from common.custom_fields import other_function\ndef report(): other_function()\n",
        "test_only/tests/test_direct.py": (
            "from common.custom_fields import validate_payload\ndef test_direct(): validate_payload({})\n"
        ),
        "plain/views.py": view,
        "plain/tests/test_custom_fields.py": api_test,
    }
    for app in ("leads", "cases", "accounts", "unrelated", "test_only"):
        files[f"{app}/apps.py"] = "from django.apps import AppConfig\nclass Config(AppConfig): pass\n"
        files.setdefault(f"{app}/tests/test_custom_fields.py", api_test)
    root = project_factory(files)

    def scan(*args):
        result = invoke_cli(cli_runner, list(args), cwd=root)
        assert result.exit_code == 0, result.output
        return result.stdout

    target = "validate_payload"
    data = json.loads(scan("--json", "affected-tests", target))
    selected = {"accounts/tests/test_custom_fields.py", "test_only/tests/test_direct.py"}
    assert set(data["test_files"]) == {t["file"] for t in data["tests"]} == selected
    expected = ["cases/tests/test_custom_fields.py", "leads/tests/test_custom_fields.py"]
    reviews = data.get("review_suggestions", [])
    assert [r["file"] for r in reviews] == expected
    assert [r["caller_file"] for r in reviews] == ["cases/views.py", "leads/views/edit.py"]
    assert all(r["caller_line"] == 5 and r["target_symbol"] == target for r in reviews)
    assert all(r["target_file"] == "common/custom_fields.py" for r in reviews)
    assert [(s["caller_file"], s["caller_line"]) for s in reviews[1]["additional_call_sites"]] == [
        ("leads/views/edit.py", 7),
        ("leads/views/other.py", 5),
        ("leads/csv_import.py", 5),
    ]
    assert reviews[1]["call_sites_omitted"] == 1
    assert reviews[1]["additional_call_sites"][0]["caller_symbol"] == "patch"
    assert "additional_call_sites" not in reviews[0]
    assert data["summary"]["test_files"] == len(selected)
    assert data["summary"]["review_suggestions"] == len(expected)
    assert "review" in data["summary"]["verdict"].lower()
    text = scan("affected-tests", target)
    assert "Review only" in text
    assert "leads/views/edit.py:7" in text and "1 more call site" in text
    commands = scan("affected-tests", target, "--command")
    sarif = scan("--sarif", "affected-tests", target)
    for path in expected:
        assert path in text
        assert path not in commands and path not in sarif
        assert path not in data["pytest_command"] and path not in json.dumps(data["test_commands"])
    assert not json.loads(scan("--json", "affected-tests", "load_customer")).get("review_suggestions")


def test_django_feature_review_requires_django_and_bounds_review_only_results(project_factory, cli_runner):
    files = {"shared/order_rules.py": "def calculate_fee(): return 42\n"}
    for app in ("plain", *(f"customer{i}" for i in range(9))):
        source = "local" if app == "plain" else "django"
        files[f"{app}/apps.py"] = f"from {source}.apps import AppConfig\nclass Config(AppConfig): pass\n"
        files[f"{app}/views.py"] = "from shared.order_rules import calculate_fee\ndef order(): return calculate_fee()\n"
        files[f"{app}/tests/test_order_rules.py"] = "def test_order(client): client.get('/order/')\n"
    root = project_factory(files)

    def scan(*args):
        result = invoke_cli(cli_runner, list(args), cwd=root)
        assert result.exit_code == 0, result.output
        return result.stdout

    target = "shared/order_rules.py"
    data = json.loads(scan("--json", "affected-tests", target))
    assert data["tests"] == data["test_files"] == data["test_commands"] == []
    assert data["summary"]["review_suggestions"] == 9
    assert data["summary"]["review_suggestions_omitted"] == 1
    assert [r["file"] for r in data["review_suggestions"]] == [
        f"customer{i}/tests/test_order_rules.py" for i in range(8)
    ]
    assert "Showing 8 of 9" in scan("affected-tests", target)
    assert "test_order_rules.py" not in scan("affected-tests", target, "--command")
    assert not json.loads(scan("--json", "affected-tests", "calculate_fe")).get("review_suggestions")
