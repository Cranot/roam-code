"""Tests for `roam ask` workflow recipes."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from roam.ask.classifier import classify
from roam.ask.recipes import RECIPES, by_name
from roam.ask.runner import expand_followups, extract_recipe_symbol, fill_args, fill_followups, run_recipe
from roam.cli import cli
from roam.commands.cmd_ask import _compact_step_result
from tests.conftest import make_src_project as _make_project

# ---------------------------------------------------------------------------
# Recipe registry shape
# ---------------------------------------------------------------------------


class TestRecipes:
    def test_v12_recipe_set(self):
        names = {r.name for r in RECIPES}
        # The v12.0 expanded set + v12.8 fixture-impact + v12.15
        assert names == {
            # First batch
            "safe-delete-check",
            "onboard",
            "trace-task",
            "verify-patch",
            "plan-fleet",
            # Second batch — added 2026-05-01
            "find-bug",
            "trace-flow",
            "what-broke",
            "hot-spots",
            "security-audit",
            "dead-code-sweep",
            "architecture-debt",
            # v12.8 — pytest fixture impact
            "fixture-impact",
            # v12.15 / agent workflow recipes
            "trace-bug",
            "who-owns",
            "what-changed",
            "audit-security",
            "explore-impact",
            "find-similar",
            "why-this-exists",
            "check-pr",
            "explore-tests",
            "dependency-update",
            "visualize-architecture",
            # v12.48 — dangling-doc-reference scan
            "find-broken-links",
            # 2026-06-06 — precise named-symbol definition+callers. Fixes roam_ask
            # routing "where is X defined / what calls X" to search+uses instead of
            # trace-task's fuzzy retrieve (which matched the query word "defined"
            # against symbols literally named `definition`).
            "locate-symbol",
            # 2026-06-06 — file dependency-direction (what imports/depends on X.py)
            # → roam deps; fixes the deps gap found in the roam_ask routing hunt.
            "module-deps",
            # 2026-06-06 (overnight) — top-N routing gaps from the comprehensive
            # battery: precise "most complex" → roam complexity; file-role
            # "what does X.py do" → roam file (was noise-routing to module-deps).
            "complexity-ranking",
            "describe-file",
            # enrichment #48 — compose reachability + CRUD/read-site primitives
            # to answer "is this feature actually hooked up end-to-end?"
            "is-feature-wired",
            # 2026-07-11 — pre-rename recon: every layer touchpoint of a
            # field/symbol (uses + refs-text + impact + x-lang).
            "field-trace",
        }

    def test_recipe_count(self):
        # Lock in the recipe surface — bump together with surface counts
        # in CLAUDE.md / README when changing.
        assert len(RECIPES) == 31

    def test_readme_recipe_count_matches_registry(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        match = re.search(r"\b(\d+)-recipe registry\b", readme)
        assert match, "README missing '<N>-recipe registry' phrase"
        assert int(match.group(1)) == len(RECIPES)

    def test_mcp_server_recipe_count_matches_registry(self):
        # Same "<N>-recipe registry" phrase is repeated in the MCP tool
        # description — drift insurance (it is not built from RECIPES).
        mcp = (Path(__file__).resolve().parents[1] / "src" / "roam" / "mcp_server.py").read_text(encoding="utf-8")
        match = re.search(r"\b(\d+)-recipe registry\b", mcp)
        assert match, "mcp_server.py missing '<N>-recipe registry' phrase"
        assert int(match.group(1)) == len(RECIPES)

    def test_recipe_names_unique(self):
        names = [r.name for r in RECIPES]
        assert len(names) == len(set(names))

    def test_recipes_have_kebab_case_names(self):
        import re

        kebab = re.compile(r"^[a-z]+(-[a-z]+)*$")
        for r in RECIPES:
            assert kebab.match(r.name), f"recipe name '{r.name}' is not kebab-case"

    def test_every_recipe_has_workflow_metadata(self):
        for r in RECIPES:
            assert r.intent, f"recipe {r.name} missing intent"
            assert r.examples, f"recipe {r.name} missing examples"
            assert r.commands, f"recipe {r.name} missing commands"
            assert r.phase, f"recipe {r.name} missing phase"
            assert r.perspectives, f"recipe {r.name} missing perspectives"
            assert r.followups, f"recipe {r.name} missing followups"
            assert r.gates, f"recipe {r.name} missing gates"

    def test_recipes_compose_existing_commands(self):
        from roam.surface_counts import cli_commands

        valid = set(cli_commands().keys())
        for r in RECIPES:
            for cmd_name, _args in r.commands:
                assert cmd_name in valid, f"recipe '{r.name}' references unknown command '{cmd_name}'"

    def test_verify_patch_followups_are_executable(self):
        recipe = by_name("verify-patch")
        assert recipe is not None
        assert "roam rules --changed" not in recipe.followups
        assert "roam rules --ci" in recipe.followups
        assert "roam stale-refs --fix preview" in recipe.followups

    def test_by_name(self):
        assert by_name("safe-delete-check").name == "safe-delete-check"
        assert by_name("nope") is None


# ---------------------------------------------------------------------------
# Classifier — pure unit tests
# ---------------------------------------------------------------------------


class TestClassifier:
    def test_empty_ask_query_returns_empty(self):
        assert classify("") == []
        assert classify("   ") == []

    def test_safe_delete_keyword_match(self):
        ranked = classify("is it safe to delete UserSession")
        top = ranked[0][0].name
        assert top == "safe-delete-check"

    def test_onboard_match(self):
        ranked = classify("where do I start in this repo")
        top = ranked[0][0].name
        assert top == "onboard"

    def test_trace_task_match(self):
        ranked = classify("where does login validate sessions")
        top = ranked[0][0].name
        assert top == "trace-task"

    def test_verify_patch_match(self):
        ranked = classify("audit my pending diff")
        top = ranked[0][0].name
        assert top == "verify-patch"

    def test_plan_fleet_match(self):
        ranked = classify("split this refactor across 4 agents")
        top = ranked[0][0].name
        assert top == "plan-fleet"

    def test_find_bug_match(self):
        ranked = classify("diagnose why handle_login is failing")
        top = ranked[0][0].name
        assert top == "find-bug"

    def test_trace_flow_match(self):
        ranked = classify("what calls UserSession.refresh")
        top = ranked[0][0].name
        # locate-symbol (search+uses) is also a correct callers route — added
        # 2026-06-06; "what calls X" is a precise caller query, which `uses` answers.
        assert top in {"trace-flow", "trace-task", "locate-symbol"}

    def test_what_broke_match(self):
        ranked = classify("what regressed since last week")
        top = ranked[0][0].name
        assert top == "what-broke"

    def test_hot_spots_match(self):
        ranked = classify("show me the riskiest code")
        top = ranked[0][0].name
        assert top == "hot-spots"

    def test_security_audit_match(self):
        ranked = classify("any sql injection or xss reach")
        top = ranked[0][0].name
        assert top == "security-audit"

    def test_what_files_import_routes_to_module_deps(self):
        # "what FILES import X": the "files" token used to dilute the match below
        # the confidence threshold (codex nav A/B q2 phrasing → "no confident
        # recipe match" → wasted roam_ask call + roam_deps fallback). Added the
        # phrasing to module-deps 2026-06-07 so roam_ask routes + EXECUTES it in
        # one call. Guards the routing so the phrasing can't silently regress.
        for q in (
            "what files import recipes.py",
            "which files import compiler.py",
            "what files import src/roam/ask/recipes.py",
        ):
            ranked = classify(q)
            assert ranked, f"no recipe matched: {q!r}"
            assert ranked[0][0].name == "module-deps", f"{q!r} -> {ranked[0][0].name}"

    def test_is_feature_wired_routes(self):
        # enrichment #48 — "is this feature actually hooked up end-to-end?"
        # composes entry-points + uses + effects. Multi-word tokens
        # ("hooked up", "wired", "end to end") must route here.
        for q in (
            "is create_user actually hooked up",
            "is the checkout feature wired end to end",
            "is this feature actually wired",
        ):
            ranked = classify(q)
            assert ranked, f"no recipe matched: {q!r}"
            assert ranked[0][0].name == "is-feature-wired", f"{q!r} -> {ranked[0][0].name}"

    def test_is_feature_wired_by_name(self):
        assert by_name("is-feature-wired").name == "is-feature-wired"

    def test_is_feature_wired_does_not_steal_adjacent_routes(self):
        # Keyword-collision guard: the distinctive multi-word tokens must NOT
        # over-fire on queries that belong to adjacent recipes sharing surface
        # vocabulary (reach / unreachable / trace). Proves no bare "reach" kw.
        assert classify("trace the call chain through handle_login")[0][0].name in {
            "trace-flow",
            "trace-task",
            "locate-symbol",
        }
        assert classify("find dead unreachable code")[0][0].name in {
            "dead-code-sweep",
            "safe-delete-check",
        }
        assert classify("find sql injection or xss reach")[0][0].name == "security-audit"

    def test_field_trace_routes(self):
        # 2026-07-11 — pre-rename recon: "every layer touchpoint of a field
        # before a rename" composes uses + refs-text + impact + x-lang.
        for q in (
            "blast radius of renaming user_email",
            "what touches the email field across layers",
            "every layer touchpoint before renaming created_at",
            "field rename impact from database to frontend",
        ):
            ranked = classify(q)
            assert ranked, f"no recipe matched: {q!r}"
            assert ranked[0][0].name == "field-trace", f"{q!r} -> {ranked[0][0].name}"

    def test_field_trace_by_name(self):
        assert by_name("field-trace").name == "field-trace"

    def test_field_trace_does_not_steal_adjacent_routes(self):
        # Keyword-collision guard: "renam*" vocabulary overlaps
        # fixture-impact (its example says "if I rename cli_runner what
        # tests break") and explore-impact ("blast radius"). field-trace
        # keeps multi-word tokens only ("renaming", "field rename", ...)
        # so those queries must NOT route here.
        #
        # NOTE: "if I rename cli_runner what tests break" already topped
        # explore-tests (not fixture-impact) BEFORE field-trace existed —
        # the guard is that field-trace does not enter the picture.
        top = classify("if I rename cli_runner what tests break")[0][0].name
        assert top in {"explore-tests", "fixture-impact"}, top
        assert classify("what will break if I change UserSession")[0][0].name == "explore-impact"
        assert classify("blast radius of indexed_project")[0][0].name in {
            "explore-impact",
            "fixture-impact",
        }
        # is-feature-wired keeps its own routing queries.
        for q in (
            "is create_user actually hooked up",
            "is the checkout feature wired end to end",
            "is this feature actually wired",
        ):
            assert classify(q)[0][0].name == "is-feature-wired", q

    def test_dead_code_sweep_match(self):
        ranked = classify("find dead code I can delete")
        top = ranked[0][0].name
        assert top in {"dead-code-sweep", "safe-delete-check"}

    def test_architecture_debt_match(self):
        ranked = classify("show architecture debt and god components")
        top = ranked[0][0].name
        assert top == "architecture-debt"

    def test_low_confidence_when_unrelated(self):
        ranked = classify("the weather is nice today")
        # Top score should be modest — definitely below the 0.15 CLI threshold
        assert ranked[0][1] < 0.5

    def test_score_is_in_unit_range(self):
        ranked = classify("split parallel work")
        for r, s in ranked:
            assert 0.0 <= s <= 1.0


# ---------------------------------------------------------------------------
# Runner helpers
# ---------------------------------------------------------------------------


class TestExtractRecipeSymbol:
    def test_pascal_case(self):
        assert extract_recipe_symbol("delete UserSession safely") == "UserSession"

    def test_snake_case_with_underscore(self):
        assert extract_recipe_symbol("call handle_login first") == "handle_login"

    def test_two_identifiers_returns_none(self):
        # Ambiguous — let the command resolve.
        assert extract_recipe_symbol("UserSession and handle_login") is None

    def test_no_identifier_returns_none(self):
        assert extract_recipe_symbol("the login flow") is None

    def test_single_lowercase_word_returns_none(self):
        # Bare lowercase words have a high false-positive rate.
        assert extract_recipe_symbol("session please") is None


class TestFillArgs:
    def test_symbol_placeholder(self):
        out = fill_args(("{symbol}",), "delete UserSession", "UserSession")
        assert out == ["UserSession"]

    def test_symbol_falls_back_to_query(self):
        # No identifier extracted → use the whole query
        out = fill_args(("{symbol}",), "the login flow", None)
        assert out == ["the login flow"]

    def test_task_placeholder(self):
        out = fill_args(("{task}",), "trace login flow", None)
        assert out == ["trace login flow"]

    def test_literal_args_pass_through(self):
        out = fill_args(("plan", "{task}"), "split work", None)
        assert out == ["plan", "split work"]

    def test_followups_render_symbol_and_task(self):
        out = fill_followups(
            ("roam safe-delete {symbol}", "roam retrieve {task}"),
            "delete UserSession safely",
            "UserSession",
        )
        assert out == ["roam safe-delete UserSession", "roam retrieve delete UserSession safely"]

    def test_expand_followups_extracts_symbol_and_file_from_query(self):
        # expand_followups consolidates extract_recipe_symbol +
        # extract_recipe_file + fill_followups into one runner entry point.
        # "auth" is a bare lowercase word (no underscore) so it is NOT a symbol;
        # exactly one identifier (handle_login) + one file (auth.py) are extracted.
        out = expand_followups(
            ("roam preflight {symbol}", "roam coupling {file}"),
            "preflight handle_login against auth.py",
        )
        assert out == ["roam preflight handle_login", "roam coupling auth.py"]

    def test_expand_followups_no_identifier_falls_back_to_query(self):
        out = expand_followups(("roam context {symbol}",), "trace the login flow")
        assert out == ["roam context trace the login flow"]


class TestRunRecipe:
    @pytest.mark.parametrize(
        ("name", "query", "command", "target"),
        [
            ("describe-file", "purpose of rank.py", "file", "rank.py"),
            ("module-deps", "who imports src/lib/rank.py", "deps", "src/lib/rank.py"),
            ("describe-file", "find rank_items in lib/rank.py", "file", "lib/rank.py"),
            ("describe-file", "rank.py versus rank.py", "file", "rank.py"),
            ("describe-file", "compare rank.py and other.py", "file", "compare rank.py and other.py"),
            ("describe-file", "what is rank_items", "file", "rank_items"),
            ("trace-task", "trace the login flow", "retrieve", "trace the login flow"),
        ],
    )
    def test_workflow_preview_matches_runner_arguments(self, monkeypatch, tmp_path, name, query, command, target):
        monkeypatch.chdir(tmp_path)
        calls = []

        def capture(args, cwd, stdin_text):
            calls.append(args[4:])
            return subprocess.CompletedProcess(args, 0, stdout='{"summary":{"verdict":"ok"}}', stderr="")

        monkeypatch.setattr("roam.ask.runner._invoke_roam_command", capture)
        result = CliRunner().invoke(cli, ["--json", "workflow", name, "--query", query])
        assert result.exit_code == 0, result.output
        preview = json.loads(result.output)
        assert not calls
        recipe = by_name(name)
        assert recipe is not None
        run_recipe(recipe, query)
        assert calls == [[command, target]]
        assert [[step["cmd"], *step["args"]] for step in preview["commands"]] == calls
        if command == "file" and target.endswith(".py") and " " not in target:
            assert preview["agent_contract"]["next_commands"][0] == f"roam file {target}"
            assert f"roam deps {target}" in preview["followups"]

    def test_workflow_preview_without_query_keeps_templates(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(cli, ["--json", "workflow", "describe-file"])
        assert result.exit_code == 0, result.output
        preview = json.loads(result.output)
        assert preview["commands"] == [{"cmd": "file", "args": ["{file}"]}]
        assert "roam deps {file}" in preview["followups"]

    def test_verify_patch_feeds_current_diff_to_critique(self, monkeypatch, tmp_path):
        diff_text = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n"
        critique_inputs: list[str | None] = []

        class Proc:
            def __init__(self, stdout: str, returncode: int = 0, stderr: str = ""):
                self.stdout = stdout
                self.returncode = returncode
                self.stderr = stderr

        def fake_run(args, **kwargs):
            if args[:2] == ["git", "diff"]:
                return Proc(diff_text)
            command_name = args[4]
            if command_name == "diff":
                assert kwargs.get("input") is None
                return Proc('{"command":"diff","summary":{"verdict":"ok"}}')
            if command_name == "critique":
                critique_inputs.append(kwargs.get("input"))
                return Proc('{"command":"critique","summary":{"verdict":"ok"}}')
            raise AssertionError(f"unexpected command: {args!r}")

        monkeypatch.setattr("roam.ask.runner.subprocess.run", fake_run)

        recipe = by_name("verify-patch")
        assert recipe is not None
        results = run_recipe(recipe, "audit my pending diff", cwd=str(tmp_path))

        assert [item["command"] for item in results] == ["diff", "critique"]
        assert critique_inputs == [diff_text]


class TestAskOutput:
    def test_compact_step_result_omits_high_volume_payloads(self):
        step = {
            "command": "critique",
            "summary": {"verdict": "8 findings"},
            "_meta": {"response_tokens": 9999},
            "changed_symbols": [{"name": f"sym_{i}"} for i in range(20)],
            "findings": [{"title": f"finding {i}"} for i in range(8)],
            "top_finding": {"title": "finding 0"},
            "risk_rank": 3,
        }

        compact = _compact_step_result(step)

        assert compact["command"] == "critique"
        assert compact["source_response_tokens"] == 9999
        assert compact["finding_count"] == 8
        assert len(compact["findings"]) == 5
        assert compact["findings_truncated_count"] == 3
        assert "changed_symbols" not in compact
        assert "changed_symbols" in compact["omitted_fields"]


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------


@pytest.fixture
def ask_project(tmp_path):
    proj = _make_project(
        tmp_path,
        {
            "auth.py": """
                class UserSession:
                    def refresh(self):
                        return self.token
                def handle_login(user):
                    return UserSession()
            """,
        },
    )
    old_cwd = os.getcwd()
    try:
        os.chdir(str(proj))
        runner = CliRunner()
        assert runner.invoke(cli, ["index"]).exit_code == 0
        yield proj
    finally:
        os.chdir(old_cwd)


class TestAskCLI:
    def test_list_shows_all_recipes(self, ask_project):
        runner = CliRunner()
        result = runner.invoke(cli, ["ask", "--list"])
        assert result.exit_code == 0, result.output
        for r in RECIPES:
            assert r.name in result.output

    def test_list_json_mode(self, ask_project):
        runner = CliRunner()
        result = runner.invoke(cli, ["--json", "ask", "--list"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["command"] == "ask"
        assert data["summary"]["recipe_count"] == len(RECIPES)
        names = {r["name"] for r in data["recipes"]}
        assert names == {r.name for r in RECIPES}
        for recipe in data["recipes"]:
            assert recipe["phase"]
            assert recipe["perspectives"]
            assert recipe["followups"]
            assert recipe["gates"]

    def test_recipe_json_result_includes_workflow_metadata(self, ask_project):
        runner = CliRunner()
        result = runner.invoke(cli, ["--json", "ask", "--recipe", "onboard", "x"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["summary"]["recipe"] == "onboard"
        assert data["phase"] == by_name("onboard").phase
        assert data["perspectives"] == list(by_name("onboard").perspectives)
        assert data["followups"] == list(by_name("onboard").followups)
        assert data["gates"] == list(by_name("onboard").gates)

    def test_recipe_json_result_compacts_step_payloads(self, ask_project, monkeypatch):
        from roam.commands import cmd_ask as cmd_ask_module

        def fake_run_recipe(*_args, **_kwargs):
            return [
                {
                    "command": "diff",
                    "summary": {"verdict": "big diff"},
                    "blast_radius": [f"src/file_{i}.py" for i in range(100)],
                    "per_file": [{"path": f"src/file_{i}.py"} for i in range(100)],
                }
            ]

        monkeypatch.setattr(cmd_ask_module, "run_recipe", fake_run_recipe)
        runner = CliRunner()
        result = runner.invoke(cli, ["--json", "ask", "--recipe", "verify-patch", "audit diff"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        step = data["steps"][0]
        assert step["command"] == "diff"
        assert "blast_radius" not in step
        assert "per_file" not in step
        assert step["full_result_omitted"] is True
        assert data["step_detail_policy"].startswith("compact")

    def test_report_list_json_includes_recipe_workflows(self, ask_project):
        runner = CliRunner()
        result = runner.invoke(cli, ["--json", "report", "--list"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["workflows"]["first-contact"]["recipe"] == "onboard"
        assert data["workflows"]["security"]["recipe"] == "security-audit"

    def test_workflow_json_inspects_recipe_without_running(self, ask_project):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["--json", "workflow", "safe-delete-check", "--query", "delete UserSession safely"],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["command"] == "workflow"
        assert data["recipe"] == "safe-delete-check"
        assert data["phase"] == "scope"
        assert data["commands"][0] == {"cmd": "preflight", "args": ["UserSession"]}
        assert data["followups"][0] == "roam safe-delete UserSession"
        assert "HIGH/CRITICAL" in data["gates"][0]

    def test_no_args_shows_examples(self, ask_project):
        runner = CliRunner()
        result = runner.invoke(cli, ["ask"])
        assert result.exit_code == 0, result.output
        assert "type a question" in result.output.lower() or "example" in result.output.lower()

    def test_low_confidence_query_lists_candidates(self, ask_project):
        runner = CliRunner()
        result = runner.invoke(cli, ["ask", "uvw xyz qwe"])
        assert result.exit_code == 0, result.output
        # Expect either the low-confidence message or a list of candidates
        assert "no confident recipe match" in result.output or "Closest matches" in result.output

    def test_recipe_override(self, ask_project):
        runner = CliRunner()
        result = runner.invoke(cli, ["--json", "ask", "--recipe", "onboard", "x"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["summary"]["recipe"] == "onboard"

    def test_unknown_recipe_rejected(self, ask_project):
        runner = CliRunner()
        result = runner.invoke(cli, ["ask", "--recipe", "no_such_recipe", "x"])
        assert result.exit_code != 0
        assert "unknown recipe" in result.output.lower()

    def test_help_lists_in_getting_started(self, ask_project):
        runner = CliRunner()
        result = runner.invoke(cli, ["--help"])
        assert "ask" in result.output


# ---------------------------------------------------------------------------
# field-trace — pre-rename layer-touchpoint recon (2026-07-11)
# ---------------------------------------------------------------------------


@pytest.fixture
def field_trace_project(tmp_path):
    """Multi-layer project: BE handler + FE fetch + docs, all touching
    ``user_email`` — the DB->BE->API->FE rename blast-radius shape."""
    proj = _make_project(
        tmp_path,
        {
            "api.py": """
                user_email = "seed@example.com"

                app = None


                @app.route("/api/users")
                def list_users():
                    return {"user_email": user_email}


                def update_email(value):
                    global user_email
                    user_email = value
                    return user_email
            """,
            "app.js": """
                async function loadUsers() {
                  const res = await fetch('/api/users');
                  const data = await res.json();
                  return data.user_email;
                }
            """,
            "NOTES.md": """
                # Notes

                The `user_email` field is returned by the /api/users endpoint.
            """,
        },
    )
    old_cwd = os.getcwd()
    try:
        os.chdir(str(proj))
        runner = CliRunner()
        assert runner.invoke(cli, ["index"]).exit_code == 0
        yield proj
    finally:
        os.chdir(old_cwd)


class TestFieldTraceRecipe:
    _COMMAND_ORDER = ["uses", "refs-text", "impact", "x-lang"]

    def test_workflow_inspection_renders_symbol_and_followups(self, ask_project):
        # Fast contract test — no recipe subprocesses. `roam workflow`
        # renders the same extract-symbol + fill pipeline run_recipe uses.
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["--json", "workflow", "field-trace", "--query", "blast radius of renaming user_email"],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["recipe"] == "field-trace"
        assert data["phase"] == "scope"
        assert [c["cmd"] for c in data["commands"]] == self._COMMAND_ORDER
        assert data["commands"][0]["args"] == ["user_email"]
        assert data["commands"][3]["args"] == []  # x-lang is project-wide
        assert data["followups"][0].startswith("roam mutate rename user_email")

    def test_recipe_json_shape_without_subprocesses(self, ask_project, monkeypatch):
        # Cheap monkeypatched JSON-contract test (fast-suite coverage) —
        # the real 4-subprocess run is in the integration tests below.
        from roam.commands import cmd_ask as cmd_ask_module

        def fake_run_recipe(recipe, query, **_kwargs):
            assert recipe.name == "field-trace"
            return [{"command": c, "summary": {"verdict": "ok"}} for c, _ in recipe.commands]

        monkeypatch.setattr(cmd_ask_module, "run_recipe", fake_run_recipe)
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["--json", "ask", "--recipe", "field-trace", "blast radius of renaming user_email"],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["summary"]["recipe"] == "field-trace"
        assert [s["command"] for s in data["steps"]] == self._COMMAND_ORDER
        assert data["perspectives"] == ["code-refs", "text-refs", "consumer-blast-radius", "api-bridge"]
        assert any(f.startswith("roam mutate rename user_email") for f in data["followups"])
        assert any("serialized JSON key" in g for g in data["gates"])

    @pytest.mark.slow
    def test_field_trace_end_to_end_multi_layer(self, field_trace_project):
        # POSITIVE: a field referenced across >=2 layers is fully listed.
        # run_recipe shells `python -m roam` subprocesses — integration.
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["--json", "ask", "--recipe", "field-trace", "blast radius of renaming user_email"],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["summary"]["recipe"] == "field-trace"
        assert [s["command"] for s in data["steps"]] == self._COMMAND_ORDER
        assert any(f.startswith("roam mutate rename user_email") for f in data["followups"])

        # Layer-content assertion via the refs-text primitive directly (the
        # ask envelope compacts step payloads, dropping per-surface lists).
        refs = runner.invoke(cli, ["--json", "refs-text", "user_email"])
        assert refs.exit_code == 0, refs.output
        refs_data = json.loads(refs.output)
        by_surface = refs_data["results"][0]["by_surface"]
        assert len(by_surface) >= 2, by_surface  # e.g. code + docs
        assert "docs" in by_surface, by_surface

    @pytest.mark.slow
    def test_field_trace_unknown_field_completes_cleanly(self, field_trace_project):
        # NEGATIVE: unknown field yields a clean explanatory result, not a
        # crash — symbol-not-found envelopes for uses/impact, SAFE-TO-REMOVE
        # from refs-text, well-formed x-lang envelope.
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["--json", "ask", "--recipe", "field-trace", "blast radius of renaming zz_nonexistent_field"],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        steps = {s["command"]: s for s in data["steps"]}
        assert list(steps) == self._COMMAND_ORDER
        # uses + impact: structured not-found envelopes (no non-JSON crash).
        for cmd in ("uses", "impact"):
            assert steps[cmd].get("error") != "command produced non-JSON output", steps[cmd]
            assert steps[cmd]["summary"]["state"] == "not_found", steps[cmd]
        # refs-text: zero matches → 0 load-bearing.
        assert steps["refs-text"]["summary"]["load_bearing"] == 0
        # x-lang: well-formed envelope with a summary.
        assert steps["x-lang"]["command"] == "x-lang"
        assert "summary" in steps["x-lang"]

        # Per-string verdict shape (compacted out of the ask envelope) via
        # the primitive directly.
        refs = runner.invoke(cli, ["--json", "refs-text", "zz_nonexistent_field"])
        assert refs.exit_code == 0, refs.output
        entry = json.loads(refs.output)["results"][0]
        assert entry["verdict"] == "SAFE-TO-REMOVE"
        assert entry["reason"] == "no source-code matches in the selected search scope"
