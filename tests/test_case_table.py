from __future__ import annotations

import hashlib
import json

import pytest

from tests.conftest import invoke_cli

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


@pytest.fixture
def foxpro_comparison(tmp_path, cli_runner, monkeypatch):
    from roam.index.incremental import file_hash
    from tests.conftest import git_init, index_in_process
    from tests.test_foxpro import _build_synthetic_scx_sct

    root = tmp_path / "source"
    root.mkdir()
    methods = "PROCEDURE Init\nRETURN 3\nENDPROC\nPROCEDURE Total\nRETURN 8 && note\nENDPROC\n"
    table, memo = _build_synthetic_scx_sct(
        [
            {"objname": "Panel"},
            {"objname": "Button", "parent": "Panel", "methods": methods},
            {"objname": "Other", "methods": "PROCEDURE Total\nRETURN 0\nENDPROC\n"},
        ]
    )
    for extension, companion in (("scx", "sct"), ("vcx", "vct")):
        (root / f"demo.{extension}").write_bytes(table)
        (root / f"demo.{companion}").write_bytes(memo)
    (root / "menu.mpr").write_text("PROCEDURE Total\nRETURN 8\nENDPROC\n")
    git_init(root)
    assert (root / ".git" / "HEAD").is_file(), "FoxPro comparison requires a Git repository"
    out, rc = index_in_process(root)
    assert rc == 0, out
    monkeypatch.chdir(root)
    hashes = {p.name: file_hash(p) for p in root.glob("*") if p.suffix in {".scx", ".vcx", ".mpr"}}

    def run(target, command="case-table", *flags):
        doc = {
            "target": target,
            "sha256": hashes[target.split(":")[0]],
            "task": "accumulation",
            "reference_kind": "agreed",
            "reference": "Reviewed example",
            "cases": [{"id": "test", "inputs": {}, "reference": 8, "observed": 7}],
        }
        cases = tmp_path / "pairs.json"
        cases.write_text(json.dumps(doc))
        args = [command, *([target] if command == "case-table" else []), "--cases", str(cases), *flags]
        result = invoke_cli(cli_runner, args, json_mode=True)
        return json.loads(result.stdout)

    return root, run


def test_foxpro_case_target_confirms_decoded_method(foxpro_comparison):
    root, run = foxpro_comparison
    digest = hashlib.sha256(b"PROCEDURE Total\nRETURN 8\nENDPROC").hexdigest()
    raw = b"PROCEDURE Total\nRETURN 8 && note\nENDPROC\n"
    offset = (root / "demo.sct").read_bytes().index(raw)
    for extension, command in (("scx", "case-table"), ("vcx", "algo"), ("scx", "fingerprint")):
        target = f"demo.{extension}:demo.Panel.Button.Total"
        data = run(target, command)
        assert data["summary"]["differences"] == 1
        assert data["line"] == 1001 and data["line_kind"] == "synthetic"
        assert data["foxpro_method"] == {
            "record_index": 1,
            "procedure_index": 1,
            "qualified_name": "demo.Panel.Button.Total",
            "logical_source_sha256": digest,
            "memo_byte_start": offset,
            "memo_byte_end_exclusive": offset + len(raw),
        }
        counts = run(target, command, "--counts-only")
        assert counts["summary"]["differences"] == 1
        assert digest not in str(counts) and "demo" not in str(counts) and "memo_byte" not in str(counts)
    text = run("menu.mpr:Total")
    assert text["line"] == 1 and "foxpro_method" not in text


def test_foxpro_cases_require_one_method_and_complete_memo(foxpro_comparison, monkeypatch):
    from pathlib import Path

    root, run = foxpro_comparison
    for target in ("demo.scx:demo", "demo.vcx:demo.Panel", "demo.vcx:Total"):
        assert run(target)["summary"]["status"] == "invalid_cases"
    target = "demo.scx:demo.Panel.Button.Total"
    memo = root / "demo.sct"
    original = memo.read_bytes()
    listing = Path.iterdir
    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", lambda self: iter([*listing(self), memo] if self == root else listing(self)))
        assert run(target)["summary"]["status"] == "invalid_cases"
    memo.write_bytes(original.replace(b"RETURN 8", b"RETURN 9"))
    assert run(target, "algo", "--counts-only")["summary"]["status"] == "invalid_cases"
    memo.unlink()
    assert run(target, "case-table", "--counts-only")["summary"]["status"] == "invalid_cases"


@pytest.fixture
def comparison(project_factory, cli_runner, monkeypatch):
    root = project_factory({"billing.py": "def total(net, side): return net\n", "rates.py": "rate = 3\n"})
    monkeypatch.chdir(root)
    evidence = {
        "target": "billing.py:total",
        "sha256": hashlib.sha256((root / "billing.py").read_bytes()).hexdigest(),
        "task": "accumulation",
        "reference_kind": "source_model",
        "reference": "archive.prg lines 21-24",
        "cases": [
            {"id": "far", "inputs": {"net": 8, "side": "A"}, "reference": 3, "observed": 3},
            {"id": "miss", "inputs": {"net": 4, "side": "B"}, "reference": 0, "observed": False},
            {"id": "near", "inputs": {"net": 4, "side": "A"}, "reference": None, "observed": None},
        ],
    }

    def run(command, *args, raw=None):
        path = root.parent / (root.name + "-pairs.json")
        path.write_text(json.dumps(evidence) if raw is None else raw, encoding="utf-8")
        symbol = ["billing.py:total"] if command == "case-table" else []
        result = invoke_cli(cli_runner, [command, *symbol, "--cases", str(path), *args], json_mode=True)
        return json.loads(result.stdout)

    return evidence, run


def test_paired_results_stay_out_of_automatic_response_collection(comparison, monkeypatch, cli_runner):
    from pathlib import Path

    doc, run = comparison
    monkeypatch.setenv("ROAM_RUN_ID", "local-test")
    responses = Path(".roam/responses")
    before = set(responses.glob("*.json"))
    for mode in ("case-table", "algo", "fingerprint"):
        assert run(mode)["reference"] == doc["reference"]
        assert run(mode, "--counts-only")["summary"]["compared"] == 3
    assert run("algo", raw="invalid")["summary"]["partial_success"]
    assert set(responses.glob("*.json")) == before
    control = invoke_cli(cli_runner, ["case-table", "billing.py:total"], json_mode=True)
    assert control.exit_code == 0
    assert set(responses.glob("*.json")) - before


def test_private_remediation_review_preserves_unknowns_and_controls(comparison):
    doc, run = comparison
    doc.update(
        task="membership",
        reference_kind="agreed",
        reference="Local review of synthetic change records",
        checks=["update_present"],
        state_key=["update_present"],
    )
    doc["cases"] = [
        {
            "id": name,
            "inputs": {"update_present": True, "recheck": check},
            "reference": {"update_present": True, "reviewed": expected},
            "observed": {"update_present": True, "reviewed": True},
        }
        for name, check, expected in (("current", "matched", True), ("prior", "different_build", False))
    ]
    report = run("algo", "--counts-only")
    assert report["summary"]["differences"] == 1
    assert report["counts"]["checks"]["direct"]["hidden"] == 1
    assert report["counts"]["state"]["reference"]["minimum_mismatches"] == 1
    doc["cases"][1]["observed"]["reviewed"] = False
    doc["state_key"].append("recheck")
    current = run("algo", "--counts-only")
    assert current["summary"]["differences"] == 0
    assert current["counts"]["state"]["reference"]["repeated_groups"] == 0
    del doc["cases"][1]["observed"]
    missing = run("algo", "--counts-only")
    assert missing["summary"]["differences"] == 0 and missing["summary"]["partial_success"]
    assert missing["summary"]["compared"] == 1 and missing["summary"]["missing"] == 1
    selected = run("algo", "--select", ".summary.compared")
    assert selected["data"] == 1
    for flags in ([], ["--compact"]):
        assert run("algo", *flags, "--select", "._meta.cacheable")["data"] is False


def _membership_document(doc):
    doc["task"] = "membership"
    doc["cases"] = [
        {
            "id": f"private-{i}",
            "inputs": {"tenant": tenant, "code": code, "extra": i},
            "reference": ref,
            "observed": obs,
        }
        for i, (tenant, code, ref, obs) in enumerate(
            [
                ("one", "01", True, False),
                ("one", "1", True, True),
                ("two", "01", False, True),
                ("two", "1", False, False),
            ]
        )
    ]
    doc["membership"] = {"key": ["tenant", "code"], "group_by": ["tenant"], "population": 4, "rule": "covers"}


def test_membership_key_projections_show_hidden_collisions(comparison):
    doc, run = comparison
    _membership_document(doc)
    for row in doc["cases"]:
        row["inputs"]["cycle"] = 1
    doc["membership"]["key"].append("cycle")
    report = run("case-table", "--max-rows", "1")["membership_report"]
    risk = report["key_projections"]
    assert risk[0]["field"] == "tenant"
    assert risk[0]["without"] == {"distinct": 2, "conflated": 2, "mixed_reference": 2, "mixed_observed": 2}
    assert risk[1]["without"]["mixed_observed"] == 2
    assert risk[2]["without"]["conflated"] == 0
    assert risk[2]["alone"]["conflated"] == 3
    for cmd in ("case-table", "algo", "math", "fingerprint"):
        counts = run(cmd, "--counts-only")["counts"]["membership"]
        assert counts["key_projections"][0]["without"] == risk[0]["without"]
        assert "tenant" not in json.dumps(counts) and "cycle" not in json.dumps(counts)
    doc["cases"][0].pop("reference")
    partial = run("case-table")["membership_report"]
    assert partial["unknown"] == 1
    assert partial["key_projections"][0]["without"]["mixed_reference"] == 1


def test_membership_key_projections_match_grouping_on_all_complete_five_row_maps():
    from itertools import product

    from roam.commands.case_table_analysis import membership_report

    keys = [("1", 1, "a"), ("1", 1, "b"), (1, 1, "a"), ("01", 2, "a"), (1, 2, "a")]
    fields = ["company", "period", "code"]
    spec = {"key": fields, "population": len(keys)}
    for values in product([True, False, None], repeat=len(keys)):
        rows = []
        for i, (key, value) in enumerate(zip(keys, values)):
            row = {"id": str(i), "inputs": dict(zip(fields, key)), "observed": i % 2 == 0}
            if value is not None:
                row["reference"] = value
            rows.append(row)
        report = membership_report(rows, spec)
        for i, pair in enumerate(report["key_projections"]):
            for choice in ("alone", "without"):
                groups = {}
                for key, row in zip(keys, rows):
                    reduced = key[i] if choice == "alone" else key[:i] + key[i + 1 :]
                    groups.setdefault(reduced, []).append(row)
                assert pair[choice]["distinct"] == len(groups)
                assert pair[choice]["conflated"] == len(keys) - len(groups)
                for side in ("reference", "observed"):
                    mixed = sum(len({r[side] for r in group if side in r}) == 2 for group in groups.values())
                    assert pair[choice][f"mixed_{side}"] == mixed


def _decision_document(doc):
    _membership_document(doc)
    doc["membership"].update(rule="equal", decision="blocked", evidence=["reason", "unchanged"])
    for row in doc["cases"]:
        output = {"blocked": True, "reason": "expected-rule", "unchanged": True}
        row.update(reference=output, observed=output.copy())
    doc["cases"][0]["observed"]["reason"] = "other-rule"
    doc["cases"][1]["observed"]["unchanged"] = False
    doc["cases"][2]["observed"] = {"blocked": False, "reason": "ok", "unchanged": False}


def test_membership_checks_actual_decision_evidence(comparison):
    doc, run = comparison
    _decision_document(doc)
    doc["checks"] = ["blocked"]
    for cmd in ("case-table", "algo", "math", "fingerprint"):
        reply = run(cmd, "--counts-only")
        report = reply["counts"]["membership"]
        assert report["different_members"] == 1
        assert report["same_decision_different_evidence"] == 2
        assert report["violations"] == 3
        assert reply["counts"]["checks"]["direct"]["hidden"] == 2
        assert "other-rule" not in json.dumps(reply) and "unchanged" not in json.dumps(reply)
        assert "same decision" in reply["summary"]["verdict"]
    doc.pop("checks")
    doc["cases"][2]["observed"] = doc["cases"][2]["reference"]
    full = run("case-table")
    assert full["membership_report"]["violations"] == 2
    assert full["summary"]["equal_counts_different_members"] is False
    assert full["membership_report"]["witnesses"]["evidence"] == "private-0"
    doc["cases"][1]["observed"].pop("unchanged")
    partial = run("case-table", "--counts-only")
    assert partial["summary"]["partial_success"]
    assert partial["counts"]["membership"]["unknown"] == 1
    assert partial["summary"]["equal_counts_different_members"] is None
    assert "regression_test" not in run("case-table", "--emit-test")


@pytest.mark.parametrize("bad", ["empty", "overlap", "duplicate", "object", "covers", "extra", "type", "blank"])
def test_membership_rejects_ambiguous_decision_contracts(comparison, bad):
    doc, run = comparison
    _decision_document(doc)
    spec = doc["membership"]
    observed = doc["cases"][0]["observed"]
    if bad == "empty":
        spec["evidence"] = []
    elif bad == "overlap":
        spec["evidence"] = ["blocked"]
    elif bad == "duplicate":
        spec["evidence"] = ["reason", "reason"]
    elif bad == "object":
        observed["reason"] = {}
    elif bad == "covers":
        spec["rule"] = "covers"
    elif bad == "extra":
        observed["other"] = 1
    elif bad == "type":
        observed["blocked"] = 1
    else:
        observed["reason"] = " "
    assert run("case-table")["summary"]["status"] == "invalid_cases"


@pytest.mark.parametrize("kind", ["top", "row", "id", "context", "duplicate", "nonfinite"])
def test_membership_generated_rejects_scope_drift(comparison, tmp_path, kind):
    import runpy

    doc, run = comparison
    _membership_document(doc)
    for row in doc["cases"]:
        row["observed"] = row["reference"]
    script = tmp_path / "test_identity.py"
    script.write_text(run("case-table", "--emit-test")["regression_test"], encoding="utf-8")
    evaluate = runpy.run_path(str(script))["evaluate"]
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert evaluate(path) == 0
    row = doc["cases"][0]
    if kind == "top":
        doc["partial_success"] = True
    elif kind == "row":
        row["observed_reason"] = "wrong error"
    elif kind == "id":
        row["id"] = " "
    elif kind == "context":
        row["inputs"]["extra"] = 42
    elif kind == "duplicate":
        row["id"] = doc["cases"][1]["id"]
    else:
        row["inputs"]["extra"] = float("nan")
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError):
        evaluate(path)


def test_membership_generated_decision_test(comparison, tmp_path):
    import runpy

    doc, run = comparison
    _decision_document(doc)
    code = run("case-table", "--emit-test")["regression_test"]
    assert "expected-rule" not in code and "private-0" not in code
    script = tmp_path / "test_decision.py"
    script.write_text(code, encoding="utf-8")
    evaluate = runpy.run_path(str(script))["evaluate"]
    path = tmp_path / "capture.json"

    def replay():
        path.write_text(json.dumps(doc), encoding="utf-8")
        return evaluate(path)

    assert replay() == 3
    doc["cases"].reverse()
    for row in doc["cases"]:
        row["observed"] = dict(reversed(list(row["reference"].items())))
    assert replay() == 0
    row["observed"]["unchanged"] = 1
    assert replay() == 1
    row["observed"].pop("reason")
    with pytest.raises(ValueError):
        replay()
    row["observed"] = {"blocked": True, "reason": "other-rule", "unchanged": True}
    row["reference"] = row["observed"].copy()
    with pytest.raises(ValueError):
        replay()


def test_membership_detects_cancellation_before_display_limit(comparison):
    doc, run = comparison
    _membership_document(doc)
    spec = doc.pop("membership")
    auto = run("case-table", "--max-rows", "1")
    assert auto["summary"]["equal_counts_different_members"]
    assert auto["membership_report"]["different_members"] == 2
    assert len(auto["rows"]) == 1
    assert "equal counts" in auto["summary"]["verdict"].lower()
    doc["membership"] = spec
    full = run("case-table")["membership_report"]
    assert full["reference_true"] == full["observed_true"] == 2
    assert full["both_true"] == full["both_false"] == 1
    assert full["reference_only"] == full["observed_only"] == full["violations"] == 1
    assert full["group_count"] == 2 and full["groups_with_differences"] == 2
    assert full["cancelled_within_groups"] == 0 and full["cancelled_across_groups"] == 2
    assert full["witnesses"] == {"observed_only": "private-2", "reference_only": "private-0"}
    for command in ("case-table", "algo", "math", "fingerprint"):
        counts = run(command, "--counts-only")
        assert counts["summary"]["equal_counts_different_members"]
        assert counts["counts"]["membership"]["violations"] == 1
        assert not any(word in json.dumps(counts) for word in ("private-", "tenant", "billing.py", "archive.prg"))
        doc["cases"].reverse()
        assert run(command, "--counts-only") == counts
    spec["rule"] = "equal"
    spec["group_by"] = ["code"]
    strict = run("case-table")["membership_report"]
    assert strict["violations"] == 2
    assert strict["cancelled_within_groups"] == 2 and strict["cancelled_across_groups"] == 0


def test_membership_keeps_unequal_incomplete_and_exact_separate(comparison):
    doc, run = comparison
    _membership_document(doc)
    rows = doc["cases"]
    rows[2]["observed"] = False
    result = run("case-table", "--counts-only")
    assert not result["summary"]["equal_counts_different_members"]
    assert result["counts"]["membership"]["reference_only"] == 1
    rows[0]["observed"] = True
    assert run("case-table")["membership_report"]["violations"] == 0
    rows[0]["observed"] = False
    rows[2]["observed"] = True
    rows[3].pop("observed")
    partial = run("case-table", "--counts-only")
    assert partial["summary"]["partial_success"]
    assert partial["summary"]["equal_counts_different_members"] is None
    assert partial["counts"]["membership"]["different_members"] == 2
    assert partial["counts"]["membership"]["unknown"] == 1
    assert "regression_test" not in run("case-table", "--emit-test")
    rows.pop()
    short = run("case-table")
    assert short["summary"]["partial_success"]
    assert short["membership_report"]["unknown"] == 1
    assert short["summary"]["equal_counts_different_members"] is None


@pytest.mark.parametrize("kind", ["duplicate", "missing", "float", "null", "string", "group", "bool", "zero", "short"])
def test_membership_rejects_bad_keys_or_non_boolean_observations(comparison, kind):
    doc, run = comparison
    _membership_document(doc)
    if kind == "duplicate":
        doc["cases"][1]["inputs"]["code"] = "01"
    elif kind == "missing":
        doc["cases"][1]["inputs"].pop("tenant")
    elif kind == "group":
        doc["membership"]["group_by"] = ["extra"]
    elif kind in {"zero", "short"}:
        doc["membership"]["population"] = 0 if kind == "zero" else 3
    elif kind == "bool":
        doc["cases"][1]["inputs"]["code"] = True
    else:
        doc["cases"][1]["observed"] = {"float": 1.0, "null": None, "string": "false"}[kind]
    reply = run("case-table", "--counts-only")
    assert reply["summary"]["status"] == "invalid_cases" and reply["counts"] == {}


def test_membership_aggregate_checks_last_of_4096(comparison):
    doc, run = comparison
    _membership_document(doc)
    doc["membership"]["population"] = 4096
    doc["cases"] = [
        {"id": str(i), "inputs": {"tenant": "a", "code": i}, "observed": i == 4095, "reference": i == 0}
        for i in range(4096)
    ]
    report = run("case-table", "--counts-only")
    assert report["summary"]["equal_counts_different_members"]
    assert report["counts"]["membership"]["different_members"] == 2


def test_membership_emits_independent_executable_test(comparison, tmp_path):
    import subprocess
    import sys

    doc, run = comparison
    _membership_document(doc)
    script = run("case-table", "--emit-test")["regression_test"]
    assert "private-" not in script and "billing.py" not in script and "archive.prg" not in script
    assert "regression_test" not in run("case-table", "--counts-only", "--emit-test")
    check = tmp_path / "test_identity.py"
    check.write_text(script, encoding="utf-8")
    capture = tmp_path / "capture.json"

    def replay(code, raw=None):
        capture.write_text(raw if raw is not None else json.dumps(doc), encoding="utf-8")
        p = subprocess.run([sys.executable, "-I", "-B", str(check), str(capture)], capture_output=True)
        assert p.returncode == code, p.stdout + p.stderr

    replay(1)
    doc["cases"].reverse()
    replay(1)
    doc["cases"][-1]["observed"] = True
    replay(0)
    replay(3, raw='{"cases":[], "cases":[]}')
    doc["cases"][0]["reference"] = True
    replay(3)
    doc["cases"][0]["reference"] = False
    doc["cases"][0]["inputs"]["code"] = "different"
    replay(3)
    doc["cases"].pop()
    replay(3)


def test_emitted_membership_test_checks_dependency_scope_and_sanitizes_errors(comparison, tmp_path):
    import runpy

    doc, run = comparison
    _membership_document(doc)
    for row in doc["cases"]:
        row["observed"] = row["reference"]
    from pathlib import Path

    doc["dependencies"] = {"rates.py": hashlib.sha256(Path("rates.py").read_bytes()).hexdigest()}
    code = run("case-table", "--emit-test")["regression_test"]
    script = tmp_path / "test_scope.py"
    script.write_text(code, encoding="utf-8")
    capture = tmp_path / "private_key.json"
    executable = runpy.run_path(str(script))
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("ROAM_CASES", str(capture))
        for replacement in (
            {"sha256": "bad"},
            {"dependencies": {}},
            {"dependencies": {"rates.py": "bad"}},
            {"membership": {"key": ["private-key"]}},
            {"cases": []},
            {"cases": None},
        ):
            capture.write_text(json.dumps({**doc, **replacement}), encoding="utf-8")
            with pytest.raises(AssertionError, match="UNKNOWN") as error:
                executable["test_membership"]()
            assert "private" not in str(error.value)
        capture.write_text(
            json.dumps({**doc, "sha256": "5" * 64, "dependencies": {"rates.py": "b" * 64}}), encoding="utf-8"
        )
        executable["test_membership"]()


@pytest.mark.parametrize(("total", "positive", "off"), [(206, 56, 6), (31, 10, 1), (8, 4, 0)])
def test_membership_equal_counts_disclose_exact_affected_population(comparison, total, positive, off):
    doc, run = comparison
    _membership_document(doc)
    doc["membership"]["population"] = total
    doc["cases"] = [
        {
            "id": f"item-{i}",
            "inputs": {"tenant": "a" if i < positive else "b", "code": i},
            "reference": i < positive,
            "observed": off <= i < positive + off,
        }
        for i in range(total)
    ]
    reply = run("case-table", "--counts-only")
    counts = reply["counts"]["membership"]
    assert reply["summary"]["equal_counts_different_members"] is bool(off)
    assert counts["observed_true"] == counts["reference_true"] == positive
    assert counts["both_true"] == positive - off
    assert counts["different_members"] == counts["cancelled_across_groups"] == off * 2
    assert counts["violations"] == off


def test_membership_does_not_infer_integer_or_null_flags(comparison):
    doc, run = comparison
    assert "membership_report" not in run("case-table")
    _membership_document(doc)
    doc["cases"][1]["inputs"]["code"] = 1
    doc["cases"][0]["inputs"]["code"] = "1"
    assert run("case-table")["membership_report"]["population"] == 4
    doc["cases"][1]["inputs"]["code"] = "1"
    assert run("case-table")["summary"]["status"] == "invalid_cases"


def test_counts_only_discloses_aggregate_evidence_and_no_case_details(comparison):
    doc, run = comparison
    doc.update(
        reference="private-note",
        checks=["private-field"],
        state_key=["private-input"],
        probe={
            "kind": "continuation",
            "seed": "private-a",
            "peer": "private-b",
            "fields": ["actions"],
            "steps": ["private-next"],
        },
    )
    doc["cases"] = [
        {
            "id": "private-" + k,
            "inputs": {"actions": ["private-" + k], "private-input": 1},
            "reference": {"private-field": True, "other": k},
            "observed": {"private-field": True, "other": "a"},
        }
        for k in ("a", "b")
    ]
    for command in ("case-table", "algo", "fingerprint", "math"):
        reply = run(command, "--counts-only")
        assert set(reply) == {"command", "schema", "schema_version", "_meta", "summary", "counts"}
        assert reply["_meta"] == {"cacheable": False, "cache_ttl_s": 0}
        assert reply["summary"]["mode"] == "paired_counts"
        assert reply["summary"]["partial_success"] and reply["summary"]["differences"] == 1
        assert reply["counts"]["probe"]["pending"] == 2
        assert reply["counts"]["probe"]["observed"] == {"checked": 1, "changed": 0}
        assert reply["counts"]["checks"]["direct"] == {"checked": 2, "different": 1, "hidden": 1}
        assert reply["counts"]["state"]["reference"]["minimum_mismatches"] == 1
        assert reply["counts"]["state"]["observed"]["minimum_mismatches"] == 0
        assert all(s not in json.dumps(reply) for s in ("private-", "billing.py", doc["sha256"], "other", "actions"))
        renamed = json.dumps(doc).replace("private-", "renamed-").replace("other", "newfield")
        assert run(command, "--counts-only", "--compact", raw=renamed) == reply, command


def test_counts_only_large_direct_comparisons_cover_the_last_row(comparison):
    doc, run = comparison
    doc["checks"] = ["linked"]
    doc["cases"] = [
        {
            "id": f"private-{i}",
            "inputs": {"position": i},
            "reference": {"linked": True, "target": i},
            "observed": {"linked": True, "target": i if i % 2 else -1},
        }
        for i in range(4096)
    ]
    doc["cases"][-1].pop("observed")
    for command in ("case-table", "algo", "fingerprint"):
        reply = run(command, "--counts-only")
        summary = reply["summary"]
        assert summary["status"] == "incomplete"
        assert summary["partial_success"] and summary["missing"] == 1
        assert summary["compared"] == 4095 and summary["total"] == 4096
        assert reply["counts"]["checks"]["direct"] == {"checked": 4095, "different": 2048, "hidden": 2048}
        assert "private-" not in json.dumps(reply) and "billing.py" not in json.dumps(reply)
    doc["cases"].append({"id": "extra", "inputs": {}})
    assert run("case-table", "--counts-only")["summary"]["status"] == "invalid_cases"


def test_large_case_limits_and_cross_batch_duplicates(comparison):
    doc, run = comparison
    doc["cases"] = [{"id": str(i), "inputs": {"n": i}, "reference": i, "observed": i} for i in range(257)]
    assert run("fingerprint")["summary"]["status"] == "invalid_cases"
    assert run("fingerprint", "--counts-only")["summary"]["status"] == "compared"
    doc["state_key"] = ["n"]
    assert run("fingerprint", "--counts-only")["summary"]["status"] == "invalid_cases"
    del doc["state_key"]
    for field in ("inputs", "id"):
        original = doc["cases"][-1][field]
        doc["cases"][-1][field] = doc["cases"][0][field]
        assert run("algo", "--counts-only")["summary"]["status"] == "invalid_cases"
        doc["cases"][-1][field] = original


def test_counts_only_keeps_missing_and_unknown_separate(comparison):
    doc, run = comparison
    doc.update(reference_kind="unavailable", state_key=["net"])
    for row in doc["cases"]:
        row.pop("reference")
    reply = run("fingerprint", "--counts-only")
    summary = reply["summary"]
    assert summary["missing"] == 3 and summary["compared"] == 0
    assert summary["partial_success"] and summary["status"] == "incomplete"
    assert reply["counts"]["state"]["reference"]["minimum_mismatches"] is None
    assert reply["counts"]["state"]["observed"]["checked"] == 3


def test_counts_only_omits_rows_intentionally_and_rejects_bad_inputs(comparison, cli_runner):
    doc, run = comparison
    reply = run("case-table", "--counts-only", "--max-rows", "1")
    assert reply["summary"]["total"] == reply["summary"]["compared"] == 3
    assert reply["summary"]["differences"] == 1
    assert not reply["summary"]["partial_success"]
    invalid = run("algo", "--counts-only", raw="private-label")
    assert invalid["summary"]["status"] == "invalid_cases"
    assert invalid["summary"]["partial_success"] and invalid["counts"] == {}
    assert "private" not in json.dumps(invalid)
    for cmd in (["case-table", "billing.py:total"], ["fingerprint"], ["algo"]):
        error = invoke_cli(cli_runner, [*cmd, "--counts-only"], json_mode=True)
        assert error.exit_code == 2
        assert json.loads(error.stdout)["summary"]["status"] == "invalid_cases"


def test_counts_only_refuses_projection_and_never_creates_an_index(tmp_path, cli_runner, monkeypatch):
    root = tmp_path / "private-project"
    root.mkdir()
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("ROAM_NO_AUTO_INDEX", "1")
    file = tmp_path / "private-file.json"
    file.write_text(
        json.dumps(
            {
                "target": "private-file.py:private",
                "sha256": "0" * 64,
                "task": "membership",
                "reference_kind": "agreed",
                "reference": "private-note",
                "cases": [{"id": "private-id", "inputs": {}, "reference": 1, "observed": 1}],
            }
        ),
        encoding="utf-8",
    )
    args = ["algo", "--cases", str(file), "--counts-only"]
    result = invoke_cli(cli_runner, args, json_mode=True)
    assert result.exit_code != 0 and not (root / ".roam/index.db").exists()
    assert "private" not in result.stdout
    assert json.loads(result.stdout)["summary"]["status"] == "index_unavailable"
    projection = invoke_cli(cli_runner, ["--select", ".summary", *args])
    assert projection.exit_code != 0 and not projection.stdout.strip()


def test_counts_only_preserves_staleness_without_identifiers(comparison, monkeypatch):
    from pathlib import Path

    doc, run = comparison
    Path("rates.py").write_text("rate = 9\n", encoding="utf-8")
    monkeypatch.delenv("ROAM_REFUSE_STALE_INDEX", raising=False)
    answer = run("case-table", "--counts-only")
    assert answer["summary"]["partial_success"] and answer["summary"]["index_state"] == "stale"
    monkeypatch.setenv("ROAM_REFUSE_STALE_INDEX", "1")
    refused = run("case-table", "--counts-only")
    assert refused["summary"]["partial_success"] and refused["summary"]["status"] == "stale_index"
    assert refused["counts"] == {}
    assert "rates.py" not in json.dumps([answer, refused])


def test_translation_plan_reuses_answers_and_preserves_unknowns(comparison, monkeypatch):
    from pathlib import Path

    doc, run = comparison
    doc.update(reference_kind="unavailable", reference="Desktop pending")
    for row in doc["cases"]:
        del row["reference"]
    doc["alternatives"] = {
        "strict": {"far": 3, "miss": 0, "near": None},
        "blank": {"far": 3, "miss": False, "near": ""},
        "twin": {"far": 3, "miss": False, "near": None},
    }
    monkeypatch.setenv("ROAM_RUN_ID", "local-test")
    before = set(Path(".roam/responses").glob("*.json"))
    report = run("case-table", "--max-rows", "1")
    assert report["summary"]["missing"] == 3 and report["summary"]["partial_success"]
    assert report["fingerprints"] is None and "alternatives" not in report
    plan = report["translation_plan"]
    assert plan["selected_ids"] == ["miss", "near"] and plan["minimum"] == 2
    assert plan["unresolved"] == [["observed", "twin"]]
    assert plan["challenge_ids"] == ["miss", "near"] and plan["tied_to_observed"] == 1
    assert plan["separable_pairs"] == 5 and plan["tied_pairs"] == 1
    assert plan["status"] == "needs_reference"
    assert report["rows"][0]["id"] == "miss"
    doc["cases"].reverse()
    doc["alternatives"] = dict(reversed(doc["alternatives"].items()))
    for mode in ("algo", "math", "fingerprint"):
        assert run(mode)["translation_plan"] == plan
        compact = run(mode, "--counts-only")
        assert compact["counts"]["translations"]["minimum"] == 2
        assert compact["counts"]["translations"]["tied_pairs"] == 1
        assert all(term not in json.dumps(compact) for term in ("strict", "twin", "blank", "near", "Desktop"))
    assert set(Path(".roam/responses").glob("*.json")) == before

    doc["reference_kind"] = "runtime"
    doc["cases"][1]["reference"] = False
    reduced = run("case-table")["translation_plan"]
    assert reduced["rejected"] == {"strict": "miss"}
    assert reduced["selected_ids"] == ["near"]
    doc["cases"][0]["reference"] = None
    tied = run("fingerprint")["translation_plan"]
    assert tied["status"] == "needs_inputs" and tied["minimum"] == 0
    assert tied["remaining"] == ["observed", "twin"]
    doc["cases"][0]["reference"] = ""
    single = run("algo")["translation_plan"]
    assert single["status"] == "one_remaining" and single["remaining"] == ["blank"]
    assert single["rejected"]["observed"] == "near"
    assert single["challenge_ids"] is single["challenge_minimum"] is None
    doc["cases"][0]["reference"] = "unpredicted"
    doc["cases"][2]["reference"] = 3
    none = run("case-table")
    assert none["translation_plan"]["status"] == "none_remaining"
    assert none["summary"]["partial_success"] and none["summary"]["differences"] == 1
    assert run("algo", "--counts-only")["summary"]["partial_success"]
    del doc["alternatives"]
    assert run("fingerprint")["fingerprints"] == none["fingerprints"]


def test_translation_plan_one_removal_uses_unanswered_distinct_inputs(comparison, cli_runner):
    from pathlib import Path

    doc, run = comparison
    doc["cases"] = [{"id": k, "inputs": {"key": k}, "observed": 0} for k in "abc"]
    doc["alternatives"] = {
        "first": {"a": 1, "b": 0, "c": 1},
        "second": {"a": 0, "b": 1, "c": 1},
    }
    plan = run("case-table")["translation_plan"]
    guard = plan["resilient"]
    assert plan["selected_ids"] == ["c", "a"]
    assert guard["selected_ids"] == ["c", "a", "b"]
    assert guard["additional_ids"] == ["b"] and guard["minimum_additional"] == 1
    assert guard["survives_one_removal"] is True and guard["protected_pairs"] == 3
    assert guard["single_witness_pairs"] == []
    path = Path.cwd().parent / (Path.cwd().name + "-pairs.json")
    result = invoke_cli(cli_runner, ["case-table", doc["target"], "--cases", str(path)], json_mode=False)
    assert result.exit_code == 0 and "Extra checks if one result may be missing: b" in result.stdout
    for mode in ("algo", "fingerprint"):
        assert run(mode)["translation_plan"] == plan
        compact = run(mode, "--counts-only")["counts"]["translations"]["resilient"]
        assert compact == {"protected_pairs": 3, "single_witness_pairs": 0, "minimum_additional": 1}

    doc["cases"][0]["reference"] = 0
    reduced = run("case-table")["translation_plan"]["resilient"]
    assert set(reduced["selected_ids"]) == {"b", "c"}
    assert reduced["protected_pairs"] == 1
    doc["cases"][1]["reference"] = 0
    done = run("case-table")["translation_plan"]["resilient"]
    assert done["survives_one_removal"] is None and not done["selected_ids"]
    doc["cases"][0].pop("reference")
    doc["cases"][1].pop("reference")
    doc["cases"].pop()
    for prediction in doc["alternatives"].values():
        prediction.pop("c")
    fragile = run("case-table")["translation_plan"]["resilient"]
    assert fragile["protected_pairs"] == 1 and fragile["survives_one_removal"] is False
    assert fragile["single_witness_pairs"] == [
        {"pair": ["first", "observed"], "id": "a"},
        {"pair": ["observed", "second"], "id": "b"},
    ]
    result = invoke_cli(cli_runner, ["case-table", doc["target"], "--cases", str(path)], json_mode=False)
    assert result.exit_code == 0 and "Only a separates first from observed." in result.stdout


def test_translation_plan_one_removal_matches_exhaustive_conditional_cover():
    from itertools import combinations, product

    from roam.commands.case_table_analysis import translation_plan

    keys = "abcd"
    rows = [{"id": k, "inputs": {"key": k}, "observed": 0} for k in keys]
    for flags in product(range(4), repeat=len(keys)):
        values = {name: {k: (v >> i) & 1 for k, v in zip(keys, flags)} for i, name in enumerate(("x", "y"))}
        plan = translation_plan(values, rows)
        values["observed"] = dict.fromkeys(keys, 0)
        pairs = {
            pair: {k for k in keys if values[pair[0]][k] != values[pair[1]][k]}
            for pair in combinations(sorted(values), 2)
        }
        guard = plan["resilient"]
        singles = {p: next(iter(ids)) for p, ids in pairs.items() if len(ids) == 1}
        assert {tuple(row["pair"]): row["id"] for row in guard["single_witness_pairs"]} == singles
        protected = {p for p, ids in pairs.items() if len(ids) >= 2}
        assert guard["protected_pairs"] == len(protected)
        assert guard["survives_one_removal"] is (not singles if any(pairs.values()) else None)
        selected = guard["selected_ids"]
        assert selected == plan["selected_ids"] + guard["additional_ids"]
        assert len(selected) == len(set(selected))
        for lost in selected:
            kept = set(selected) - {lost}
            assert all(pairs[p] & kept for p in protected)
        base = set(plan["selected_ids"])
        extra = set(keys) - base
        optimum = next(
            n
            for n in range(len(extra) + 1)
            for more in combinations(extra, n)
            if all(len(ids & (base | set(more))) >= min(len(ids), 2) for ids in pairs.values())
        )
        assert len(guard["additional_ids"]) == guard["minimum_additional"] == optimum


@pytest.mark.parametrize("flags", [(), ("--counts-only",)])
def test_missing_reference_is_distinct_from_missing_observation(comparison, flags):
    doc, run = comparison
    for row in doc["cases"]:
        del row["reference"]
    summary = run("case-table", *flags)["summary"]
    assert summary["missing"] == 3 and summary["partial_success"]
    assert "3 missing references" in summary["verdict"]
    assert "missing observations" not in summary["verdict"]
    assert summary["missing_references"] == 3 and summary["missing_observations"] == 0

    # False and null are supplied observations. A row can lack both sides.
    doc["cases"][0]["reference"] = 3
    del doc["cases"][0]["observed"]
    del doc["cases"][1]["observed"]
    summary = run("case-table", *flags)["summary"]
    assert summary["missing"] == 3
    assert summary["missing_references"] == 2 and summary["missing_observations"] == 2
    assert "2 missing references" in summary["verdict"] and "2 missing observations" in summary["verdict"]


def test_translation_plan_prices_distinct_inputs_across_commands(comparison, cli_runner):
    from pathlib import Path

    doc, run = comparison
    doc["reference_kind"] = "unavailable"
    doc["cases"] = [{"id": k, "inputs": {"key": k}, "observed": 0} for k in "abcde"]
    doc["alternatives"] = {
        "first": dict(zip("abcde", [1, 1, 0, 1, 0])),
        "second": dict(zip("abcde", [2, 0, 1, 0, 1])),
    }
    default = run("case-table")["translation_plan"]
    assert default["selected_ids"] == ["a"] and "least_cost" not in default
    doc["case_costs"] = {"a": 99, "b": 4, "c": 3, "d": 2, "e": 6}
    data = run("case-table")
    assert "translation_plan" in data, data
    plan = data["translation_plan"]
    assert {k: v for k, v in plan.items() if k != "least_cost"} == default
    low = plan["least_cost"]
    assert set(low["selected_ids"]) == set(low["challenge_ids"]) == {"c", "d"}
    assert low["total_cost"] == low["challenge_cost"] == 5
    assert low["resilient"]["total_cost"] == 15
    assert low["resilient"]["survives_one_removal"]
    assert set(low["resilient"]["additional_ids"]) == {"b", "e"}
    assert "minimum_additional" not in low["resilient"]
    path = Path.cwd().parent / (Path.cwd().name + "-pairs.json")
    text = invoke_cli(cli_runner, ["case-table", doc["target"], "--cases", str(path)])
    assert text.exit_code == 0 and "Lowest supplied cost: 5" in text.stdout
    for cmd in ("math", "fingerprint"):
        assert run(cmd)["translation_plan"] == plan
        counts = run(cmd, "--counts-only")["counts"]["translations"]["least_cost"]
        assert counts == {"selected": 2, "additional": 2}
    doc["reference_kind"] = "runtime"
    doc["cases"][3]["reference"] = 1
    reduced = run("case-table")["translation_plan"]["least_cost"]
    assert reduced["challenge_cost"] is None and reduced["challenge_ids"] is None
    assert reduced["total_cost"] == 0 and not reduced["selected_ids"]
    assert reduced["resilient"]["survives_one_removal"] is None
    for bad in (
        None,
        {},
        {"a": 2},
        12,
        dict(doc["case_costs"], extra=2),
        *(dict(doc["case_costs"], a=v) for v in [True, -1, 0.1, "1", 2**60]),
    ):
        assert run("case-table", raw=json.dumps(dict(doc, case_costs=bad)))["summary"]["status"] == "invalid_cases"
    del doc["alternatives"]
    doc["reference_kind"] = "runtime"
    assert run("case-table")["summary"]["status"] == "invalid_cases"


def test_translation_plan_cost_matches_exhaustive_subsets():
    import itertools
    import random

    from roam.commands.case_table_analysis import translation_plan

    rng = random.Random(1712)
    ids = list("abcdef")
    rows = [dict(id=k, observed=0) for k in ids]
    subsets = [set(batch) for n in range(7) for batch in itertools.combinations(ids, n)]
    for _ in range(200):
        costs = {k: rng.randrange(6) for k in ids}
        values = {s: {k: rng.randrange(2) for k in ids} for s in ("x", "y", "z")}
        plan = translation_plan(values, rows, case_costs=costs)["least_cost"]
        values["observed"] = dict.fromkeys(ids, 0)
        pairs = {p: {k for k in ids if values[p[0]][k] != values[p[1]][k]} for p in itertools.combinations(values, 2)}

        def score(batch):
            return sum(costs[k] for k in batch), len(batch)

        for key in ("selected_ids", "challenge_ids"):
            cuts = [v for p, v in pairs.items() if v and (key == "selected_ids" or "observed" in p)]
            assert score(plan[key]) == min(score(s) for s in subsets if all(s & v for v in cuts))
        fixed = set(plan["selected_ids"])
        guard = plan["resilient"]
        full = set(guard["selected_ids"])
        assert full >= fixed and guard["total_cost"] == score(full)[0]
        assert all(len(full & cut) >= min(2, len(cut)) for cut in pairs.values())
        assert score(full) == min(
            score(s) for s in subsets if s >= fixed and all(len(s & cut) >= min(2, len(cut)) for cut in pairs.values())
        )


def test_translation_plan_one_removal_retains_repeated_partition_at_limit():
    from roam.commands.case_table_analysis import translation_plan

    rows = [{"id": str(i), "inputs": {"n": i}, "observed": 0} for i in range(256)]
    values = {f"x{i}": {row["id"]: i for row in rows} for i in range(1, 8)}
    plan = translation_plan(values, rows)
    assert plan["minimum"] == 1
    assert plan["resilient"]["selected_ids"] == ["0", "1"]
    assert plan["resilient"]["protected_pairs"] == 28


def test_translation_plan_challenges_observed_with_one_combined_input(comparison):
    doc, run = comparison
    doc["cases"] = [{"id": k, "inputs": {"key": k}, "observed": 0} for k in "abc"]
    doc["alternatives"] = {
        "first": {"a": 1, "b": 0, "c": 1},
        "second": {"a": 0, "b": 1, "c": 1},
    }
    plan = run("fingerprint")["translation_plan"]
    assert plan["minimum"] == 2 and plan["selected_ids"] == ["c", "a"]
    assert plan["challenge_minimum"] == 1 and plan["challenge_ids"] == ["c"]
    assert run("algo", "--counts-only")["counts"]["translations"]["challenge_minimum"] == 1
    doc["cases"][-1]["reference"] = 0
    matched = run("case-table")
    assert matched["translation_plan"]["remaining"] == ["observed"]
    assert matched["summary"]["partial_success"] and matched["summary"]["missing"] == 2
    doc["cases"][-1]["reference"] = 1
    changed = run("case-table")["translation_plan"]
    assert changed["remaining"] == ["first", "second"]
    assert changed["selected_ids"] == ["a"] and changed["challenge_ids"] is None


def test_translation_plan_only_selects_recordable_answers_and_shows_next_first(comparison, cli_runner):
    from pathlib import Path

    doc, run = comparison
    doc.update(checks=["total"])
    old = {"total": 5, "flag": True}
    new = {"total": 5, "flag": False}
    doc["cases"] = [
        {"id": "known", "inputs": {"a": 1}, "reference": old, "observed": new},
        {"id": "next", "inputs": {"a": 2}, "observed": new},
    ]
    doc["alternatives"] = {"x": {"known": old, "next": old}, "y": {"known": old, "next": new}}
    answer = run("case-table", "--max-rows", "1")
    assert answer["rows"][0]["id"] == "next"
    assert answer["summary"]["differences"] == answer["summary"]["hidden_comparisons"] == 1
    assert answer["translation_plan"]["selected_ids"] == ["next"]
    for bad in (5, {"total": 5}, {"wrong": True, "total": 5}):
        doc["alternatives"]["x"]["next"] = bad
        assert run("algo")["summary"]["status"] == "invalid_cases"
    doc["alternatives"]["x"]["next"] = old
    doc["cases"][1]["reference"] = old
    assert run("case-table")["translation_plan"]["remaining"] == ["x"]
    path = Path.cwd().parent / (Path.cwd().name + "-pairs.json")
    result = invoke_cli(cli_runner, ["case-table", doc["target"], "--cases", str(path)], json_mode=False)
    assert result.exit_code == 0 and "Remaining candidates: x" in result.stdout


def test_translation_plan_exact_minimum_beats_greedy_and_respects_binding(comparison):
    doc, run = comparison
    # A separates 8 pairs immediately, B and C only 7 each. Only B+C separate all ten.
    doc["cases"] = [{"id": k, "inputs": {"key": k}, "observed": 0} for k in "abc"]
    doc["alternatives"] = {
        "p": {"a": 0, "b": 0, "c": 1},
        "q": {"a": 2, "b": 0, "c": 2},
        "r": {"a": 1, "b": 1, "c": 0},
        "s": {"a": 1, "b": 2, "c": 0},
    }
    answer = run("case-table")
    assert answer["translation_plan"]["selected_ids"] == ["b", "c"]
    assert answer["translation_plan"]["separable_pairs"] == 10
    doc["dependencies"] = {"rates.py": "0" * 64}
    for mode in ("case-table", "algo", "fingerprint"):
        refused = run(mode)
        assert refused["summary"]["status"] == "invalid_cases" and "translation_plan" not in refused


@pytest.mark.parametrize("bad", [None, [], {}, "x", {"x": {}}, {"x": []}, {"x": {"extra": 0}}])
def test_translation_plan_requires_complete_predictions(comparison, bad):
    doc, run = comparison
    doc["alternatives"] = bad
    assert run("case-table")["summary"]["status"] == "invalid_cases"


def test_translation_plan_rejects_reserved_names_excess_and_missing_target(comparison):
    doc, run = comparison
    values = {row["id"]: 1 for row in doc["cases"]}
    for invalid in [{"observed": values}, {"reference": values}, {str(i): values for i in range(8)}]:
        doc["alternatives"] = invalid
        assert run("algo", "--counts-only")["summary"]["status"] == "invalid_cases"
    doc["alternatives"] = {"first": values}
    del doc["cases"][0]["observed"]
    assert run("fingerprint")["summary"]["status"] == "invalid_cases"


def _workflow(doc, actions, *, repeats=1):
    doc.update(checks=["answer"], followups={"history": "past", "action": "next"})
    doc["cases"] = []
    if repeats > 1:
        doc["followups"]["repeat"] = "run"
    for action, (refs, obs) in actions.items():
        for i, (expected, actual) in enumerate(zip(refs, obs, strict=True)):
            for k in range(repeats):
                inputs = {"past": [i], "next": action, "context": 1}
                if repeats > 1:
                    inputs["run"] = k
                row = {"id": f"{action}-{i}-{k}", "inputs": inputs}
                for side, value in (("reference", expected), ("observed", actual)):
                    if value is not ...:
                        row[side] = {"answer": value, "audit": row["id"]}
                doc["cases"].append(row)


def test_followups_keep_lost_and_new_distinctions_in_the_shortest_replay(comparison):
    doc, run = comparison
    _workflow(doc, {"private-control": ("01", "01"), "private-loss": ("01", "00"), "private-split": ("00", "01")})
    data = run("case-table", "--max-rows", "1")
    plan = data["followup_report"]
    assert plan["status"] == "compared"
    assert plan["selected_actions"] == ["private-loss", "private-split"]
    assert plan["counts"]["minimum_actions"] == 2
    assert plan["counts"]["collapsed"] == plan["counts"]["split"] == 1
    assert plan["counts"]["mismatched_cells"] == 2
    assert plan["next"]["kind"] == "inspect"
    assert plan["next"]["ids"] == ["private-loss-0-0", "private-loss-1-0"]
    assert data["rows"][0]["id"] in plan["next"]["ids"]
    assert data["summary"]["partial_success"]  # display limit never changes the plan
    doc["cases"].reverse()
    doc["followups"]["plan_sha256"] = plan["plan_sha256"]
    for mode in ("fingerprint", "math", "algo"):
        assert run(mode)["followup_report"] == plan
        slim = run(mode, "--counts-only")
        assert slim["counts"]["followups"] == plan["counts"]
        assert "private-" not in json.dumps(slim) and plan["plan_sha256"] not in json.dumps(slim)
    doc["cases"] = [r for r in doc["cases"] if r["inputs"]["next"] != "private-control"]
    assert run("case-table")["summary"]["status"] == "invalid_cases"


def test_followups_replan_repeats_before_missing_results_and_keep_unknowns(comparison):
    doc, run = comparison
    _workflow(doc, {"save": ([None, 0, False], [None, 0, False])}, repeats=2)
    rows = doc["cases"]
    rows[1]["observed"]["answer"] = False
    del rows[4]["reference"]
    conflict = run("case-table")
    plan = conflict["followup_report"]
    assert conflict["summary"]["partial_success"] and plan["status"] == "conflict"
    assert plan["next"]["ids"] == ["save-0-0", "save-0-1"]
    assert plan["counts"]["observed"]["conflicts"] == 1
    assert plan["counts"]["observed"]["unknown"] == 2
    assert plan["counts"]["paired"] == 0
    doc["followups"]["plan_sha256"] = plan["plan_sha256"]
    rows[1]["observed"]["answer"] = None
    partial = run("algo")["followup_report"]
    assert partial["status"] == "needs_results"
    assert partial["next"]["side"] == "reference" and partial["next"]["ids"] == ["save-2-0"]
    assert partial["next"]["paired_gain"] == 2
    assert partial["counts"]["observed"]["distinct"] == 3
    rows[4]["reference"] = dict(rows[4]["observed"])
    complete = run("fingerprint")
    final = complete["followup_report"]
    assert not complete["summary"]["partial_success"] and final["status"] == "compared"
    assert final["counts"]["paired"] == 3 and final["next"]["kind"] == "replay"
    assert final["selected_actions"] == ["save"] and len(final["selected_ids"]) == 6
    rows[0]["observed"]["answer"] = 0
    assert run("math", "--counts-only")["summary"]["partial_success"]


def test_followups_never_merge_nontransitive_unknowns_or_use_audit_as_an_answer(comparison):
    doc, run = comparison
    doc["reference_kind"] = "unavailable"
    blank = [...] * 3
    _workflow(doc, {"x": (blank, [0, 0, ...]), "y": (blank, [..., 0, 0]), "z": (blank, [0, ..., 1])})
    report = run("case-table")["followup_report"]
    observed = report["counts"]["observed"]
    assert observed["unknown"] == 2 and observed["distinct"] == 1 and observed["tied"] == 0
    assert report["selected_actions"] == ["z"]
    assert report["counts"]["reference"]["unknown"] == 3
    assert report["next"]["kind"] == "capture"
    assert report["next"]["side"] == "observed"
    assert report["next"]["ids"] == ["x-2-0"]
    for row in doc["cases"]:
        row.pop("observed", None)
    empty = run("case-table")["followup_report"]
    assert empty["selected_actions"] == [] and empty["next"]["kind"] == "capture"
    assert empty["counts"]["observed"]["missing"] == 9


def test_followups_preserve_direct_only_failures_and_request_a_new_action_for_ties(comparison):
    doc, run = comparison
    _workflow(doc, {"a": ("01", "01"), "b": ("00", "11")})
    plan = run("case-table")["followup_report"]
    assert plan["selected_actions"] == ["a", "b"]
    assert plan["counts"]["collapsed"] == plan["counts"]["split"] == 0
    assert plan["next"]["kind"] == "inspect" and plan["next"]["ids"] == ["b-0-0"]
    _workflow(doc, {"a": ("00", "00"), "b": ("00", "00")})
    tie = run("algo")["followup_report"]
    assert tie["next"]["kind"] == "extend" and tie["counts"]["reference"]["tied"] == 1
    assert tie["selected_actions"] == []


def test_followups_challenge_a_healthy_shortlist_with_known_alternatives(comparison):
    doc, run = comparison
    _workflow(doc, {"enter": ("01", "01"), "down": ("11", "11"), "left": ("00", "00")})
    assert run("case-table")["followup_report"]["selected_actions"] == ["enter"]
    for row in doc["cases"]:
        row["reference"] = dict(row["observed"])
    doc["alternatives"] = {
        label: {r["id"]: {**r["observed"], **change(r)} for r in doc["cases"]}
        for label, change in (
            ("private-row", lambda r: {"answer": "0"} if r["inputs"]["next"] == "down" else {}),
            ("private-unseen", lambda r: {"audit": "changed"}),
        )
    }
    result = run("fingerprint")
    report = result["followup_report"]
    assert report["selected_actions"] == ["down", "enter"]
    assert report["unchallenged"] == ["private-unseen"]
    assert report["counts"]["challenged"] == 1 and report["counts"]["unchallenged"] == 1
    assert report["next"]["kind"] == "extend"
    assert result["summary"]["partial_success"]
    assert "private-" not in json.dumps(run("algo", "--counts-only"))
    del doc["alternatives"]["private-unseen"]
    clean = run("case-table")
    assert clean["followup_report"]["next"]["kind"] == "replay"
    assert not clean["summary"]["partial_success"]
    del doc["alternatives"]
    for row in doc["cases"]:
        if row["inputs"]["next"] != "enter":
            row["observed"]["answer"] = "9"
    different = run("case-table")["followup_report"]
    assert different["selected_actions"] == ["down", "enter", "left"]


def test_followup_field_review_uses_only_stable_approved_fields(comparison):
    doc, run = comparison
    _workflow(doc, {"next": ("000", "000")}, repeats=2)
    for row in doc["cases"]:
        i = row["inputs"]["past"][0]
        for side in ("reference", "observed"):
            row[side].update(party="AAB"[i], signed=[0, 1, 1][i], nonce=row["id"])
    doc["followups"]["consider"] = ["party", "signed", "nonce"]
    result = run("case-table")
    report = result["followup_report"]
    assert report["field_review"]["add"] == ["party", "signed"]
    assert report["field_review"]["unstable"] == ["nonce"]
    assert report["counts"]["extra_fields"] == 2
    assert report["next"]["kind"] == "observe" and result["summary"]["partial_success"]
    assert report["counts"]["observed"]["tied"] == 3
    slim = run("fingerprint", "--counts-only")
    assert slim["counts"]["followups"]["extra_fields"] == 2
    assert "nonce" not in json.dumps(slim) and "party" not in json.dumps(slim)
    doc["checks"].extend(report["field_review"]["add"])
    del doc["followups"]["consider"]
    done = run("case-table")
    assert done["followup_report"]["counts"]["observed"]["distinct"] == 3
    assert done["followup_report"]["next"]["kind"] == "replay"
    assert not done["summary"]["partial_success"]
    doc["followups"]["consider"] = ["fabricated"]
    assert run("case-table")["summary"]["status"] == "invalid_cases"


def test_followup_plan_distinguishes_unavailable_reference_and_unstable_repeats(comparison):
    doc, run = comparison
    _workflow(doc, {"press": ("00", "00")}, repeats=2)
    tie = run("case-table")
    assert tie["summary"]["partial_success"] and "0/1 actions" not in tie["summary"]["verdict"]
    doc["cases"][0]["observed"]["answer"] = 1
    conflict = run("algo", "--counts-only")
    assert "1/2 stable cells" in conflict["summary"]["verdict"]
    assert "Minimum replay" not in conflict["summary"]["verdict"]
    _workflow(doc, {"press": ([..., ...], "01")})
    doc["reference_kind"] = "unavailable"
    pending = run("case-table")
    assert pending["followup_report"]["next"]["kind"] == "obtain_reference"
    assert "reference_kind" in pending["summary"]["verdict"]
    doc["followups"]["plan_sha256"] = pending["followup_report"]["plan_sha256"]
    doc["reference_kind"] = "agreed"
    for r in doc["cases"]:
        r["reference"] = dict(r["observed"])
    assert run("case-table")["followup_report"]["status"] == "compared"
    doc["task"] = "membership"
    assert run("case-table")["summary"]["status"] == "invalid_cases"


def test_followup_field_budget_can_trade_an_extra_field_for_a_whole_action(comparison):
    doc, run = comparison
    _workflow(doc, {"a": ("0000", "0000"), "b": ("0000", "0000")})
    doc["followups"]["consider"] = ["side", "party"]
    for row in doc["cases"]:
        i = row["inputs"]["past"][0]
        a = row["inputs"]["next"] == "a"
        for side in ("reference", "observed"):
            row[side].update(party=(i // 2 if a else i % 2), side=(i % 2 if a else 0))
    review = run("case-table")["followup_report"]["field_review"]
    assert review["tradeoffs"] == [
        {"add": ["party"], "actions": ["a", "b"]},
        {"add": ["party", "side"], "actions": ["a"]},
    ]
    doc["checks"].append("party")
    doc["followups"]["consider"] = ["side"]
    plan = run("algo")["followup_report"]
    assert plan["selected_actions"] == ["a", "b"]
    assert plan["field_review"]["tradeoffs"][-1] == {"add": ["side"], "actions": ["a"]}
    assert "party" not in json.dumps(run("algo", "--counts-only"))


def test_followups_reject_confounding_and_incomplete_input_grids(comparison):
    doc, run = comparison
    for case in ("drift", "gap", "axes", "checks", "too_many", "alias"):
        _workflow(doc, {str(i): ("01", "10") for i in range(13 if case == "too_many" else 2)})
        if case == "drift":
            doc["cases"][0]["inputs"]["context"] = True
        elif case == "gap":
            doc["cases"].pop()
        elif case == "axes":
            doc["followups"]["repeat"] = "past"
        elif case == "checks":
            del doc["checks"]
        elif case == "alias":
            doc["followups"]["plan_hash"] = "secret"
        result = run("case-table", "--counts-only")
        assert result["summary"]["status"] == "invalid_cases" and not result["counts"]
        assert "secret" not in json.dumps(result)


def test_history_pairs_expose_changed_relationships_despite_distinct_audit_fields(comparison):
    doc, run = comparison
    doc.update(state_key=["view"], checks=["visible"])
    doc["cases"] = [
        {
            "id": f"private-{i}",
            "inputs": {"view": "private-filter", "history": i},
            "reference": {"visible": i >= 2, "audit": i},
            "observed": {"visible": bool(i % 2), "audit": i},
        }
        for i in range(4)
    ]
    report = run("case-table", "--max-rows", "1")
    state = report["state_report"]
    assert state["observed"]["minimum_mismatches"] == state["reference"]["minimum_mismatches"] == 3
    pairs = state["history_pairs"]
    assert pairs["total"] == pairs["compared"] == 6 and pairs["missing"] == 0
    assert pairs["collapsed"] == pairs["split"] == pairs["both_different"] == 2
    assert pairs["both_equal"] == 0 and pairs["value_mismatches"] == 2
    assert pairs["collapsed_witness"] == ["private-0", "private-2"]
    assert pairs["split_witness"] == ["private-0", "private-1"]
    assert pairs["reference"] == pairs["observed"] == {"compared": 6, "different": 4, "hidden": 2}
    assert "0 hidden direct comparisons" in report["summary"]["verdict"]
    assert "4/6 reference pairs differ, 2 hidden" in report["summary"]["verdict"]
    doc["cases"].reverse()
    for mode in ("algo", "math", "fingerprint"):
        answer = run(mode)
        assert answer["state_report"]["history_pairs"] == pairs
        assert answer["fingerprints"] == report["fingerprints"]
        counts = run(mode, "--counts-only")
        aggregate = counts["counts"]["state"]["history_pairs"]
        assert aggregate["collapsed"] == aggregate["split"] == 2
        assert aggregate["observed"]["hidden"] == 2
        assert "4/6 observed pairs differ, 2 hidden" in counts["summary"]["verdict"]
        assert "private-" not in json.dumps(counts) and "visible" not in json.dumps(counts)
        assert "witness" not in json.dumps(aggregate)
    for row in doc["cases"]:
        row["observed"]["visible"] = not row["reference"]["visible"]
    inverse = run("case-table")
    pairs = inverse["state_report"]["history_pairs"]
    assert pairs["collapsed"] == pairs["split"] == 0 and pairs["value_mismatches"] == 4
    assert pairs["both_equal"] == 2 and pairs["both_different"] == 4
    assert "4 selected value mismatches" in inverse["summary"]["verdict"]
    for row in doc["cases"]:
        row["observed"]["visible"] = False
    collapsed = run("case-table")["state_report"]["history_pairs"]
    assert collapsed["collapsed"] == 4 and collapsed["split"] == 0
    assert collapsed["observed"]["hidden"] == 6


def test_history_pairs_preserve_unknowns_typed_values_and_group_boundaries(comparison):
    doc, run = comparison
    doc.update(state_key=["view"], checks=["value"])
    doc["cases"] = [
        {"id": k, "inputs": {"view": v, "order": k}, "reference": {"value": a}, "observed": {"value": b}}
        for k, v, a, b in [("a", 1, None, 0), ("b", 1, None, False), ("c", 1, True, 0), ("d", True, {}, {})]
    ]
    del doc["cases"][2]["observed"]
    answer = run("case-table")
    pairs = answer["state_report"]["history_pairs"]
    assert pairs["total"] == 3 and pairs["compared"] == 1 and pairs["missing"] == 2
    assert pairs["split"] == 1 and pairs["split_witness"] == ["a", "b"]
    assert pairs["reference"]["compared"] == 3 and pairs["observed"]["compared"] == 1
    assert pairs["collapsed_witness"] is None
    assert answer["summary"]["partial_success"]
    doc["cases"][2]["observed"] = {"value": 0}
    doc["state_key"].append("order")
    unique = run("fingerprint")
    assert unique["state_report"]["history_pairs"]["total"] == 0
    assert "No comparable history pairs" in unique["summary"]["verdict"]
    assert unique["summary"]["partial_success"]
    assert run("algo", "--counts-only")["summary"]["partial_success"]
    doc["state_key"].pop()
    doc["reference_kind"] = "unavailable"
    for row in doc["cases"]:
        del row["reference"]
    single = run("math", "--counts-only")["counts"]["state"]["history_pairs"]
    assert single["compared"] == 0 and single["missing"] == 3
    assert single["observed"]["different"] == 2 and single["value_mismatches"] is None
    for opts in ((), ("--counts-only",)):
        verdict = run("math", *opts)["summary"]["verdict"]
        assert "No direct comparisons" in verdict
        assert "2/3 observed pairs differ, 0 hidden" in verdict


def test_state_key_measures_irrecoverable_distinctions_per_side(comparison):
    doc, run = comparison
    # Three rows share a key. Two reference classes and one observed class.
    # True and 1 are distinct keys. Null is an actual result.
    doc["cases"] = [
        {"id": k, "inputs": {"key": [group], "history": k}, "reference": ref, "observed": obs}
        for k, group, ref, obs in [
            ("a", 1, None, None),
            ("b", 1, None, None),
            ("c", 1, False, None),
            ("d", True, 0, 0),
            ("e", True, False, False),
        ]
    ]
    ordinary = run("fingerprint")
    doc["state_key"] = ["key"]
    table = run("case-table", "--max-rows", "1")
    assert table["summary"]["partial_success"]
    report = table["state_report"]
    assert report["groups"] == 2
    assert report["reference"] == {
        "checked": 5,
        "repeated_groups": 2,
        "conflicting_groups": 2,
        "minimum_mismatches": 2,
        "witness": ["a", "c"],
    }
    assert report["observed"]["minimum_mismatches"] == 1
    assert report["observed"]["witness"] == ["d", "e"]
    doc["cases"].reverse()
    for mode in ("algo", "fingerprint"):
        answer = run(mode)
        assert answer["state_report"] == report
        assert answer["fingerprints"] == ordinary["fingerprints"]
        assert answer["summary"]["partial_success"] is False
        assert "at least 2" in answer["summary"]["verdict"]
    doc["state_key"].append("history")
    separated = run("case-table")["state_report"]
    assert separated["groups"] == 5
    assert separated["reference"]["repeated_groups"] == 0
    assert separated["reference"]["minimum_mismatches"] == 0


def test_state_key_reports_unknown_and_incomplete_sides(comparison):
    doc, run = comparison
    doc.update(state_key=["net"], reference_kind="unavailable")
    for row in doc["cases"]:
        row.pop("reference")
    answer = run("algo")
    assert answer["summary"]["partial_success"]
    assert answer["state_report"]["reference"]["minimum_mismatches"] is None
    assert answer["state_report"]["observed"]["minimum_mismatches"] == 1
    doc["cases"][-1].pop("observed")
    answer = run("fingerprint")
    assert answer["state_report"]["observed"]["checked"] == 2
    assert answer["state_report"]["observed"]["repeated_groups"] == 0
    assert answer["state_report"]["observed"]["witness"] is None


@pytest.mark.parametrize("bad", [[], "net", ["net", "net"], ["net", []], ["absent"]])
def test_state_key_requires_an_explicit_common_projection(comparison, bad):
    doc, run = comparison
    doc["state_key"] = bad
    assert run("case-table")["summary"]["status"] == "invalid_cases"


def test_checks_find_exact_supplement_and_preserve_full_result(comparison):
    doc, run = comparison
    # Greedy takes a then b then c. Only b+c cover all six differences in two fields.
    base = dict(a=0, b=0, c=0, balanced=True)
    doc["cases"] = [
        {"id": str(i), "inputs": {"i": i}, "reference": base, "observed": dict(base, **dict.fromkeys(fields, 1))}
        for i, fields in enumerate(["ab", "ab", "ac", "ac", "b", "c", ""])
    ]
    ordinary = run("fingerprint")
    doc["checks"] = ["balanced"]
    answers = [run(c) for c in ("case-table", "algo", "fingerprint")]
    report = answers[0]["check_report"]
    assert all(r["check_report"] == report for r in answers)
    assert answers[0]["fingerprints"] == ordinary["fingerprints"]
    assert answers[0]["summary"]["differences"] == 6
    assert "6 hidden" in answers[0]["summary"]["verdict"]
    assert report["direct"]["hidden"] == 6
    assert report["direct"]["witness"] == {"ids": ["0"], "fields": ["a", "b"]}
    assert report["minimum_extra"] == ["b", "c"]
    assert report["minimum_sets"] == 1
    assert "rows" not in answers[2]
    doc["checks"] += ["b", "c"]
    doc["cases"].reverse()
    fixed = run("fingerprint")
    assert fixed["check_report"]["direct"]["hidden"] == 0
    assert fixed["check_report"]["minimum_extra"] == []
    assert fixed["fingerprints"] == ordinary["fingerprints"]


def test_continuation_plans_matched_histories_and_exposes_a_transient_change(comparison):
    doc, run = comparison
    doc.update(reference_kind="unavailable", reference="One implementation", checks=["final"])
    doc["probe"] = {
        "kind": "continuation",
        "seed": "one",
        "peer": "two",
        "fields": ["history"],
        "steps": ["retry", "settle"],
    }
    doc["cases"] = [
        {"id": key, "inputs": {"history": [h], "region": 4}, "observed": {"final": True, "state": None, "count": 0}}
        for key, h in [("one", "first"), ("two", "second")]
    ]
    first = run("case-table")
    report = first["probe_report"]
    assert first["summary"]["partial_success"]
    assert report["inputs"] == 6 and report["pairs"] == 3 and report["pending"] == 4
    assert report["observed"]["checked"] == 1
    assert [s["observed"] for s in report["timeline"]] == ["equal", "unknown", "unknown"]
    for row in report["proposals"]:
        h = row["inputs"]["history"]
        assert row["inputs"]["region"] == 4
        value = False if h == ["second", "retry"] else None
        doc["cases"].append(dict(row, observed={"final": True, "state": value, "count": len(h)}))
    answer = run("algo")
    report = answer["probe_report"]
    assert report["observed"]["changed"] == 1 and report["reference"]["checked"] == 0
    assert [s["observed"] for s in report["timeline"]] == ["equal", "different", "equal"]
    assert report["fingerprints"]["inputs"] == first["probe_report"]["fingerprints"]["inputs"]
    assert report["fingerprints"]["observed"] and answer["fingerprints"] is None
    checks = answer["check_report"]
    assert checks["direct"]["checked"] == 0
    assert checks["observed"]["hidden"] == 1
    assert checks["minimum_extra"] == ["state"]
    assert checks["observed"]["witness"]["ids"] == report["timeline"][1]["ids"]
    assert answer["summary"]["partial_success"]
    doc["cases"].reverse()
    assert run("fingerprint")["check_report"] == checks


def test_check_masks_are_typed_and_include_changes_shared_with_the_reference(comparison):
    doc, run = comparison
    doc["checks"] = ["status"]
    doc["probe"] = {"kind": "round_trip", "seed": "a", "fields": ["actions"], "cycle": ["undo", "redo"]}
    doc["cases"] = []
    for key, steps, result in [("a", [], 0), ("b", ["undo", "redo"], False)]:
        value = {"status": "ok", "price": result, "line": [result]}
        doc["cases"].append({"id": key, "inputs": {"actions": steps}, "reference": value, "observed": value})
    answer = run("case-table")
    assert answer["summary"]["differences"] == 0
    report = answer["check_report"]
    assert report["observed"]["hidden"] == report["reference"]["hidden"] == 1
    assert report["minimum_extra"] == ["line"] and report["minimum_sets"] == 2
    assert report["direct"]["hidden"] == 0
    del doc["cases"][1]["observed"]
    partial = run("fingerprint")
    assert partial["summary"]["partial_success"]
    assert partial["check_report"]["observed"]["checked"] == 0
    assert partial["check_report"]["reference"]["hidden"] == 1
    assert partial["check_report"]["minimum_extra"] == ["line"]


@pytest.mark.parametrize("bad", ["empty", "duplicate", "absent", "nonobject", "different_keys", "limit"])
def test_check_fields_require_a_consistent_scope(comparison, bad):
    doc, run = comparison
    doc["checks"] = {"empty": [], "duplicate": ["ok", "ok"], "absent": ["typo"]}.get(bad, ["ok"])
    value = {"ok": 1}
    if bad == "limit":
        value.update({str(i): i for i in range(16)})
    for row in doc["cases"]:
        row.update(observed=value, reference=value)
    if bad in ("different_keys", "nonobject"):
        doc["cases"][0]["reference"] = {"ok": 1, "extra": False} if bad == "different_keys" else False
    assert run("case-table")["summary"]["status"] == "invalid_cases"


@pytest.mark.parametrize("bad", ["context", "peer", "actions", "overlap", "steps"])
def test_continuation_rejects_unmatched_or_ambiguous_histories(comparison, bad):
    doc, run = comparison
    doc["probe"] = {"kind": "continuation", "seed": "far", "peer": "miss", "fields": ["history"], "steps": ["z"]}
    doc["cases"][0]["inputs"] = {"history": ["x"], "n": 0}
    peer = doc["cases"][1]["inputs"] = {"history": ["y"], "n": 0}
    if bad == "context":
        peer["n"] = False
    if bad == "peer":
        doc["probe"]["peer"] = "missing"
    if bad == "actions":
        peer["history"] = "initial"
    if bad == "overlap":
        peer["history"] = ["x", "z"]
    if bad == "steps":
        doc["probe"]["steps"] = []
    assert run("algo")["summary"]["status"] == "invalid_cases"


def test_probe_generates_aligned_rows_then_distinguishes_shared_and_one_sided_changes(comparison):
    doc, run = comparison
    doc["probe"] = {"kind": "reorder", "seed": "base", "fields": ["amounts", "sides"]}
    seed = {"id": "base", "inputs": {"amounts": [2, 1, 2], "sides": ["a", "b", "a"], "rate": 13}}
    doc["cases"] = [dict(seed, reference=7, observed=7)]
    first = run("case-table")
    assert first["summary"]["partial_success"]
    probe = first["probe_report"]
    assert probe["inputs"] == 3 and probe["pending"] == 2
    assert probe["observed"]["checked"] == 0
    assert probe["fingerprints"]["observed"] is None
    assert {tuple(row["inputs"]["amounts"]) for row in probe["proposals"]} == {(1, 2, 2), (2, 2, 1)}
    for row in probe["proposals"]:
        assert set(row) == {"inputs", "id"}
        assert row["inputs"]["rate"] == 13
        assert sorted(zip(row["inputs"]["amounts"], row["inputs"]["sides"])) == [(1, "b"), (2, "a"), (2, "a")]
        doc["cases"].append(dict(row, reference=6, observed=6))

    shared = run("algo")
    assert shared["summary"]["differences"] == 0
    assert not shared["summary"]["partial_success"]
    assert shared["probe_report"]["patterns"]["both"] == 2
    assert shared["probe_report"]["patterns"]["neither"] == 1
    assert shared["probe_report"]["observed"]["witness"][0] == "base"
    assert "observed" in shared["summary"]["verdict"]
    for row in doc["cases"]:
        row["reference"] = 7
    stamp = run("fingerprint")
    report = stamp["probe_report"]
    assert report["patterns"]["observed_only"] == 2
    assert report["reference"]["changed"] == 0
    assert "proposals" not in report and "rows" not in stamp
    assert report["fingerprints"]["observed"] == shared["probe_report"]["fingerprints"]["observed"]
    assert report["fingerprints"]["reference"] != report["fingerprints"]["observed"]
    doc["cases"].reverse()
    assert run("case-table")["probe_report"]["fingerprints"] == report["fingerprints"]
    for row in doc["cases"]:
        row["observed"] = 5
    wrong = run("algo")
    assert wrong["summary"]["differences"] == 3
    assert wrong["probe_report"]["patterns"]["neither"] == 3


def test_probe_without_reference_preserves_partial_evidence_and_unrelated_controls(comparison):
    doc, run = comparison
    doc.update(reference_kind="unavailable", reference="Desktop unavailable", task="membership")
    doc["probe"] = {"kind": "padding", "seed": "one", "fields": ["code"]}
    doc["cases"] = [
        {"id": "one", "inputs": {"code": "A", "flow": 1}, "observed": None},
        {"id": "two", "inputs": {"code": " A", "flow": 1}, "observed": False},
        {"id": "three", "inputs": {"code": "A ", "flow": True}, "observed": 0},
        {"id": "four", "inputs": {"code": " A ", "flow": 1}},
    ]
    table = run("case-table")
    report = table["probe_report"]
    assert table["summary"]["partial_success"] and table["fingerprints"] is None
    assert report["pending"] == 1 and report["proposals"][0]["inputs"]["code"] == "A "
    assert report["pairs"] == 6 and report["patterns"]["unknown"] == 6
    assert report["observed"] == {"changed": 1, "checked": 1, "witness": ["one", "two"]}
    assert report["reference"]["checked"] == 0
    assert report["missing_ids"]["observed"] == ["four"]
    assert set(report["missing_ids"]["reference"]) == {"one", "two", "four"}
    assert "reference unchecked" in table["summary"]["verdict"]
    assert report["fingerprints"]["observed"] is None
    doc["cases"][3]["observed"] = False
    doc["cases"].append(dict(report["proposals"][0], observed=None))
    stamp = run("fingerprint")
    assert stamp["probe_report"]["fingerprints"]["observed"]
    assert stamp["probe_report"]["fingerprints"]["reference"] is None
    assert stamp["summary"]["partial_success"]
    doc["cases"][0]["reference"] = None
    assert run("case-table")["summary"]["status"] == "invalid_cases"


def test_probe_round_trip_does_not_execute_or_invent_results(comparison):
    doc, run = comparison
    doc["probe"] = {"kind": "round_trip", "seed": "base", "fields": ["actions"], "cycle": ["remove", "undo"]}
    doc["cases"] = [{"id": "base", "inputs": {"actions": ["insert"]}, "reference": 1, "observed": 1}]
    row = run("case-table")["probe_report"]["proposals"][0]
    assert row["inputs"]["actions"] == ["insert", "remove", "undo"]
    doc["cases"].append(dict(row, reference=2, observed=1))
    report = run("algo")["probe_report"]
    assert report["patterns"]["reference_only"] == 1
    assert report["observed"]["checked"] == 1


def test_probe_transfer_and_bounded_output(comparison):
    doc, run = comparison
    doc["probe"] = {"kind": "transfer", "seed": "base", "fields": ["terms"]}
    doc["cases"] = [{"id": "base", "inputs": {"terms": [205, -155]}, "reference": 7, "observed": 6}]
    report = run("case-table")["probe_report"]
    assert {tuple(r["inputs"]["terms"]) for r in report["proposals"]} == {(204, -154), (206, -156)}
    clipped = run("case-table", "--max-rows", "1")
    assert len(clipped["probe_report"]["proposals"]) == 1
    assert clipped["probe_report"]["pending"] == 2
    assert clipped["summary"]["partial_success"]


@pytest.mark.parametrize(
    "kind, fields, value",
    [
        ("other", ["net"], 1),
        ("padding", ["net"], " A "),
        ("transfer", ["net"], [True, 1]),
        ("reorder", ["net"], [1, 1]),
        ("reorder", ["net"], [1, 2, 3, 4, 5]),
        ("reorder", ["net", "side"], [1, 2, 3]),
        ("reorder", ["net", "net"], [1, 2]),
        ("round_trip", ["net"], []),
    ],
)
def test_probe_rejects_bad_domains(comparison, kind, fields, value):
    doc, run = comparison
    doc["probe"] = {"kind": kind, "seed": "far", "fields": fields}
    doc["cases"][0]["inputs"].update(net=value, side=[1, 2])
    assert run("case-table")["summary"]["status"] == "invalid_cases"


def test_probe_bounds_deduplication_and_seed_identity(comparison):
    doc, run = comparison
    doc["probe"] = {"kind": "reorder", "seed": "probe-1", "fields": ["items"]}
    doc["cases"] = [{"id": "probe-1", "inputs": {"items": [1, 2, 3, 4]}, "observed": 4}]
    report = run("case-table")["probe_report"]
    assert report["inputs"] == 24 and report["pending"] == 23 and report["pairs"] == 276
    assert len({r["id"] for r in report["proposals"]} | {"probe-1"}) == 24
    assert report["fingerprints"]["observed"] is None
    doc["cases"][0]["inputs"]["context"] = "x" * 12000
    assert run("case-table")["summary"]["status"] == "invalid_cases"
    doc["probe"]["seed"] = "absent"
    del doc["cases"][0]["inputs"]["context"]
    assert run("case-table")["summary"]["status"] == "invalid_cases"


def test_paired_cases_bind_helper_files_and_keep_observation_order(comparison):
    from pathlib import Path

    doc, run = comparison
    doc["dependencies"] = {"rates.py": hashlib.sha256(Path("rates.py").read_bytes()).hexdigest()}
    doc["cases"][1].update(reference=["ask", "warn"], observed=["warn", "ask"])
    data = run("fingerprint")
    assert data["summary"]["differences"] == 1
    assert data["fingerprints"]["observed"] != data["fingerprints"]["reference"]
    Path("rates.py").write_text("rate = 4\n", encoding="utf-8")
    for mode in ("case-table", "algo", "fingerprint"):
        changed = run(mode)
        assert changed["summary"]["status"] == "invalid_cases"
        assert not changed.get("fingerprints")


def test_paired_cases_conflicting_flags_do_not_run_other_modes(comparison):
    from pathlib import Path

    _, run = comparison
    for cmd, args in [
        ("fingerprint", ["--export", "skip.json"]),
        ("algo", ["--list-tasks"]),
        ("case-table", ["--pairwise"]),
    ]:
        assert run(cmd, *args)["summary"]["status"] == "invalid_cases"
    assert not Path("skip.json").exists()


def test_paired_cases_link_algo_and_fingerprint(comparison):
    doc, run = comparison
    table = run("case-table")
    assert table["summary"]["differences"] == 1 and table["summary"]["compared"] == 3
    assert table["summary"]["partial_success"] is False
    assert table["_meta"]["cacheable"] is False
    assert table["rows"][0]["id"] == "miss"
    assert table["rows"][0]["expected_answer"] is None
    assert table["rows"][0]["reference"] == 0 and table["rows"][0]["observed"] is False
    review = run("algo")
    assert review["review"]["question"] and review["task"] == "accumulation"
    assert review["contrast"] == {"difference": "miss", "control": "near", "changed_inputs": ["side"]}
    stamp = run("fingerprint")
    assert table["fingerprints"] == stamp["fingerprints"] == review["fingerprints"]
    assert stamp["fingerprints"]["reference"] != stamp["fingerprints"]["observed"]
    assert "rows" not in stamp
    doc["cases"].reverse()
    assert run("fingerprint")["fingerprints"] == stamp["fingerprints"]
    doc["cases"][1]["observed"] = 0
    same = run("fingerprint")
    assert same["fingerprints"]["reference"] == same["fingerprints"]["observed"]
    assert same["summary"]["differences"] == 0
    doc["cases"][0]["inputs"]["net"] = 7
    assert run("fingerprint")["fingerprints"]["inputs"] != stamp["fingerprints"]["inputs"]


def test_paired_cases_missing_is_distinct_from_null_and_cap(comparison):
    doc, run = comparison
    del doc["cases"][2]["observed"]
    result = run("case-table", "--max-rows", "1")
    assert result["summary"]["partial_success"]
    assert (result["summary"]["compared"], result["summary"]["missing"], result["summary"]["differences"]) == (2, 1, 1)
    assert len(result["rows"]) == 1 and result["rows"][0]["id"] == "miss"
    assert result["summary"]["omitted"] == 2
    assert run("fingerprint")["fingerprints"] is None
    assert run("algo")["contrast"]["control"] == "far"


@pytest.mark.parametrize("problem", ["duplicate", "stale", "target", "task", "empty", "nan", "ambiguous_json"])
def test_paired_cases_refuse_invalid_evidence(comparison, problem):
    doc, run = comparison
    raw = None
    if problem == "duplicate":
        doc["cases"][0]["id"] = "miss"
    elif problem == "stale":
        doc["sha256"] = "0" * 64
    elif problem == "target":
        doc["target"] = "unknown.py:total"
    elif problem == "task":
        doc["task"] = "imaginary"
    elif problem == "empty":
        doc["cases"] = []
    elif problem == "nan":
        doc["cases"][0]["observed"] = float("nan")
    else:
        raw = json.dumps(doc).replace('"observed": 3', '"observed": 2, "observed": 3')
    result = run("case-table", raw=raw)
    assert result["summary"]["partial_success"]
    assert result["summary"]["status"] == "invalid_cases"
    assert not result.get("fingerprints")


def test_python_table(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {
            "classify.py": """from enum import Enum
class Mode(Enum):
    FAST = "fast"
    SAFE = "safe"
def classify(mode: Mode, enabled: bool, failed: bool):
    if failed:
        raise ValueError("failed")
    if mode == Mode.FAST and enabled:
        return "fast"
    return "safe"
def helper(value):
    return value
def caller():
    helper(0)
    return helper(1)
class Service:
    def call(self):
        return helper(2)
""",
            "test_classify.py": """from classify import classify, Mode, helper
def test_fast():
    assert classify(Mode.FAST, True, False) == "fast"
def test_helper():
    assert helper(3) == 3
""",
        }
    )
    monkeypatch.chdir(project)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "classify"], json_mode=True).stdout)
    assert [d["name"] for d in data["dimensions"]] == ["mode", "enabled", "failed"]
    assert data["coverage"]["total_rows"] == 8
    assert len(data["rows"]) == 8
    assert sum(r["coverage"] == "test_call_observed" for r in data["rows"]) == 1
    assert sum(r["coverage"] == "no_test_observed" for r in data["rows"]) == 7
    covered = next(r for r in data["rows"] if r["coverage"] == "test_call_observed")
    assert covered["outcome"]["value"] == "fast"
    assert any(r["outcome"]["kind"] == "raise" for r in data["rows"])
    helper = json.loads(invoke_cli(cli_runner, ["case-table", "helper", "--call-sites"], json_mode=True).stdout)
    assert helper["coverage"]["total_rows"] == 4
    assert {r["caller_kind"] for r in helper["rows"]} == {"function", "method", "test"}
    assert sum(r["coverage"] == "test_call_observed" for r in helper["rows"]) == 1


def test_call_sites_from_component_and_nested_test(project_factory, cli_runner, monkeypatch):
    root = project_factory(
        {
            "labels.ts": (
                "export function labelFor(mode: 'fast' | 'slow', saved: boolean) {\n"
                "  return mode === 'fast' && saved ? 'done' : 'hold'\n}\n"
            ),
            "Card.vue": (
                '<template><div/></template>\n<script setup lang="ts">\n'
                "import { labelFor } from './labels'\n"
                "function refresh() {\n  log(labelFor('slow', true))\n"
                "  log(`row ${labelFor('fast', false)}`)\n}\n</script>\n"
            ),
            "tests/labels.test.ts": (
                "import { labelFor } from '../labels'\n"
                "describe('labels', () => {\n"
                "  it('modes', () => {\n"
                "    expect(labelFor('fast', true)).toBe('done')\n"
                "    expect(labelFor('slow', false)).toBe('hold')\n"
                "    expect(other.labelFor('fast', false)).toBe('other')\n"
                "  })\n"
                "  it('other', (labelFor) => { labelFor('slow', true) })\n})\n"
            ),
        }
    )
    monkeypatch.chdir(root)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "labelFor", "--call-sites"], json_mode=True).stdout)
    assert data["coverage"]["unparsed_callers"] == 0
    assert [(r["file"], r["line"]) for r in data["rows"]] == [
        ("Card.vue", 5),
        ("Card.vue", 6),
        ("tests/labels.test.ts", 4),
        ("tests/labels.test.ts", 5),
    ]
    assert data["coverage"]["test_call_observed"] == 2
    table = json.loads(invoke_cli(cli_runner, ["case-table", "labelFor"], json_mode=True).stdout)
    assert table["coverage"]["test_call_observed"] == 2
    assert [r["outcome"]["value"] for r in table["rows"]].count("done") == 1
    assert all(r["expected_answer"] is None for r in table["rows"])
    mapping = json.loads(invoke_cli(cli_runner, ["test-map", "labelFor"], json_mode=True).stdout)
    assert mapping["summary"]["direct_call_edges"] == 1
    assert [r["line"] for r in mapping["direct_tests"] if r["edge_kind"] == "call"] == [4]
    assert "1 call edge" in invoke_cli(cli_runner, ["test-map", "labelFor"]).stdout
    component = json.loads(invoke_cli(cli_runner, ["case-table", "Card.vue:refresh"], json_mode=True).stdout)
    assert component["summary"]["status"] == "ok"


def test_unresolved_caller_is_not_an_observed_test(project_factory, cli_runner, monkeypatch):
    root = project_factory(
        {
            "labels.ts": "export function labelFor(saved: boolean) { return saved }\n",
            "tests/labels.test.ts": "import { labelFor } from '../labels'\nlabelFor(true)\n",
        }
    )
    monkeypatch.chdir(root)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "labelFor", "--call-sites"], json_mode=True).stdout)
    assert data["coverage"]["unparsed_callers"] == 1
    assert data["summary"]["partial_success"]
    assert data["coverage"]["test_call_observed"] == 0
    assert data["test_map"]["direct_tests"] == []
    assert data["rows"][0]["coverage"] == "unresolved_caller"


def test_mapping_loop_probes_are_correlated_and_advisory(project_factory, cli_runner, monkeypatch):
    root = project_factory(
        {
            "lookup.py": (
                "def check_entries(entries, keys):\n"
                "    for key in sorted(keys):\n"
                "        item = entries.get(key)\n"
                "        if item is None: return 'absent'\n"
                "        if item[0] == 'pause': return 'held'\n"
                "    return 'ok'\n"
                "def unrelated(entries, keys):\n"
                "    for key in keys:\n"
                "        item = entries.get('fixed')\n"
                "        if item is None: return 'absent'\n"
                "        if item[0] == 'pause': return 'held'\n"
            )
        }
    )
    monkeypatch.chdir(root)

    def scan(name, *args):
        return json.loads(invoke_cli(cli_runner, ["case-table", name, *args], json_mode=True).stdout)

    data = scan("check_entries")
    assert [r["scenario"] for r in data["rows"]] == ["empty", "missing", "match", "other"]
    assert data["rows"][2]["inputs"] == {"entries": {"key": ["pause"]}, "keys": ["key"]}
    assert all(r["expected_answer"] is None and r["outcome"]["kind"] == "unknown" for r in data["rows"])
    assert data["coverage"]["test_call_observed"] == 0
    assert data["coverage"]["reduction"] == "mapping_loop_examples"
    assert scan("check_entries", "--max-rows", "2")["coverage"]["truncated"]
    assert scan("unrelated")["coverage"]["total_rows"] == 1


def test_javascript_table(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {
            "classify.ts": """export enum Mode { FAST, SAFE }
export function classify(mode: Mode, enabled: boolean, code: number | null) {
  if (code === null) { throw new Error("missing"); }
  if (mode === Mode.FAST && enabled) { return "fast"; }
  if (code === 0) { return "ok"; }
  return "safe";
}
""",
            "test_classify.ts": """import { classify, Mode } from './classify';
function test_fast() { return classify(Mode.FAST, true, 0); }
""",
        }
    )
    monkeypatch.chdir(project)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "classify"], json_mode=True).stdout)
    assert [d["name"] for d in data["dimensions"]] == ["mode", "enabled", "code"]
    assert data["coverage"]["total_rows"] == 12
    assert any(r["outcome"]["kind"] == "throw" for r in data["rows"])
    assert sum(r["coverage"] == "test_call_observed" for r in data["rows"]) == 1


def test_cap_pairwise_and_missing(project_factory, cli_runner, monkeypatch):
    project = project_factory({"flags.py": "def flags(a: bool, b: bool, c: bool):\n    return a\n"})
    monkeypatch.chdir(project)
    capped = json.loads(invoke_cli(cli_runner, ["case-table", "flags", "--max-rows", "2"], json_mode=True).stdout)
    assert len(capped["rows"]) == 2
    assert capped["coverage"]["truncated"]
    pairwise = json.loads(invoke_cli(cli_runner, ["case-table", "flags", "--pairwise"], json_mode=True).stdout)
    assert len(pairwise["rows"]) < 8
    assert pairwise["coverage"]["pairwise_complete"]
    for left, right in [(0, 1), (0, 2), (1, 2)]:
        names = ["a", "b", "c"]
        assert {(r["inputs"][names[left]], r["inputs"][names[right]]) for r in pairwise["rows"]} == {
            (False, False),
            (False, True),
            (True, False),
            (True, True),
        }
    missing = json.loads(invoke_cli(cli_runner, ["case-table", "absent"], json_mode=True).stdout)
    assert missing["summary"]["status"] == "symbol_not_found"


def test_unknown_and_unsupported(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {
            "sample.py": "def sample(value):\n    if external(value):\n        return 1\n    return 2\n",
            "sample.go": "package sample\nfunc Other(x int) int { return x }\n",
        }
    )
    monkeypatch.chdir(project)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "sample"], json_mode=True).stdout)
    assert data["rows"][0]["outcome"]["kind"] == "unknown"
    unsupported = json.loads(invoke_cli(cli_runner, ["case-table", "Other"], json_mode=True).stdout)
    assert unsupported["summary"]["status"] == "unsupported_language"


def test_mcp_dispatch(monkeypatch):
    from roam import mcp_server

    calls = []
    monkeypatch.setattr(mcp_server, "_run_roam", lambda args, root: calls.append((args, root)) or {"ok": True})
    tool = mcp_server.case_table_tool
    while hasattr(tool, "__wrapped__"):
        tool = tool.__wrapped__
    tool(symbol="classify", max_rows=12, pairwise=True, call_sites=True)
    assert calls == [(["case-table", "classify", "--max-rows", "12", "--pairwise", "--call-sites"], ".")]


def test_switch_and_undefined(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {
            "decide.js": """export function decide(code, missing) {
  if (missing === undefined) { return "missing"; }
  switch (code) {
    case 0: return "ok";
    case 1: throw new Error("error");
    default: return "other";
  }
}
"""
        }
    )
    monkeypatch.chdir(project)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "decide"], json_mode=True).stdout)
    assert data["dimensions"][0]["values"][:2] == [0, 1]
    assert {"kind": "undefined"} in data["dimensions"][1]["values"]
    assert any(r["outcome"].get("value") == "missing" for r in data["rows"])
    # Symbolic remainder stays unknown.
    assert any(r["outcome"]["kind"] == "unknown" for r in data["rows"])


def test_nested_flags_and_nonexecution(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {
            "flags.py": """def flags(a, b):
    if a and not b:
        return dangerous()
    return 0
"""
        }
    )
    monkeypatch.chdir(project)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "flags"], json_mode=True).stdout)
    assert data["coverage"]["total_rows"] == 4
    assert all(not d["exhaustive"] for d in data["dimensions"])
    selected = next(r for r in data["rows"] if r["inputs"] == {"a": True, "b": False})
    assert selected["outcome"]["kind"] == "return"
    assert selected["outcome"]["value"] == {"kind": "unknown"}


def test_truthiness_respects_string_inputs_and_nullable_signature(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {
            "formatting.py": (
                "def _display_sig(sig: str | None, max_len: int = 60):\n    if not sig: return ''\n    return sig\n"
            ),
            "formatting.ts": (
                "export function display(sig: string | null) {\n  if (!sig) return '';\n  return sig;\n}\n"
            ),
        }
    )
    monkeypatch.chdir(project)
    for symbol in ("formatting.py:_display_sig", "formatting.ts:display"):
        data = json.loads(invoke_cli(cli_runner, ["case-table", symbol], json_mode=True).stdout)
        first = data["dimensions"][0]
        assert first["exhaustive"] is False
        assert None in first["values"] and "" in first["values"]
        assert any(isinstance(v, str) and v for v in first["values"])
        assert {"kind": "other"} in first["values"]
        assert not any(isinstance(v, bool) for v in first["values"])
        for row in data["rows"]:
            value = row["inputs"]["sig"]
            if isinstance(value, dict):
                assert row["outcome"]["kind"] == "unknown"
            else:
                assert row["outcome"]["value"] == (value or "")


@pytest.mark.parametrize(
    ("language", "source", "expected", "closed"),
    [
        ("python", "def f(x: bool): return not x", [False, True], True),
        ("python", "def f(x: str): return not x", ["", "x"], False),
        ("python", "def f(x: Optional[str]): return not x", ["", "x", None], False),
        ("python", "def f(x='ready'): return bool(x)", ["", "ready"], False),
        ("python", "def f(x=True): return not x", [False, True], False),
        ("python", "def f(x: Literal['on', 'off']): return bool(x)", ["on", "off"], True),
        ("typescript", "function f(x: boolean) { return !x; }", [False, True], True),
        ("typescript", "function f(x: string) { return !x; }", ["", "x"], False),
        ("javascript", "function f(x = 'ready') { return !x; }", ["", "ready"], False),
        ("javascript", "function f(x) { return !x; }", [False, True], False),
    ],
)
def test_truthiness_examples_are_not_type_declarations(language, source, expected, closed):
    from roam.commands.case_table_analysis import dimensions, js_model, python_model

    model = python_model(source, 1) if language == "python" else js_model(source, 1, language)
    (dim,) = dimensions(model)
    assert dim["exhaustive"] is closed
    assert [v for v in dim["values"] if not isinstance(v, dict)] == expected


def test_return_boolean_dimensions_and_match(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {
            "decision.py": """def gate(enabled: bool, findings, incomplete: bool):
    if not enabled:
        return False
    return bool(findings) or bool(incomplete)
def classify(code):
    match code:
        case 0:
            return "ok"
        case None:
            raise ValueError("missing")
        case _:
            return "other"
"""
        }
    )
    monkeypatch.chdir(project)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "gate"], json_mode=True).stdout)
    assert data["coverage"]["total_rows"] == 8
    for row in data["rows"]:
        v = row["inputs"]
        assert row["outcome"]["value"] == (v["enabled"] and (v["findings"] or v["incomplete"]))
    assert data["agent_contract"]["next_commands"] == ["roam test-map gate", "roam context gate"]
    matched = json.loads(invoke_cli(cli_runner, ["case-table", "classify"], json_mode=True).stdout)
    assert matched["dimensions"][0]["values"] == [0, None, {"kind": "other"}]
    assert matched["rows"][0]["outcome"]["value"] == "ok"
    assert matched["rows"][1]["outcome"]["kind"] == "raise"


def test_text_and_degraded_source(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {"classify.py": "def classify(flag: bool):\n    if flag:\n        return 1\n    return 0\n"}
    )
    monkeypatch.chdir(project)
    result = invoke_cli(cli_runner, ["case-table", "classify"])
    assert result.exit_code == 0
    assert result.stdout.startswith("VERDICT: classify: 2 proposed cases;")
    assert "[NO TEST OBSERVED]" in result.stdout
    assert "Next: Run roam test-map classify" in result.stdout
    fuzzy = json.loads(invoke_cli(cli_runner, ["case-table", "classif"], json_mode=True).stdout)
    assert fuzzy["summary"]["partial_success"]
    assert fuzzy["summary"]["resolution"] == "fuzzy"
    (project / "classify.py").unlink()
    missing = json.loads(invoke_cli(cli_runner, ["case-table", "classify"], json_mode=True).stdout)
    assert missing["summary"]["status"] == "source_unavailable"
    assert missing["summary"]["partial_success"]


def test_pairwise_cap(project_factory, cli_runner, monkeypatch):
    project = project_factory({"flags.py": "def flags(a: bool, b: bool, c: bool):\n    return a\n"})
    monkeypatch.chdir(project)
    data = json.loads(
        invoke_cli(cli_runner, ["case-table", "flags", "--pairwise", "--max-rows", "1"], json_mode=True).stdout
    )
    assert data["coverage"]["pairwise_complete"] is False
    assert data["coverage"]["truncated"]
    assert len(data["rows"]) == 1


def test_mcp_real_command(project_factory, monkeypatch):
    from roam import mcp_server

    project = project_factory({"flags.py": "def flags(a: bool):\n    return a\n"})
    monkeypatch.chdir(project)
    tool = mcp_server.case_table_tool
    while hasattr(tool, "__wrapped__"):
        tool = tool.__wrapped__
    data = tool(symbol="flags", root=str(project))
    assert data["command"] == "case-table"
    assert data["coverage"]["total_rows"] == 2


def test_decorated_classifier(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {
            "classify.py": """def identity(fn):
    return fn
@identity
def classify(flag: bool):
    if flag:
        return 1
    return 0
""",
            "test_classify.py": """from classify import classify
def test_true():
    assert classify(True) == 1
""",
        }
    )
    monkeypatch.chdir(project)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "classify"], json_mode=True).stdout)
    assert data["coverage"]["total_rows"] == 2
    assert data["coverage"]["test_call_observed"] == 1
    assert data["summary"]["partial_success"] is False


def test_arrow_classifier(project_factory, cli_runner, monkeypatch):
    project = project_factory({"classify.ts": "export const classify = (enabled: boolean) => !enabled;\n"})
    monkeypatch.chdir(project)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "classify"], json_mode=True).stdout)
    assert data["coverage"]["total_rows"] == 2
    assert [r["outcome"]["value"] for r in data["rows"]] == [True, False]


def test_single_dimension_pairwise_cap(project_factory, cli_runner, monkeypatch):
    project = project_factory({"flags.py": "def flags(a: bool):\n    return a\n"})
    monkeypatch.chdir(project)
    data = json.loads(
        invoke_cli(cli_runner, ["case-table", "flags", "--pairwise", "--max-rows", "1"], json_mode=True).stdout
    )
    assert data["coverage"]["truncated"]
    assert data["coverage"]["total_rows"] == 2
    assert len(data["rows"]) == 1


def test_non_json_literals_stay_unknown(project_factory, cli_runner, monkeypatch):
    project = project_factory({"sample.py": "def sample(value=b'x'):\n    return value\n"})
    monkeypatch.chdir(project)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "sample"], json_mode=True).stdout)
    assert data["dimensions"][0]["values"] == [{"kind": "unknown"}]
    assert invoke_cli(cli_runner, ["case-table", "sample"]).exit_code == 0


def test_negative_exit_code_dimensions(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {
            "code.py": "def classify_py(code):\n    if code == -1:\n        return 'failed'\n    return 'ok'\n",
            "code.js": "export function classify_js(code) { if (code === -1) { return 'failed'; } return 'ok'; }\n"
            "export function classify_numeric(code = 0.0) { if (code === 0) { return 'ok'; } return 'other'; }\n",
        }
    )
    monkeypatch.chdir(project)
    for symbol in ("classify_py", "classify_js"):
        data = json.loads(invoke_cli(cli_runner, ["case-table", symbol], json_mode=True).stdout)
        assert -1 in data["dimensions"][0]["values"]
        row = next(r for r in data["rows"] if r["inputs"]["code"] == -1)
        assert row["outcome"]["value"] == "failed"


def test_javascript_numeric_equality(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {"code.js": "export function classify(code = 0.0) { if (code === 0) { return 'ok'; } return 'other'; }\n"}
    )
    monkeypatch.chdir(project)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "classify"], json_mode=True).stdout)
    rows = [r for r in data["rows"] if r["inputs"]["code"] == 0]
    assert rows
    assert all(r["outcome"]["value"] == "ok" for r in rows)


def test_coverage_preserves_receiver_identity(project_factory, cli_runner, monkeypatch):
    project = project_factory(
        {
            "classify.py": """def classify(flag: bool):
    return flag
class Other:
    def classify(self, flag):
        return 42
""",
            "test_classify.py": """from classify import classify, Other
def test_true():
    assert classify(True)
    other = Other()
    assert other.classify(False) == 42
""",
        }
    )
    monkeypatch.chdir(project)
    data = json.loads(invoke_cli(cli_runner, ["case-table", "classify"], json_mode=True).stdout)
    assert data["coverage"]["test_call_observed"] == 1
    uncovered = next(r for r in data["rows"] if r["inputs"]["flag"] is False)
    assert uncovered["coverage"] == "no_test_observed"


@pytest.mark.parametrize("extension", ["ts", "js"])
def test_module_edge_recovers_only_direct_calls_to_same_test_helper(
    project_factory, cli_runner, monkeypatch, extension
):
    path = f"tests/records.test.{extension}"
    source = """function row(id, value) { return value }
describe("one", () => {
  it("first", () => {
    row("A", true)
    { const row = () => {}; row("hidden", true) }
  })
})
describe("two", () => {
  test("second", () => {
    row("B", false)
    later(() => row("deferred", true))
    other.row("receiver", true)
  })
  it("shadow", (row) => row("shadow", false))
  it("local", () => { const row = () => {}; row("local", true) })
  later(() => row("other", false))
})
"""
    monkeypatch.chdir(project_factory({path: source}))
    args = ["case-table", f"{path}:row", "--call-sites"]
    data = json.loads(invoke_cli(cli_runner, args, json_mode=True).stdout)
    assert [(r["line"], r["inputs"]) for r in data["rows"]] == [
        (4, {"id": "A", "value": True}),
        (10, {"id": "B", "value": False}),
    ]
    assert data["coverage"]["test_call_observed"] == 2
    capped = json.loads(invoke_cli(cli_runner, [*args, "--max-rows", "1"], json_mode=True).stdout)
    assert capped["coverage"]["total_rows"] == 2
    assert capped["coverage"]["truncated"]
    assert capped["summary"]["partial_success"]
    assert capped["rows"] == data["rows"][:1]
