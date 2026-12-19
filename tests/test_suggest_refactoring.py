"""Tests for extraction-hint enrichment in ``suggest-refactoring``."""

from __future__ import annotations

from tests.conftest import (
    assert_json_envelope,
    invoke_cli,
    parse_json_output,
)
from tests.conftest import (
    make_src_project as _make_project,
)

_PROJECT_SOURCE = (
    "\n".join(
        [
            "def freshly_extracted_helper(x):",
            "    for i in x:",
            "        if i:",
            "            if i > 1:",
            "                if i > 2:",
            "                    return i",
            "    if x:",
            "        return 0",
            "    return 0",
            *["    # pad"] * 90,
            "",
            "def plain_helper(value):",
            "    return value + 1",
            "",
        ]
    )
    + "\n"
)


def test_best_symbol_prefers_narrowest_then_start_then_name_and_first_exact_tie():
    from roam.commands.cmd_suggest_refactoring import _best_symbol_for_smell

    symbols = [
        {"name": "outer", "line_start": 1, "line_end": 80},
        {"name": "a", "line_start": 17, "line_end": 21},
        {"name": "z", "line_start": 15, "line_end": 19},
        {"name": "b", "line_start": 15, "line_end": 19},
        {"name": "b", "line_start": 15, "line_end": 19},
        {"name": "point", "line_start": 22, "line_end": 20},
    ]
    match = _best_symbol_for_smell
    assert match(symbols, line=19, symbol_name="outer") is symbols[3]
    assert match(symbols, line=21, symbol_name="") is symbols[1]
    assert match(symbols, line=22, symbol_name="outer") is symbols[5]
    assert match(symbols, line=23, symbol_name="") is symbols[0]
    assert match(symbols, line=100, symbol_name="B") is symbols[3]
    assert match(symbols, line=None, symbol_name="OUTER") is symbols[0]
    assert match(symbols, line=81, symbol_name="absent") is None
    assert match([], line=1, symbol_name="outer") is None


def test_smell_index_reuses_file_spans_without_reusing_results_across_calls(monkeypatch):
    from roam.commands import cmd_suggest_refactoring as sf

    candidates = [
        {"id": 1, "file_path": "src/a.py", "name": "outer", "line_start": 1, "line_end": 40},
        {"id": 2, "file_path": "src/a.py", "name": "inner", "line_start": 5, "line_end": 8},
        {"id": 3, "file_path": "b.py", "name": "inner", "line_start": 1, "line_end": 20},
    ]
    findings = [
        {"location": r"src\a.py:6", "severity": "critical"},
        {"location": "src/a.py:6", "severity": "warning"},
        {"location": "src/a.py:15", "severity": "info"},
        {"location": "missing.py", "symbol_name": "OUTER"},
        {"location": "missing.py", "symbol_name": "inner"},  # ambiguous global fallback
    ]
    seen = []
    original = sf._line_span

    def observe(symbol):
        seen.append(symbol["id"])
        return original(symbol)

    monkeypatch.setattr(sf, "_line_span", observe)
    index = sf._build_smell_index(findings, candidates)
    assert set(index) == {1, 2}
    assert index[1]["count"] == 2
    assert index[2]["weighted"] == 3.0
    assert sorted(seen) == [1, 2]

    candidates[1]["line_end"] = 5
    assert sf._build_smell_index(findings, candidates)[1]["count"] == 4


def _project(tmp_path):
    return _make_project(tmp_path, {"helpers.py": _PROJECT_SOURCE})


def test_suggest_refactoring_json_includes_extraction_hint(cli_runner, tmp_path, monkeypatch):
    proj = _project(tmp_path)
    monkeypatch.chdir(proj)

    assert invoke_cli(cli_runner, ["index"], cwd=proj).exit_code == 0

    result = invoke_cli(
        cli_runner,
        ["suggest-refactoring", "--min-score", "0", "--limit", "5"],
        cwd=proj,
        json_mode=True,
    )
    data = parse_json_output(result, "suggest-refactoring")
    assert_json_envelope(data, "suggest-refactoring")

    rec = next(r for r in data["recommendations"] if r["name"] == "freshly_extracted_helper")
    assert rec["action"] == "extract"
    hint = rec["extraction_hint"]
    assert hint == {
        "block": "if block",
        "line_start": 4,
        "line_end": 6,
        "line_count": 3,
        "reduction": 11.0,
        "parent_after": 4.0,
        "helper_cc": 3.0,
    }
    plain = next(r for r in data["recommendations"] if r["name"] == "plain_helper")
    assert "extraction_hint" not in plain


def test_suggest_refactoring_text_surfaces_extraction_hint(cli_runner, tmp_path, monkeypatch):
    proj = _project(tmp_path)
    monkeypatch.chdir(proj)

    assert invoke_cli(cli_runner, ["index"], cwd=proj).exit_code == 0

    result = invoke_cli(
        cli_runner,
        ["suggest-refactoring", "--min-score", "0", "--limit", "5"],
        cwd=proj,
    )
    assert result.exit_code == 0, result.output
    assert "freshly_extracted_helper" in result.output
    assert "extract if block" in result.output
    assert "CC 15->4 (-11)" in result.output
    assert "helper ~3" in result.output
