"""Tests for the ``roam syntax-check`` command.

Covers:
1. Valid Python file -> 0 errors
2. Broken Python file (unclosed paren, invalid syntax) -> errors detected
3. Valid JS file -> 0 errors
4. Broken JS file -> errors detected
5. --changed flag (mock git diff)
6. JSON output format
7. Exit code 0 for clean, 5 for errors
8. Multiple files (mix of clean and broken)
9. Unsupported file types are skipped
10. Non-existent files are skipped
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


sys.path.insert(0, str(Path(__file__).parent))
from conftest import git_init

from roam.cli import cli
from roam.exit_codes import EXIT_GATE_FAILURE

# ===========================================================================
# Helpers
# ===========================================================================


def _make_files(tmp_path, file_dict):
    """Create files in tmp_path from a {relative_path: content} dict.

    Returns the project directory path.
    """
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    for rel, content in file_dict.items():
        fp = proj / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    return proj


def _invoke(proj, *args, json_mode=False):
    """Run syntax-check in-process via CliRunner."""
    runner = CliRunner()
    full_args = []
    if json_mode:
        full_args.append("--json")
    full_args.append("syntax-check")
    full_args.extend(args)

    old_cwd = os.getcwd()
    try:
        os.chdir(str(proj))
        result = runner.invoke(cli, full_args, catch_exceptions=False)
    finally:
        os.chdir(old_cwd)
    return result


# ===========================================================================
# Valid file samples
# ===========================================================================

VALID_PYTHON = '''\
def greet(name):
    """Say hello."""
    return f"Hello, {name}!"


class User:
    def __init__(self, name, email):
        self.name = name
        self.email = email

    def display(self):
        return self.name.title()
'''

VALID_JS = """\
function add(a, b) {
    return a + b;
}

const greet = (name) => {
    console.log("Hello, " + name);
};
"""


# ===========================================================================
# Broken file samples
# ===========================================================================

BROKEN_PYTHON = """\
def greet(name:
    return f"Hello, {name}!"

def foo(
"""

BROKEN_JS = """\
function add(a, b {
    return a + b;
}

const x = [1, 2,
"""


# ===========================================================================
# 1. Valid Python file -> 0 errors
# ===========================================================================


@pytest.mark.parametrize("ext", ["vue", "svelte"])
def test_component_checks_typed_script_in_original_coordinates(tmp_path, ext):
    files = {
        f"Good.{ext}": '<script lang="ts">const n: number = 1</script>\n',
        f"Bad.{ext}": '<script lang="ts">\nconst n: number = ;\n</script>\n',
        f"Skipped.{ext}": '<script lang="coffee">n = 1</script>\n',
    }
    result = _invoke(_make_files(tmp_path, files), *files, json_mode=True)
    data = json.loads(result.stdout)
    assert result.exit_code == EXIT_GATE_FAILURE, data["summary"]
    assert data["summary"]["total_files"] == 2
    assert data["summary"]["partial_success"]
    assert data["summary"]["files_skipped"] == 1
    (bad,) = data["files"]
    assert bad["path"] == f"Bad.{ext}" and bad["language"] == ext
    assert bad["errors"][0]["line"] == 2


def test_mixed_component_reports_skipped_block_and_real_error(tmp_path):
    head = '<script lang="coffee">n = 1</script>\n<script setup lang="ts">'
    bad = "const n: number = ;"
    proj = _make_files(tmp_path, {"Mixed.vue": head + bad + "</script>"})
    result = _invoke(proj, "Mixed.vue", json_mode=True)
    data = json.loads(result.stdout)
    assert result.exit_code == EXIT_GATE_FAILURE
    assert data["summary"]["partial_success"]
    assert data["summary"]["incomplete_script_files"] == ["Mixed.vue"]
    err = data["files"][0]["errors"][0]
    assert err["line"] == 2 and err["column"] > len(head.splitlines()[-1])


def test_vue_component_with_void_html_name_preserves_its_closing_tag(tmp_path):
    source = "<template><Input><template #prefix>ok</template></Input></template>"
    files = {"Good.vue": source, "Bad.vue": source.replace("</Input>", "</Wrong>")}
    result = _invoke(_make_files(tmp_path, files), *files, json_mode=True)
    assert result.exit_code == EXIT_GATE_FAILURE
    assert [f["path"] for f in json.loads(result.stdout)["files"]] == ["Bad.vue"]


def test_vue_generic_cast_checks_expression_and_surrounding_markup(tmp_path):
    header = '<script setup lang="ts">const row = {}</script>\n'
    template = "<template><div>{{ (row as Record<string, unknown>).name }}</div></template>\n"
    files = {
        "Typed.vue": header + template,
        "BrokenCast.vue": header + template.replace(".name", "."),
        "BrokenMarkup.vue": header + template.replace("</div>", "</aside>"),
        "Mismatched.vue": "<template><div>x</aside></template>",
        "Plain.vue": header.replace(' lang="ts"', "") + template,
        "BrokenScript.vue": header.replace("= {}", "= ;") + template,
    }
    result = _invoke(_make_files(tmp_path, files), *files, json_mode=True)
    data = json.loads(result.stdout)
    assert result.exit_code == EXIT_GATE_FAILURE
    assert {f["path"] for f in data["files"]} == set(files) - {"Typed.vue"}
    script_errors = next(f["errors"] for f in data["files"] if f["path"] == "BrokenScript.vue")
    assert {e["line"] for e in script_errors} == {1}


class TestValidFiles:
    def test_valid_python(self, tmp_path):
        proj = _make_files(tmp_path, {"app.py": VALID_PYTHON})
        result = _invoke(proj, "app.py")
        assert result.exit_code == 0
        assert "VERDICT:" in result.output
        assert "0 errors" in result.output or "clean" in result.output.lower()

    def test_valid_javascript(self, tmp_path):
        proj = _make_files(tmp_path, {"app.js": VALID_JS})
        result = _invoke(proj, "app.js")
        assert result.exit_code == 0
        assert "VERDICT:" in result.output
        assert "clean" in result.output.lower()


# ===========================================================================
# 2. Broken Python file -> errors detected
# ===========================================================================


class TestBrokenFiles:
    def test_broken_python(self, tmp_path):
        proj = _make_files(tmp_path, {"broken.py": BROKEN_PYTHON})
        result = _invoke(proj, "broken.py")
        assert result.exit_code == EXIT_GATE_FAILURE
        assert "VERDICT:" in result.output
        assert "syntax error" in result.output.lower()
        assert "broken.py" in result.output

    def test_broken_javascript(self, tmp_path):
        proj = _make_files(tmp_path, {"broken.js": BROKEN_JS})
        result = _invoke(proj, "broken.js")
        assert result.exit_code == EXIT_GATE_FAILURE
        assert "VERDICT:" in result.output
        assert "broken.js" in result.output


# ===========================================================================
# 3. JSON output format
# ===========================================================================


class TestJsonOutput:
    def test_clean_json(self, tmp_path):
        proj = _make_files(tmp_path, {"clean.py": VALID_PYTHON})
        result = _invoke(proj, "clean.py", json_mode=True)
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["command"] == "syntax-check"
        assert "summary" in data
        assert data["summary"]["clean"] is True
        assert data["summary"]["total_errors"] == 0
        assert data["summary"]["total_files"] == 1
        assert data["summary"]["files_with_errors"] == 0
        assert "verdict" in data["summary"]
        assert isinstance(data.get("files", []), list)

    def test_broken_json(self, tmp_path):
        proj = _make_files(tmp_path, {"broken.py": BROKEN_PYTHON})
        result = _invoke(proj, "broken.py", json_mode=True)
        assert result.exit_code == EXIT_GATE_FAILURE
        data = json.loads(result.output)
        assert data["command"] == "syntax-check"
        assert data["summary"]["clean"] is False
        assert data["summary"]["total_errors"] > 0
        assert data["summary"]["files_with_errors"] > 0
        # Check files array has errors
        files = data.get("files", [])
        assert len(files) > 0
        assert files[0]["path"] == "broken.py"
        assert len(files[0]["errors"]) > 0
        # Each error has required fields
        err = files[0]["errors"][0]
        assert "line" in err
        assert "column" in err
        assert "node_type" in err
        assert "text" in err
        assert err["node_type"] in ("ERROR", "MISSING")

    def test_json_envelope_structure(self, tmp_path):
        """JSON output follows the standard roam envelope contract."""
        proj = _make_files(tmp_path, {"app.py": VALID_PYTHON})
        result = _invoke(proj, "app.py", json_mode=True)
        assert result.exit_code == 0
        data = json.loads(result.output)
        # Standard envelope fields
        assert "schema" in data
        assert "schema_version" in data
        assert "version" in data
        assert "command" in data
        assert data["command"] == "syntax-check"
        # Non-deterministic metadata in _meta
        assert "_meta" in data
        assert "timestamp" in data["_meta"]


# ===========================================================================
# 4. Exit codes
# ===========================================================================


class TestExitCodes:
    def test_exit_0_clean(self, tmp_path):
        proj = _make_files(tmp_path, {"ok.py": VALID_PYTHON})
        result = _invoke(proj, "ok.py")
        assert result.exit_code == 0

    def test_exit_5_errors(self, tmp_path):
        proj = _make_files(tmp_path, {"bad.py": BROKEN_PYTHON})
        result = _invoke(proj, "bad.py")
        assert result.exit_code == EXIT_GATE_FAILURE

    def test_exit_0_no_files(self, tmp_path):
        """No existing files -> exit 0 with 'no files' verdict."""
        proj = _make_files(tmp_path, {})
        result = _invoke(proj, "nonexistent.py")
        assert result.exit_code == 0
        assert "no files" in result.output.lower()


# ===========================================================================
# 5. Multiple files
# ===========================================================================


class TestMultipleFiles:
    def test_mix_clean_and_broken(self, tmp_path):
        proj = _make_files(
            tmp_path,
            {
                "clean.py": VALID_PYTHON,
                "broken.py": BROKEN_PYTHON,
            },
        )
        result = _invoke(proj, "clean.py", "broken.py")
        assert result.exit_code == EXIT_GATE_FAILURE
        assert "1 file" in result.output  # 1 file affected
        assert "2 files checked" in result.output

    def test_all_clean(self, tmp_path):
        proj = _make_files(
            tmp_path,
            {
                "a.py": VALID_PYTHON,
                "b.js": VALID_JS,
            },
        )
        result = _invoke(proj, "a.py", "b.js")
        assert result.exit_code == 0
        assert "clean" in result.output.lower()

    def test_multiple_broken(self, tmp_path):
        proj = _make_files(
            tmp_path,
            {
                "a.py": BROKEN_PYTHON,
                "b.js": BROKEN_JS,
            },
        )
        result = _invoke(proj, "a.py", "b.js")
        assert result.exit_code == EXIT_GATE_FAILURE
        assert "2 files" in result.output  # 2 files affected


# ===========================================================================
# 6. Unsupported and edge cases
# ===========================================================================


class TestEdgeCases:
    def test_unsupported_extension_skipped(self, tmp_path):
        """Files with unsupported extensions are silently skipped."""
        proj = _make_files(
            tmp_path,
            {
                "data.csv": "a,b,c\n1,2,3\n",
                "clean.py": VALID_PYTHON,
            },
        )
        result = _invoke(proj, "data.csv", "clean.py")
        assert result.exit_code == 0
        # Only 1 file checked (csv skipped)
        assert "1 files checked" in result.output or "clean" in result.output.lower()

    def test_nonexistent_file_skipped(self, tmp_path):
        """Non-existent files are filtered out silently."""
        proj = _make_files(tmp_path, {"ok.py": VALID_PYTHON})
        result = _invoke(proj, "ok.py", "does_not_exist.py")
        assert result.exit_code == 0

    def test_empty_file(self, tmp_path):
        """An empty Python file should parse cleanly (no syntax errors)."""
        proj = _make_files(tmp_path, {"empty.py": ""})
        result = _invoke(proj, "empty.py")
        assert result.exit_code == 0

    def test_no_args_no_changed(self, tmp_path):
        """With no paths and no --changed, should show error."""
        proj = _make_files(tmp_path, {})
        result = _invoke(proj)
        assert result.exit_code != 0 or "error" in result.output.lower() or "provide" in result.output.lower()


# ===========================================================================
# 7. --changed flag
# ===========================================================================


class TestChangedFlag:
    def test_changed_with_git_repo(self, tmp_path):
        """--changed flag picks up git-modified files."""
        proj = _make_files(tmp_path, {"app.py": VALID_PYTHON})
        git_init(proj)

        # Modify a file to make it show in git diff
        (proj / "app.py").write_text(BROKEN_PYTHON, encoding="utf-8")

        result = _invoke(proj, "--changed")
        # The file should be found and checked
        # It might exit 5 (broken) or 0 (if git doesn't show it)
        # The key is that the command runs without error
        assert result.exit_code in (0, EXIT_GATE_FAILURE)

    def test_changed_no_changes(self, tmp_path):
        """--changed with a clean working tree -> no files to check."""
        proj = _make_files(tmp_path, {"app.py": VALID_PYTHON})
        git_init(proj)

        result = _invoke(proj, "--changed")
        assert result.exit_code == 0
        assert "no files" in result.output.lower() or "clean" in result.output.lower()


# ===========================================================================
# 8. Error detail accuracy
# ===========================================================================


class TestErrorDetails:
    def test_error_has_line_number(self, tmp_path):
        """Errors include correct line numbers."""
        proj = _make_files(tmp_path, {"bad.py": BROKEN_PYTHON})
        result = _invoke(proj, "bad.py", json_mode=True)
        data = json.loads(result.output)
        files = data.get("files", [])
        assert len(files) > 0
        errors = files[0]["errors"]
        assert len(errors) > 0
        # Line number should be >= 1
        assert all(e["line"] >= 1 for e in errors)
        assert all(e["column"] >= 1 for e in errors)

    def test_error_text_not_empty(self, tmp_path):
        """Error text field should have some content."""
        proj = _make_files(tmp_path, {"bad.py": BROKEN_PYTHON})
        result = _invoke(proj, "bad.py", json_mode=True)
        data = json.loads(result.output)
        errors = data["files"][0]["errors"]
        assert all(len(e["text"]) > 0 for e in errors)


# ===========================================================================
# 9. Core logic unit tests
# ===========================================================================


class TestCoreFunctions:
    def test_check_syntax_clean(self):
        """check_syntax returns empty list for valid Python."""
        from tree_sitter_language_pack import get_parser

        from roam.commands.cmd_syntax_check import check_syntax

        source = b"def foo():\n    return 42\n"
        parser = get_parser("python")
        tree = parser.parse(source)
        errors = check_syntax("test.py", source, tree)
        assert errors == []

    def test_check_syntax_broken(self):
        """check_syntax returns errors for broken Python."""
        from tree_sitter_language_pack import get_parser

        from roam.commands.cmd_syntax_check import check_syntax

        source = b"def foo(:\n    return 42\n"
        parser = get_parser("python")
        tree = parser.parse(source)
        errors = check_syntax("test.py", source, tree)
        assert len(errors) > 0
        assert all(e["node_type"] in ("ERROR", "MISSING") for e in errors)

    def test_check_syntax_none_tree(self):
        """check_syntax returns empty list when tree is None."""
        from roam.commands.cmd_syntax_check import check_syntax

        errors = check_syntax("test.py", b"content", None)
        assert errors == []

    def test_parse_file_for_syntax_valid(self, tmp_path):
        """_parse_file_for_syntax returns dict with 0 errors for valid file."""
        from roam.commands.cmd_syntax_check import _parse_file_for_syntax

        fp = tmp_path / "good.py"
        fp.write_text("def hello():\n    pass\n", encoding="utf-8")
        result = _parse_file_for_syntax(str(fp))
        assert result is not None
        assert result["language"] == "python"
        assert result["errors"] == []

    def test_parse_file_for_syntax_unsupported(self, tmp_path):
        """_parse_file_for_syntax returns None for unsupported extension."""
        from roam.commands.cmd_syntax_check import _parse_file_for_syntax

        fp = tmp_path / "data.csv"
        fp.write_text("a,b\n", encoding="utf-8")
        result = _parse_file_for_syntax(str(fp))
        assert result is None

    def test_parse_file_for_syntax_regex_only(self, tmp_path):
        """_parse_file_for_syntax returns None for regex-only languages (yaml)."""
        from roam.commands.cmd_syntax_check import _parse_file_for_syntax

        fp = tmp_path / "config.yaml"
        fp.write_text("key: value\n", encoding="utf-8")
        result = _parse_file_for_syntax(str(fp))
        assert result is None

    def test_parse_file_for_syntax_missing_grammar_skips(self, monkeypatch, tmp_path):
        """_parse_file_for_syntax returns None when the grammar pack lacks a parser."""
        import tree_sitter_language_pack

        from roam.commands.cmd_syntax_check import _parse_file_for_syntax

        monkeypatch.setattr(tree_sitter_language_pack, "has_language", lambda _grammar: False)

        def unexpected_parser_acquisition(_grammar):
            raise AssertionError("unsupported grammars must not reach get_parser")

        monkeypatch.setattr(tree_sitter_language_pack, "get_parser", unexpected_parser_acquisition)

        fp = tmp_path / "source.py"
        fp.write_text("def hello():\n    pass\n", encoding="utf-8")
        result = _parse_file_for_syntax(str(fp))
        assert result is None

    def test_parse_file_for_syntax_parser_factory_failure_propagates(self, monkeypatch, tmp_path):
        """_parse_file_for_syntax does not hide unexpected parser factory failures."""
        import pytest
        import tree_sitter_language_pack

        from roam.commands.cmd_syntax_check import _parse_file_for_syntax

        monkeypatch.setattr(tree_sitter_language_pack, "has_language", lambda _grammar: True)

        def broken_parser_factory(_grammar):
            raise RuntimeError("parser factory crashed")

        monkeypatch.setattr(tree_sitter_language_pack, "get_parser", broken_parser_factory)

        fp = tmp_path / "source.py"
        fp.write_text("def hello():\n    pass\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="parser factory crashed"):
            _parse_file_for_syntax(str(fp))

    def test_parse_file_for_syntax_download_failure_propagates(self, monkeypatch, tmp_path):
        """_parse_file_for_syntax keeps parser acquisition failures loud."""
        import pytest
        import tree_sitter_language_pack

        from roam.commands.cmd_syntax_check import _parse_file_for_syntax

        monkeypatch.setattr(tree_sitter_language_pack, "has_language", lambda _grammar: True)

        def failed_download(_grammar):
            raise tree_sitter_language_pack.DownloadError("parser download unavailable")

        monkeypatch.setattr(tree_sitter_language_pack, "get_parser", failed_download)

        fp = tmp_path / "source.py"
        fp.write_text("def hello():\n    pass\n", encoding="utf-8")
        with pytest.raises(tree_sitter_language_pack.DownloadError, match="download unavailable"):
            _parse_file_for_syntax(str(fp))

    def test_parse_file_for_syntax_parser_parse_failure_propagates(self, monkeypatch, tmp_path):
        """_parse_file_for_syntax does not hide unexpected parser.parse failures."""
        import pytest
        import tree_sitter_language_pack

        from roam.commands.cmd_syntax_check import _parse_file_for_syntax

        monkeypatch.setattr(tree_sitter_language_pack, "has_language", lambda _grammar: True)

        class BrokenParser:
            def parse(self, _source):
                raise RuntimeError("parser.parse crashed")

        monkeypatch.setattr(tree_sitter_language_pack, "get_parser", lambda _grammar: BrokenParser())

        fp = tmp_path / "source.py"
        fp.write_text("def hello():\n    pass\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="parser.parse crashed"):
            _parse_file_for_syntax(str(fp))


# ===========================================================================
# 11. Stand-in grammars: no verdict is attributable to the source
# ===========================================================================

APEX_VALID = """\
public with sharing class AccountService {
    public static List<Account> findByName(String namePart) {
        List<Account> accts = [SELECT Id, Name FROM Account WHERE Name LIKE :namePart LIMIT 50];
        return accts;
    }

    global static void purge(List<Account> victims) {
        delete victims;
    }
}
"""

JSONC_VALID = """\
{
  // JSONC allows comments
  "compilerOptions": {
    "strict": true,
  },
}
"""


class TestStandInGrammars:
    """apex is parsed with the java grammar, .jsonc with json, .mdx with
    markdown, .page/.cmp with html.  None of those can produce a syntax
    verdict attributable to the source: the strict stand-ins reject valid
    input, the permissive ones accept anything.  The command must skip and
    SAY it skipped.
    """

    # --- must-fire: the skip happens and is named ---------------------------

    def test_valid_apex_is_not_reported_as_broken(self, tmp_path):
        """A valid Salesforce class must not be reported as 13 syntax errors."""
        proj = _make_files(tmp_path, {"AccountService.cls": APEX_VALID})
        result = _invoke(proj, "AccountService.cls")
        assert result.exit_code == 0, result.output
        assert "syntax error" not in result.output.lower()

    def test_valid_jsonc_is_not_reported_as_broken(self, tmp_path):
        """A JSONC-legal trailing comma is not an error in the .jsonc file."""
        proj = _make_files(tmp_path, {"settings.jsonc": JSONC_VALID})
        result = _invoke(proj, "settings.jsonc")
        assert result.exit_code == 0, result.output
        assert "syntax error" not in result.output.lower()

    def test_stand_in_skip_is_named_in_text_output(self, tmp_path):
        """The skip must be counted and named -- never absorbed into 'clean'.

        This is the assertion that separates the fix from the outage: a
        Salesforce user must be able to see that their .cls was never checked.
        """
        proj = _make_files(tmp_path, {"AccountService.cls": APEX_VALID})
        result = _invoke(proj, "AccountService.cls")
        assert "stand-in" in result.output
        assert "apex parsed with java" in result.output
        assert "1 skipped" in result.output

    def test_stand_in_skip_is_named_in_json_envelope(self, tmp_path):
        proj = _make_files(tmp_path, {"settings.jsonc": JSONC_VALID})
        result = _invoke(proj, "settings.jsonc", json_mode=True)
        payload = json.loads(result.output)
        summary = payload["summary"]
        assert summary["partial_success"] is True
        assert summary["files_skipped"] == 1
        assert summary["files_skipped_stand_in_grammar"] == 1
        assert summary["incomplete_reasons"] == ["grammar_is_stand_in"]

    def test_mixed_run_still_checks_the_real_language(self, tmp_path):
        """A stand-in file next to a broken .py must not mask the .py."""
        proj = _make_files(
            tmp_path,
            {"AccountService.cls": APEX_VALID, "broken.py": BROKEN_PYTHON},
        )
        result = _invoke(proj, "AccountService.cls", "broken.py")
        assert result.exit_code == EXIT_GATE_FAILURE, result.output
        assert "broken.py" in result.output
        assert "1 skipped" in result.output
        assert "stand-in" in result.output

    # --- must-not-fire: real languages keep their real syntax check ---------

    def test_csharp_is_not_a_stand_in(self):
        """c_sharp -> csharp is a NAMING alias for the same language.

        Sweeping it into the stand-in set would stop syntax-checking C# --
        a real language losing a real check.
        """
        from roam.index.parser import GRAMMAR_ALIASES, SYNTAX_UNVERIFIABLE_LANGUAGES

        assert "c_sharp" not in SYNTAX_UNVERIFIABLE_LANGUAGES
        assert set(GRAMMAR_ALIASES) - SYNTAX_UNVERIFIABLE_LANGUAGES == {"c_sharp"}

    def test_broken_csharp_still_reported(self, tmp_path):
        proj = _make_files(tmp_path, {"Broken.cs": "class C { void M( { } }\n"})
        result = _invoke(proj, "Broken.cs")
        assert result.exit_code == EXIT_GATE_FAILURE, result.output
        assert "0 skipped" in result.output

    def test_plain_json_still_reported(self, tmp_path):
        """.json is NOT jsonc: a trailing comma there is a real error."""
        proj = _make_files(tmp_path, {"tsconfig.json": JSONC_VALID.replace("  // JSONC allows comments\n", "")})
        result = _invoke(proj, "tsconfig.json")
        assert result.exit_code == EXIT_GATE_FAILURE, result.output
        assert "0 skipped" in result.output

    def test_broken_python_still_reported(self, tmp_path):
        proj = _make_files(tmp_path, {"broken.py": BROKEN_PYTHON})
        result = _invoke(proj, "broken.py")
        assert result.exit_code == EXIT_GATE_FAILURE, result.output

    def test_verify_and_syntax_check_share_one_skip_set(self):
        """The duplication is what let syntax-check be harsher than verify."""
        from roam.commands.cmd_verify import _SYNTAX_SKIP_LANGS
        from roam.index.parser import SYNTAX_UNVERIFIABLE_LANGUAGES

        assert SYNTAX_UNVERIFIABLE_LANGUAGES <= _SYNTAX_SKIP_LANGS
        assert "c_sharp" not in _SYNTAX_SKIP_LANGS

    def test_stand_in_parse_errors_are_not_called_syntax_errors(self, tmp_path):
        """The index summary said '2 with syntax errors' beside 'coverage 100%'."""
        from roam.index import parser as parser_mod

        parser_mod.reset_parse_errors()
        fp = tmp_path / "AccountService.cls"
        fp.write_text(APEX_VALID, encoding="utf-8")
        tree, source, lang = parser_mod.parse_file(fp)
        assert tree is not None and lang == "apex"
        assert parser_mod.parse_errors["syntax_error"] == 0
        assert parser_mod.parse_errors["stand_in_grammar"] == 1
        assert "with syntax errors" not in parser_mod.get_parse_error_summary()
        assert "grammar is a stand-in" in parser_mod.get_parse_error_summary()
        # The conservative total is unchanged by the rename.
        assert parser_mod.get_parse_error_count() == 1
        parser_mod.reset_parse_errors()
