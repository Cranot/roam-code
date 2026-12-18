"""W1248 — Pattern-2 variant-D: ``roam trace`` resolution-state disclosure.

W1246 audit flagged ``trace`` as NON-COMPLIANT: it resolves TWO targets
(source + target) through ``find_symbol_id``'s 3-rung chain (exact name ->
exact qualified_name -> fuzzy LIKE LIMIT 50), iterates up to 50 x 50 = 2500
combinations, then emits a success envelope indistinguishable from the
fully-resolved case. W1248 wires per-target tier detection so the envelope
discloses:

* both exact            -> ``resolution: "symbol"``,     partial_success: False
* source fuzzy + tgt OK -> ``resolution: "fuzzy"``,      partial_success: True,
                            verdict carries ``[fuzzy: src]``,
                            ``src_resolution: "fuzzy"``, ``tgt_resolution: "symbol"``
* source OK + tgt fuzzy -> ``resolution: "fuzzy"``,      partial_success: True,
                            verdict carries ``[fuzzy: tgt]``,
                            ``src_resolution: "symbol"``, ``tgt_resolution: "fuzzy"``
* both fuzzy            -> ``resolution: "fuzzy"``,      partial_success: True,
                            verdict carries ``[fuzzy: src+tgt]``
* source unresolved     -> ``resolution: "unresolved"``, partial_success: True

The most-degraded outcome wins for the top-level ``resolution`` field;
per-target tiers are surfaced via ``src_resolution`` / ``tgt_resolution``
extension fields so consumers can distinguish "both fuzzy" from
"source fuzzy, target exact". This file pins all five cases.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


sys.path.insert(0, str(Path(__file__).parent))
from conftest import (  # noqa: E402 — relative-to-tests-dir import after sys.path mutation
    git_init,
    index_in_process,
    invoke_cli,
    parse_json_output,
)

# ---------------------------------------------------------------------------
# Fixture — two distinctively-named symbols connected by a call edge so
# trace finds a path; substrings drive the fuzzy LIKE tier independently
# on either side.
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_runner():
    return CliRunner()


@pytest.fixture
def two_target_project(tmp_path):
    """Two named symbols with a direct call edge between them.

    ``handle_payment_inbound`` and ``record_payment_outbound`` share the
    ``payment`` substring -- enough for LIKE matching -- but no shorter
    name collides, so we can drive each tier independently:

    * exact-match: pass the full name as both source and target.
    * fuzzy: pass a substring (``payment_inbound`` -> LIKE -> only
      ``handle_payment_inbound``; ``payment_outbound`` -> LIKE -> only
      ``record_payment_outbound``).
    * unresolved: pass a name nobody has.
    """
    proj = tmp_path / "trace_resolution"
    proj.mkdir()
    (proj / ".gitignore").write_text(".roam/\n")
    src = proj / "src"
    src.mkdir()

    (src / "core.py").write_text(
        "def record_payment_outbound(amount):\n"
        "    return amount\n"
        "\n"
        "def handle_payment_inbound(event):\n"
        "    return record_payment_outbound(event)\n"
    )

    git_init(proj)
    out, rc = index_in_process(proj)
    assert rc == 0, f"index failed:\n{out}"
    return proj


# ---------------------------------------------------------------------------
# Case 1 — both exact match.
# ---------------------------------------------------------------------------


@pytest.fixture
def field_project(tmp_path, cli_runner, monkeypatch):
    import json

    root = tmp_path / "fields"
    root.mkdir()
    files = {
        "books.prg": "UPDATE PAPERS SET USED = .T.\nUPDATE OTHER SET USED = .F.\n",
        "model.sql": "CREATE TABLE app.docs (id INT, has_rows BOOLEAN, spare BOOLEAN, active BOOLEAN, copied BOOLEAN);\n",
        "reader.php": """<?php
class Converter {
    function convert() { return ['docs' => $this->mapDocs(), 'docsStream' => fn() => $this->streamDocs()]; }
    function mapDocs() {
        foreach ($this->read(1, 'PAPERS') as $row) {
            $out[] = ['has_rows' => flag($row['used'])];
            // 'spare' => flag($row['used'])
        }
        foreach ($this->read(1, 'OTHER', 'PAPERS') as $x) {
            $out[] = ['spare' => flag($x['used'])];
        }
        foreach ($alternate->read(1, 'PAPERS') as $x) {
            $out[] = ['spare' => flag($x['used'])];
        }
        foreach ($this->read(1, 'OTHER') as $x) {
            $out[] = ['spare' => flag($x['used'])];
        }
    }
    function streamDocs() {
        foreach ($this->readRootStream('PAPERS') as $source) {
            $source = ['tag' => 'clean'] + $source;
            yield $this->prune($this->header($source, $other));
        }
        foreach ($this->readRootStream('OTHER') as $source) {
            $source = ['used' => false] + $source;
            yield $this->header($source, $other);
        }
    }
    function header($item, $unrelated) {
        return ['active' => flag($item['used']), 'copied' => $unrelated['used']];
    }
}
""",
        "Doc.php": """<?php
class Doc extends Model {
    protected $table = 'docs';
    protected $casts = ['has_rows' => 'boolean', 'spare' => 'boolean'];
    function guard() { return $this->getOriginal('has_rows'); }
}
class Decoy extends Model {
    protected $table = 'docs';
    protected $casts = ['other' => 'has_rows'];
    function save() { return Other::where('id', 1)->update(['has_rows' => false]); }
    function change() { return Doc::where('id', 1)->update(['has_rows' => true]); }
    function custom() {
        $table = (new Doc)->getTable();
        $rows = $db->table($table . ' AS d')->select('d.has_rows');
        return fn ($item) => ['storedFlag' => $item->old ? $item->has_rows : $item->live];
    }
    function decoy() {
        $table = (new Other)->getTable();
        $rows = $db->table($table . ' AS d')->select('d.has_rows');
        return fn ($item) => ['otherFlag' => $item->has_rows];
    }
}
""",
        "routes.php": "<?php return ['paper' => Resource::for(Doc::class)->inheritModelFields()];\n",
        "query.ts": """export interface Doc { hasRows: boolean; spare: boolean }
export const {useQuery: usePaperQuery} = createResourceQuery('paper', '/resource/paper', {})
""",
        "Store.vue": """<script setup lang="ts">
import {usePaperQuery} from './query'
import {exportRows, exportOther, exportView} from './writer'
const rows = usePaperQuery()
const table = columns().boolean('hasRows', 'Used')
const panel = ref(null)
const labels = props.rows.map(row => ({ activeLabel: row.storedFlag || '' }))
const fields = columns().text('activeLabel', 'Active')
function saveReport() { exportRows(rows.items.value) }
function saveView() { exportView(panel.value) }
function unrelated() { exportOther([]) }
</script>
<template><div ref="panel">List</div></template>
""",
        "writer.ts": """export function exportRows(rows: unknown[]) { return rows.length }
export function exportOther(values: unknown[]) { return values }
export function exportView(node: unknown) { return node }
""",
        "Other.vue": """<script setup lang="ts">
import {exportRows} from './writer'
const table = columns().boolean('hasRows', 'Other')
// usePaperQuery()
function other() { exportRows([]) }
</script>
""",
    }
    for name, source in files.items():
        (root / name).write_text(source, encoding="utf-8")
    (root / ".gitignore").write_text(".roam/\n")
    git_init(root)
    out, rc = index_in_process(root)
    assert rc == 0, out
    monkeypatch.chdir(root)

    def invoke(source="PAPERS.USED", target="app.docs.has_rows", *, as_json=True):
        result = invoke_cli(cli_runner, ["trace", "--field", source, target], cwd=root, json_mode=as_json)
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout) if as_json else result.stdout

    return root, invoke


def test_field_trace_keeps_column_scope_and_separates_shared_export(field_project):
    root, run = field_project
    result = run()
    info = result["summary"]
    assert info["mode"] == "field" and info["state"] == "candidate"
    assert not info["runtime_verified"] and not info["partial_success"]
    stages = result["stages"]
    assert stages["legacy"][0]["path"] == "books.prg"
    assert stages["mapping"][0]["line"] == 6 and stages["mapping"][0]["reader_line"] == 5
    assert stages["column"][0]["path"] == "model.sql"
    assert stages["model"][0]["path"] == "Doc.php"
    assert stages["resource"][0]["key"] == "paper"
    assert stages["query"][0]["field"] == "hasRows"
    assert {s["path"] for s in stages["screen"]} == {"Store.vue"}
    assert {(s["symbol"], s["evidence"]) for s in stages["export"]} == {
        ("exportRows", "query_rows"),
        ("exportView", "template_ref"),
    }
    assert {s["symbol"] for s in result["other_exports"]} == {"exportOther"}
    assert {(s["symbol"], s["line"]) for s in stages["backend"]} == {("getOriginal", 5), ("update", 11)}
    (projection,) = result["projection_hints"]
    assert projection["key"] == "storedFlag"
    assert projection["conditional"]
    assert projection["table_line"] < projection["select_line"] < projection["line"]
    assert projection["columns"] == [{"path": "Store.vue", "line": 7, "field": "activeLabel", "column_line": 8}]
    assert info["counts"]["model"] == 1
    assert result["stage_order"].index("query") < result["stage_order"].index("screen")
    assert "Other.vue" not in str(stages)
    output = run(as_json=False)
    assert "Store.vue" in output and "storedFlag" in output and "template_ref" in output


def test_field_trace_preserves_missing_links_and_rejects_namesakes(field_project):
    _, run = field_project
    for source, target, missing in (
        ("OTHER.USED", "app.docs.has_rows", "mapping"),
        ("PAPERS.USED", "app.docs.spare", "mapping"),
        ("PAPERS.USED", "other.docs.has_rows", "column"),
    ):
        result = run(source, target)
        assert result["summary"]["partial_success"]
        assert missing in result["summary"]["missing"]
        assert not result["stages"][missing]
        assert result["summary"]["state"] == "incomplete"


def test_field_trace_follows_a_returned_stream_row_without_inventing_later_stages(field_project):
    _, run = field_project
    result = run("papers.used", "app.docs.active")
    assert result["summary"]["partial_success"] and "model" in result["summary"]["missing"]
    (mapping,) = result["stages"]["mapping"]
    assert mapping["evidence"] == "stream_helper"
    assert mapping["symbol"] == "header"
    assert mapping["reader_line"] < mapping["call_line"] < mapping["line"]
    assert not run("OTHER.USED", "app.docs.active")["stages"]["mapping"]
    assert not run("PAPERS.USED", "app.docs.copied")["stages"]["mapping"]


@pytest.mark.parametrize(
    ("edit", "preserved"),
    [
        ("$item = $unrelated;", False),
        ("$item['used']++;", False),
        ("$item ['used'] = false;", False),
        ("unset($unrelated, $item['used']);", False),
        ("$item = ['used' => false] + $item;", False),
        ("$item = ['other' => false] + $item;", True),
        ("$unrelated['used'] = false;", True),
    ],
)
def test_field_stream_helper_preserves_input_until_return(field_project, edit, preserved):
    root, run = field_project
    reader = root / "reader.php"
    source = reader.read_text(encoding="utf-8").replace("return ['active'", edit + "\n        return ['active'")
    reader.write_text(source, encoding="utf-8")
    out, rc = index_in_process(root)
    assert rc == 0, out
    result = run("PAPERS.USED", "app.docs.active")
    assert bool(result["stages"]["mapping"]) is preserved
    assert ("mapping" in result["summary"]["missing"]) is not preserved


def test_trace_field_refuses_stale_and_ambiguous_evidence(field_project, monkeypatch):
    from roam.commands import cmd_trace

    root, run = field_project
    duplicate = root / "second.sql"
    duplicate.write_bytes((root / "model.sql").read_bytes())
    git_init(root)
    out, rc = index_in_process(root)
    assert rc == 0, out
    result = run()
    assert result["summary"]["partial_success"]
    assert result["summary"]["ambiguous"] == ["column"]
    monkeypatch.setattr(cmd_trace, "ensure_index", lambda: None)
    (root / "reader.php").write_text("<?php // changed", encoding="utf-8")
    result = run()
    assert "reader.php" in result["unavailable"]
    assert "mapping" in result["summary"]["missing"]


def test_field_trace_keeps_parse_loss_and_conflicting_types_visible(field_project):
    root, run = field_project
    f = root / "query.ts"
    f.write_text(
        f.read_text(encoding="utf-8").replace("createResourceQuery(", "createResourceQuery<Other>("), encoding="utf-8"
    )
    sql = root / "model.sql"
    sql.write_text(sql.read_text(encoding="utf-8") + "CREATE TABLE oops (", encoding="utf-8")
    out, rc = index_in_process(root)
    assert rc == 0, out
    result = run()
    assert result["summary"]["partial_success"]
    assert result["stages"]["column"]
    assert "model.sql" in result["syntax_issues"]
    assert "query" in result["summary"]["missing"]


def test_field_trace_without_matching_export_stays_partial(field_project):
    root, run = field_project
    page = root / "Store.vue"
    text = page.read_text(encoding="utf-8").replace("rows.items.value", "other.items.value")
    page.write_text(text.replace('ref="panel"', 'ref="elsewhere"'), encoding="utf-8")
    out, rc = index_in_process(root)
    assert rc == 0, out
    result = run()
    assert result["summary"]["partial_success"] and "export" in result["summary"]["missing"]
    assert not result["stages"]["export"]
    assert len(result["other_exports"]) == 3


def test_trace_file_anchors_do_not_fall_back_to_namesakes(cli_runner, two_target_project, monkeypatch):
    monkeypatch.chdir(two_target_project)
    start = r"src\core.py:handle_payment_inbound"
    end = "src/core.py:record_payment_outbound"

    def run(a, b):
        result = invoke_cli(cli_runner, ["trace", a, b], cwd=two_target_project, json_mode=True)
        import json

        assert result.exit_code in (0, 1)
        return json.loads(result.stdout)["summary"]

    summary = run(start, end)
    assert summary["state"] == "ok" and not summary["partial_success"]
    assert summary["src_resolution"] == summary["tgt_resolution"] == "symbol"
    assert run("other/core.py:handle_payment_inbound", end)["src_resolution"] == "unresolved"
    assert run(start, "src/core.py:payment_outbound")["tgt_resolution"] == "unresolved"


def test_exhaustive_trace_keeps_the_requested_direction(cli_runner, two_target_project, monkeypatch):
    monkeypatch.chdir(two_target_project)
    result = invoke_cli(
        cli_runner,
        ["trace", "record_payment_outbound", "handle_payment_inbound", "--exhaustive"],
        cwd=two_target_project,
        json_mode=True,
    )
    data = parse_json_output(result, "trace")
    assert data["summary"]["paths"] == 0
    assert "indexed" in data["summary"]["verdict"]


def test_trace_file_link_alone_is_not_a_symbol_path(cli_runner, tmp_path, monkeypatch):
    root = tmp_path / "trace_import"
    root.mkdir()
    (root / "store.py").write_text("def load(): return 1\n\ndef isolated(): return 2\n")
    (root / "screen.py").write_text("from store import load\n\ndef render(): return load()\n")
    git_init(root)
    out, rc = index_in_process(root)
    assert rc == 0, out
    monkeypatch.chdir(root)

    def run(dest, *opts, as_json=True):
        return invoke_cli(cli_runner, ["trace", "render", dest, *opts], cwd=root, json_mode=as_json)

    direct = parse_json_output(run("load"), "trace")
    assert direct["summary"]["state"] == "ok"
    assert direct["path"][-1]["edge_kind"] == "call"
    for opts in ([], ["--exhaustive"]):
        result = parse_json_output(run("isolated", *opts), "trace")
        assert result["summary"]["paths"] == 0 and result["path"] is None
    text = run("isolated", "--exhaustive", as_json=False).output
    assert "cannot affect" not in text and "indexed" in text.lower()


def test_both_exact_match_resolution_symbol(cli_runner, two_target_project, monkeypatch):
    """Exact source + exact target -> ``resolution=symbol``, partial_success=False.

    Both names exist verbatim and there's a direct call edge, so the
    envelope must look fully-resolved with no fuzzy markers.
    """
    monkeypatch.chdir(two_target_project)
    result = invoke_cli(
        cli_runner,
        ["trace", "handle_payment_inbound", "record_payment_outbound"],
        cwd=two_target_project,
        json_mode=True,
    )
    data = parse_json_output(result, "trace")
    summary = data["summary"]

    assert summary["resolution"] == "symbol"
    assert summary["partial_success"] is False
    assert summary["src_resolution"] == "symbol"
    assert summary["tgt_resolution"] == "symbol"
    # Top-level mirror also disclosed.
    assert data.get("resolution") == "symbol"
    assert data.get("partial_success") is False
    # Exact match on both -> verdict carries NO fuzzy suffix.
    assert "[fuzzy:" not in summary["verdict"]
    # Sanity: path actually traced.
    assert summary["state"] == "ok"
    assert summary["paths"] >= 1


# ---------------------------------------------------------------------------
# Case 2 — source fuzzy, target exact.
# ---------------------------------------------------------------------------


def test_source_fuzzy_target_exact(cli_runner, two_target_project, monkeypatch):
    """``payment_inbound`` -> LIKE-only match (``handle_payment_inbound``);
    target is exact. Envelope must say ``resolution=fuzzy``,
    ``src_resolution=fuzzy``, ``tgt_resolution=symbol``, and the verdict
    must carry the ``[fuzzy: src]`` suffix.
    """
    monkeypatch.chdir(two_target_project)
    result = invoke_cli(
        cli_runner,
        ["trace", "payment_inbound", "record_payment_outbound"],
        cwd=two_target_project,
        json_mode=True,
    )
    data = parse_json_output(result, "trace")
    summary = data["summary"]

    assert summary["resolution"] == "fuzzy"
    assert summary["partial_success"] is True
    assert summary["src_resolution"] == "fuzzy"
    assert summary["tgt_resolution"] == "symbol"
    assert data.get("resolution") == "fuzzy"
    assert data.get("partial_success") is True
    assert "[fuzzy: src]" in summary["verdict"]


# ---------------------------------------------------------------------------
# Case 3 — source exact, target fuzzy.
# ---------------------------------------------------------------------------


def test_source_exact_target_fuzzy(cli_runner, two_target_project, monkeypatch):
    """Exact source + fuzzy target (``payment_outbound`` -> LIKE) ->
    ``resolution=fuzzy``, ``src_resolution=symbol``, ``tgt_resolution=fuzzy``,
    verdict carries ``[fuzzy: tgt]``.
    """
    monkeypatch.chdir(two_target_project)
    result = invoke_cli(
        cli_runner,
        ["trace", "handle_payment_inbound", "payment_outbound"],
        cwd=two_target_project,
        json_mode=True,
    )
    data = parse_json_output(result, "trace")
    summary = data["summary"]

    assert summary["resolution"] == "fuzzy"
    assert summary["partial_success"] is True
    assert summary["src_resolution"] == "symbol"
    assert summary["tgt_resolution"] == "fuzzy"
    assert data.get("resolution") == "fuzzy"
    assert data.get("partial_success") is True
    assert "[fuzzy: tgt]" in summary["verdict"]


# ---------------------------------------------------------------------------
# Case 4 — both fuzzy.
# ---------------------------------------------------------------------------


def test_both_fuzzy(cli_runner, two_target_project, monkeypatch):
    """Both source + target driven through the LIKE tier ->
    ``resolution=fuzzy``, ``src_resolution=fuzzy``, ``tgt_resolution=fuzzy``,
    verdict carries the combined ``[fuzzy: src+tgt]`` suffix.
    """
    monkeypatch.chdir(two_target_project)
    result = invoke_cli(
        cli_runner,
        ["trace", "payment_inbound", "payment_outbound"],
        cwd=two_target_project,
        json_mode=True,
    )
    data = parse_json_output(result, "trace")
    summary = data["summary"]

    assert summary["resolution"] == "fuzzy"
    assert summary["partial_success"] is True
    assert summary["src_resolution"] == "fuzzy"
    assert summary["tgt_resolution"] == "fuzzy"
    assert data.get("resolution") == "fuzzy"
    assert data.get("partial_success") is True
    assert "[fuzzy: src+tgt]" in summary["verdict"]


# ---------------------------------------------------------------------------
# Case 5 — source unresolved.
# ---------------------------------------------------------------------------


def test_source_unresolved(cli_runner, two_target_project, monkeypatch):
    """A missing source name must exit non-zero AND the JSON envelope
    surfaces ``resolution=unresolved`` + ``partial_success=True``.

    cmd_trace's not-found branches echo the symbol-not-found envelope to
    stdout and raise SystemExit(1); the disclosure must still be present
    so MCP consumers see the Pattern-2 variant-D shape on failure too.
    """
    monkeypatch.chdir(two_target_project)
    result = invoke_cli(
        cli_runner,
        [
            "trace",
            "definitely_not_a_real_symbol_xyz",
            "record_payment_outbound",
        ],
        cwd=two_target_project,
        json_mode=True,
    )
    # Resolver miss exits non-zero so CI gating works.
    assert result.exit_code != 0
    # Body must NOT silently claim success and MUST carry the disclosure.
    import json

    payload = json.loads(result.output)
    summary = payload["summary"]
    assert summary["resolution"] == "unresolved"
    assert summary["partial_success"] is True
    assert summary["src_resolution"] == "unresolved"
    # Top-level mirror also disclosed.
    assert payload.get("resolution") == "unresolved"
    assert payload.get("partial_success") is True
    # Verdict must name the missing name; no silent success.
    assert "not found" in summary["verdict"].lower()
