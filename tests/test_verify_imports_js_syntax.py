"""verify-imports reports literal module expressions in executable JS/TS and SFC scripts."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from tests.test_verify_imports import _invoke


def _module_rows(project, filename):
    result = _invoke(["verify-imports", "--path", filename], project, json_mode=True)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    rows = [
        (r["name"], r["line"], r["status"])
        for r in data["imports"]
        if r["name"].startswith("./") or r["name"] == "regex-phantom"
    ]
    assert len(rows) == len(set(rows))
    return set(rows)


@pytest.mark.parametrize("filename", ["app.ts", "app.js"])
def test_source_text_does_not_hide_or_invent_modules(project_factory, filename):
    project = project_factory(
        {
            "existing.js": "export const example = 1",
            filename: (
                "const sample = \"import('./existing.js')\"; const real = import('./real-missing');\n"
                "const also = require('./existing.js'); /* import('./comment-missing') */ const end = import('./second');\n"
                "const text = \x60multi-line\n"
                "import {ghost} from './fixture-missing'\n"
                "\x60;\n"
                "// import('./line-comment')\n"
                "const regex = /require('regex-phantom')/;\n"
                "const interpolation = `result: ${import('./inside-expression')}`;\n"
                "import {\n  other\n} from './multi-missing';\n"
                "db.require('./not-node-require');\n"
            ),
        }
    )
    assert _module_rows(project, filename) == {
        ("./real-missing", 1, "unresolved"),
        ("./existing.js", 2, "resolved"),
        ("./second", 2, "unresolved"),
        ("./inside-expression", 8, "unresolved"),
        ("./multi-missing", 9, "unresolved"),
    }


def test_vue_only_scans_executable_script_regions(project_factory):
    project = project_factory(
        {
            "existing.ts": "export const example = 1",
            "Panel.vue": (
                "<template><p>import('./template-only')</p></template>\n"
                "<!-- <script>import('./commented-script')</script> -->\n"
                '<script setup lang="ts">\n'
                "const text = \"require('./quoted')\"; const actual = import('./existing');\n"
                "</script>\n"
                "<style>/* import('./style') */</style>\n"
            ),
        }
    )
    assert _module_rows(project, "Panel.vue") == {("./existing", 4, "resolved")}


def test_type_query_and_genuine_js_imports_survive_ts_parser_recovery(project_factory):
    project = project_factory(
        {
            "use.ts": (
                "declare function loader<T>(): Promise<T>;\n"
                "const obj = await loader<typeof import('./shape')>();\n"
                "import { binding } from './after-generic';\n"
                "const more = \"import('./quoted')\"; await import('./real-after');\n"
                "import type {Shape} from './type-only';\n"
                "import legacy = require('./require-after');\n"
                "const code = `spec: ${factory}({ loader: () => import('./inside-example') })`;\n"
            ),
        }
    )
    assert _module_rows(project, "use.ts") == {
        ("./shape", 2, "unresolved"),
        ("./after-generic", 3, "unresolved"),
        ("./real-after", 4, "unresolved"),
        ("./require-after", 6, "unresolved"),
    }


def test_source_rows_keep_spelling_and_do_not_gain_index_binding_names(project_factory):
    project = project_factory(
        {
            "lib.mjs": "export const entry = 1;\n",
            "use.ts": (
                r"import {entry as value} from './li\u0062.mjs';"
                "\n"
                "import type {Shape} from './lib.mjs';\n"
                "export {entry as another} from './lib.mjs';\n"
            ),
        }
    )
    result = _invoke(["verify-imports", "--path", "use.ts"], project, json_mode=True)
    rows = json.loads(result.stdout)["imports"]
    assert [(r["line"], r["name"], r["status"]) for r in rows] == [
        (1, r"./li\u0062.mjs", "resolved"),
        (3, "./lib.mjs", "resolved"),
    ]


def test_mixed_vue_script_support_keeps_verified_rows_and_reports_gap(project_factory):
    project = project_factory(
        {
            "Panel.vue": '<script src="./External.ts"></script>\n<script setup lang="coffee">x = 1</script>\n',
            "External.ts": "export const value = 2;\n",
        }
    )
    result = _invoke(["verify-imports", "--path", "Panel.vue"], project, json_mode=True)
    payload = json.loads(result.stdout)
    assert payload["summary"]["partial_success"]
    assert payload["syntax_unavailable_files"] == ["Panel.vue"]
    assert [(r["name"], r["line"], r["status"]) for r in payload["imports"]] == [
        ("./External.ts", 1, "resolved"),
    ]


def test_sealed_empty_parser_cache_discloses_unavailable_grammar(project_factory, tmp_path):
    project = project_factory({"use.ts": "import './unverified';\n"})
    cache = tmp_path / "empty-parser-cache"
    cache.mkdir()
    env = dict(os.environ, ROAM_TREE_SITTER_CACHE_SEALED="1", ROAM_TREE_SITTER_CACHE_DIR=str(cache))
    for mode in ("--json", "--sarif", ""):
        args = [sys.executable, "-m", "roam", *([mode] if mode else []), "verify-imports", "--path", "use.ts"]
        result = subprocess.run(args, cwd=project, env=env, capture_output=True, text=True, encoding="utf-8")
        assert result.returncode == 0, result.stderr
        if mode == "--json":
            payload = json.loads(result.stdout)
            assert payload["summary"]["partial_success"] and payload["summary"]["files_unverifiable"] == 1
            assert payload["syntax_unavailable_files"] == ["use.ts"]
            assert payload["imports"] == []
        elif mode == "--sarif":
            (warning,) = json.loads(result.stdout)["runs"][0]["results"]
            assert warning["ruleId"] == "unverifiable-file"
            assert "syntax" in warning["message"]["text"].lower()
        else:
            assert "source syntax unavailable" in result.stdout
            assert "could not be read" not in result.stdout
