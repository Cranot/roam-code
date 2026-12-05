"""Verify keeps unresolved and unscanned imports distinct in its selected category."""

from __future__ import annotations

import json

import pytest

from tests.conftest import invoke_cli

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


def test_missing_parser_cannot_pass_import_verification(project_factory, cli_runner, monkeypatch):
    from roam.languages import js_imports

    root = project_factory(
        {
            "known.ts": "export const total = 1;\n",
            "main.ts": "import {total} from './known';\n",
            "other.js": "import './actually-missing';\n",
        }
    )
    args = ["--json", "verify", "--checks", "imports"]
    control = invoke_cli(cli_runner, [*args, "main.ts"], cwd=root)
    assert control.exit_code == 0, control.output
    assert json.loads(control.stdout)["summary"]["verification_complete"] is True
    original = js_imports.js_module_specifiers

    def unavailable(source, language, **kwargs):
        if language == "typescript":
            raise js_imports.JsImportSyntaxUnavailable("TypeScript parser unavailable")
        return original(source, language, **kwargs)

    monkeypatch.setattr(js_imports, "js_module_specifiers", unavailable)
    for targets in (["main.ts"], ["main.ts", "other.js"]):
        result = invoke_cli(cli_runner, [*args, *targets], cwd=root)
        assert result.exit_code == 5, result.output
        data = json.loads(result.stdout)
        assert data["summary"]["verification_complete"] is False
        category = data["categories"]["imports"]
        assert category["partial_success"] is True
        assert category["unverifiable_files"] == ["main.ts"]
        if len(targets) > 1:
            assert any("actually-missing" in v["message"] for v in category["violations"])


def test_repeated_verify_reloads_project_aliases(project_factory, cli_runner):
    root = project_factory(
        {
            "tsconfig.json": '{"compilerOptions":{"paths":{"@shared":["./known.ts"]}}}',
            "known.ts": "export const total = 1;\n",
            "main.ts": "import {total} from '@shared';\n",
        }
    )
    args = ["--json", "verify", "--checks", "imports", "main.ts"]
    first = invoke_cli(cli_runner, args, cwd=root)
    assert first.exit_code == 0, first.output
    (root / "tsconfig.json").write_text('{"compilerOptions":{"paths":{"@shared":["./absent.ts"]}}}', encoding="utf-8")
    second = invoke_cli(cli_runner, args, cwd=root)
    assert any("@shared" in v["message"] for v in json.loads(second.stdout)["categories"]["imports"]["violations"])


@pytest.mark.parametrize("filename", ["Panel.vue", "Panel.svelte", "use.mts", "use.cts", "use.cjs"])
def test_verify_scans_indexed_js_family_sources(project_factory, cli_runner, filename):
    source = "require('./absent-proof-file');" if filename.endswith(".cjs") else "import './absent-proof-file';"
    if filename.endswith((".vue", ".svelte")):
        source = f"<script>\n{source}\n</script>\n"
    root = project_factory({filename: source})
    result = invoke_cli(cli_runner, ["--json", "verify", "--checks", "imports", filename], cwd=root)
    findings = json.loads(result.stdout)["categories"]["imports"]["violations"]
    assert any(v["file"] == filename and "./absent-proof-file" in v["message"] for v in findings)
