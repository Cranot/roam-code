"""Verify JS module specifiers in the TypeScript project that owns the importing file."""

from __future__ import annotations

import json

import pytest

from tests.test_verify_imports import _invoke


def _statuses(project, file, prefix="@"):
    result = _invoke(["verify-imports", "--path", file], project, json_mode=True)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["summary"]["files_checked"] == 1
    return {row["name"]: row["status"] for row in data["imports"] if row["name"].startswith(prefix)}


def test_referenced_projects_scope_aliases_to_the_importer(project_factory):
    project = project_factory(
        {
            "tsconfig.json": json.dumps(
                {
                    "files": [],
                    "references": [
                        {"path": "./config.tools.json"},
                        {"path": "./config.app.json"},
                    ],
                }
            ),
            "config.app.json": json.dumps(
                {
                    "include": ["ui/**/*"],
                    "exclude": ["ui/generated"],
                    "compilerOptions": {"paths": {"@/*": ["./catalog/*"]}},
                }
            ),
            "config.tools.json": json.dumps(
                {
                    "files": ["build.ts"],
                    "compilerOptions": {"paths": {"@/*": ["./tools/*"]}},
                }
            ),
            "catalog/item.ts": "export const item = 1",
            "catalog/widgets/index.ts": "export const widgets = 1",
            "tools/task.ts": "export const task = 1",
            "other/absent.ts": "export const unrelated = 1",
            "ui/Panel.vue": "<script setup lang=\"ts\">\nimport {item} from '@/item.js'\nimport {widgets} from '@/widgets'\nimport {ghost} from '@/absent'\nimport {task} from '@/task'\n</script>",
            "ui/generated/hidden.ts": "import {item} from '@/item.js'",
            "build.ts": "import {task} from '@/task'\nimport {item} from '@/item.js'",
        }
    )
    assert _statuses(project, "ui/Panel.vue") == {
        "@/item.js": "resolved",
        "@/widgets": "resolved",
        "@/absent": "unresolved",
        "@/task": "unresolved",
    }
    assert _statuses(project, "build.ts") == {"@/task": "resolved", "@/item.js": "unresolved"}
    assert _statuses(project, "ui/generated/hidden.ts") == {"@/item.js": "unresolved"}


def test_direct_paths_require_exact_target_and_choose_most_specific_rule(project_factory):
    project = project_factory(
        {
            "tsconfig.json": json.dumps(
                {
                    "compilerOptions": {
                        "baseUrl": "client",
                        "paths": {
                            "@/*": ["lib/*"],
                            "@/specific/*": ["missing/*"],
                            "@one": ["missing/one", "lib/one"],
                        },
                    }
                }
            ),
            "client/lib/one.ts": "export const one = 1",
            "client/lib/specific/one.ts": "export const broad = 2",
            "elsewhere/invoice.ts": "export const invoice = 3",
            "elsewhere/decoy/notes.ts": "export const note = 4",
            "app.ts": "import {one} from '@one'\nimport {one as alt} from '@/specific/one'\nimport {invoice} from '@/missing/invoice'\nimport {note} from '@/decoy'",
        }
    )
    assert _statuses(project, "app.ts") == {
        "@one": "resolved",
        "@/specific/one": "unresolved",
        "@/missing/invoice": "unresolved",
        "@/decoy": "unresolved",
    }


def test_relative_config_inheritance_and_repeated_scan(project_factory):
    project = project_factory(
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "./ui"}]}),
            "ui/tsconfig.json": json.dumps({"extends": "../config/aliases", "include": ["*.ts"]}),
            "config/aliases.json": json.dumps(
                {"compilerOptions": {"baseUrl": "../modules", "paths": {"@service": ["service"]}}}
            ),
            "modules/service.ts": "export const service = 1",
            "ui/main.ts": "import {service} from '@service'",
            "ui/deeper/other.ts": "import {service} from '@service'",
        }
    )
    assert _statuses(project, "ui/main.ts") == {"@service": "resolved"}
    assert _statuses(project, "ui/deeper/other.ts") == {"@service": "unresolved"}
    (project / "config/aliases.json").write_text(json.dumps({"compilerOptions": {"paths": {"@service": ["./absent"]}}}))
    assert _statuses(project, "ui/main.ts") == {"@service": "unresolved"}


def test_overlapping_projects_do_not_merge_conflicting_substitutions(project_factory):
    project = project_factory(
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "./first.json"}, {"path": "./second.json"}]}
            ),
            "first.json": json.dumps({"include": ["src"], "compilerOptions": {"paths": {"@/*": ["./app/*"]}}}),
            "second.json": json.dumps(
                {"include": ["src"], "compilerOptions": {"paths": {"@/*": ["./app/*"], "@/tools/*": ["./build/*"]}}}
            ),
            "app/tools/task.ts": "export const task = 1",
            "app/shared.ts": "export const shared = 1",
            "src/main.ts": "import {task} from '@/tools/task'\nimport {shared} from '@/shared'",
        }
    )
    assert _statuses(project, "src/main.ts") == {"@/tools/task": "unresolved", "@/shared": "resolved"}


@pytest.mark.parametrize("uses_vite", [True, False])
def test_vite_asset_queries_require_the_declared_bundler_and_exact_file(project_factory, uses_vite):
    project = project_factory(
        {
            "package.json": json.dumps({"devDependencies": {"vite": "^7.0.0"} if uses_vite else {}}),
            "tsconfig.json": json.dumps({"compilerOptions": {"paths": {"@/*": ["assets/*"]}}}),
            "assets/example.txt": "sample\n",
            "assets/emitted.ts": "export const example = 1",
            "main.ts": "import url from '@/example.txt?url'\nimport text from './assets/example.txt?raw'\nimport absent from '@/missing.txt?raw'\nimport guess from '@/emitted.js?raw'\nimport other from '@/example.txt?unknown'",
        }
    )
    asset_status = "resolved" if uses_vite else "unresolved"
    assert _statuses(project, "main.ts", ("@", "./")) == {
        "@/example.txt?url": asset_status,
        "./assets/example.txt?raw": asset_status,
        "@/missing.txt?raw": "unresolved",
        "@/emitted.js?raw": "unresolved",
        "@/example.txt?unknown": "unresolved",
    }
