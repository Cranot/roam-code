"""Use executable JS module references and preserve orphan-imports' local-file policy."""

from __future__ import annotations

import json

from tests.conftest import invoke_cli


def test_orphan_imports_reports_only_genuine_missing_local_modules(project_factory, cli_runner):
    root = project_factory(
        {
            "known.ts": "export const known = 1;\n",
            "styles.css": "body { color: black; }\n",
            "review.ts": (
                "import './side';\n"
                "import * as ns from './namespace';\n"
                "import type { Config } from './types';\n"
                "import {\n  real\n} from './missing-named';\n"
                "const { thing } = require('./common');\n"
                "import Foo = require('./typed');\n"
                "import { known } from './known'; import './styles.css';\n"
                "import external from '@company/declared';\n"
                "// require('./comment');\n"
                "/* require('./block'); */\n"
                "const sample = \"example require('./prose')\";\n"
                "const example = `example require('./template')`;\n"
                "const mixed = 1; // require('./inline');\n"
                "const result = await loader<typeof import('./shape')>();\n"
                "import recovered = require('./require-after');\n"
                "export { real as forwarded } from './reexport';\n"
                "void import('./lazy');\n"
            ),
            "Panel.vue": (
                "<template><p> require('./html')</p></template>\n"
                "<!-- <script> require('./commented-script')</script> -->\n"
                "<script setup lang='ts'>\n"
                "import Missing from './vue-real';\n"
                "</script>\n"
                "<style>/* require('./style') */</style>\n"
            ),
        }
    )
    result = invoke_cli(cli_runner, ["orphan-imports", "--lang", "javascript"], cwd=root, json_mode=True)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert not data["summary"].get("partial_success")
    values = [entry["value"] for entry in data["orphans"]]
    assert sorted((row["file"], row["line"], row["module"]) for row in values) == [
        ("Panel.vue", 4, "./vue-real"),
        ("review.ts", 1, "./side"),
        ("review.ts", 2, "./namespace"),
        ("review.ts", 3, "./types"),
        ("review.ts", 4, "./missing-named"),
        ("review.ts", 7, "./common"),
        ("review.ts", 8, "./typed"),
        ("review.ts", 16, "./shape"),
        ("review.ts", 17, "./require-after"),
        ("review.ts", 18, "./reexport"),
        ("review.ts", 19, "./lazy"),
    ]


def test_unavailable_parser_retains_other_files_and_discloses_partial_scan(project_factory, cli_runner, monkeypatch):
    from roam.languages import js_imports

    root = project_factory(
        {
            "complete.js": "import './genuine';\n",
            "unverified.ts": "import './unverified';\n",
        }
    )
    parse = js_imports.js_module_specifiers

    def unavailable(source, language):
        if language == "typescript":
            raise js_imports.JsImportSyntaxUnavailable("TypeScript grammar unavailable")
        return parse(source, language)

    monkeypatch.setattr(js_imports, "js_module_specifiers", unavailable)
    result = invoke_cli(cli_runner, ["orphan-imports", "--lang", "javascript"], cwd=root, json_mode=True)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["summary"]["partial_success"] is True
    assert data["summary"]["files_scanned"] == 1
    assert data["summary"]["verdict"].startswith("Incomplete import scan")
    assert [entry["value"]["module"] for entry in data["orphans"]] == ["./genuine"]
    assert any("unverified.ts" in annotation for annotation in data["warnings_out"])


def test_scanner_wide_failure_has_an_incomplete_verdict(project_factory, cli_runner, monkeypatch):
    from roam.commands import cmd_orphan_imports

    root = project_factory({"entry.ts": "import './genuine';\n"})

    def failed_scanner(conn):
        raise RuntimeError("required parser unavailable")

    monkeypatch.setitem(cmd_orphan_imports._SCANNERS, "javascript", failed_scanner)
    result = invoke_cli(cli_runner, ["orphan-imports", "--lang", "javascript"], cwd=root, json_mode=True)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["summary"]["partial_success"] is True
    assert data["summary"]["files_scanned"] == 0
    assert data["summary"]["verdict"].startswith("Incomplete import scan")


def test_partly_supported_sfc_retains_checked_imports(project_factory, cli_runner):
    root = project_factory(
        {
            "Panel.vue": (
                '<script lang="coffee">\nrequire("./unchecked")\n</script>\n'
                '<script setup lang="ts">\nimport "./confirmed-missing";\n</script>\n'
            ),
        }
    )
    result = invoke_cli(cli_runner, ["orphan-imports", "--lang", "javascript"], cwd=root, json_mode=True)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["summary"]["partial_success"] is True
    assert data["summary"]["files_scanned"] == 0
    assert data["summary"]["unverified_js_files"] == 1
    assert "Incomplete import scan" in data["summary"]["verdict"]
    assert any("Panel.vue" in warning for warning in data["warnings_out"])
    assert [(entry["value"]["module"], entry["value"]["line"]) for entry in data["orphans"]] == [
        ("./confirmed-missing", 5)
    ]
