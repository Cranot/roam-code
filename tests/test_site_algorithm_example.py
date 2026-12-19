"""Execute the published algorithm example and its semantic counterexamples."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys

import pytest

from tests.conftest import invoke_cli
from tests.test_homepage_contract import SITE, HomepageParser, normalized

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


def _run_example(cli_runner, project, filename, source, commands):
    """Exercise the displayed Git and index steps, including the first commit."""
    (project / filename).write_text(source, encoding="utf-8")
    assert commands[:4] == [
        "git init --quiet",
        f"git add -- {filename}",
        f"git -c user.name=Example -c user.email=local-example commit --no-gpg-sign -qm Example -- {filename}",
        "roam --json index",
    ]
    assert len(commands) == 5
    for line in commands[:3]:
        subprocess.run(line.split(), cwd=project, check=True, capture_output=True, timeout=30)
    for line in commands[3:]:
        result = invoke_cli(cli_runner, line.split()[1:], cwd=project)
        assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_discount_example_matches_the_cli_and_every_displayed_case(tmp_path, cli_runner):
    page = HomepageParser((SITE / "compare.html").read_text(encoding="utf-8"))
    lab = next(node for node in page.root.find("section") if node.attrs.get("id") == "lookup-example")
    snippets = {node.attrs["id"]: next(node.find("code")).text() for node in lab.find("pre")}
    source = snippets["lookup-source"]
    lines = snippets["lookup-commands"].splitlines()
    assert lines[0] == "python discounts.py"
    assert lines[-1] == "roam --json algo --task nested-lookup --path discounts.py"
    # Execute both the assertions in the example and independent controls for the four UI choices.
    cases = {
        "single": ("SAVE", [10], 10),
        "duplicate": ("SAVE", [10, 25], 10),
        "reverse": ("SAVE", [25, 10], 25),
        "absent": ("NONE", [10, 25], 0),
    }
    controls = """
import json
for key, (code, values, expected) in json.loads(input()).items():
    orders = [{"code": code}]
    rates = [{"code": "SAVE", "percent": v} for v in values]
    original = discounts(orders, rates)
    candidate = indexed_discounts(orders, rates)
    last_value = {r["code"]: r["percent"] for r in rates}.get(code, 0)
    assert original == candidate == [expected]
    print(json.dumps([key, original[0], last_value, candidate[0]]))
"""
    run = subprocess.run(
        [sys.executable, "-I", "-B", "-c", source + "\n" + controls],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert run.returncode == 0, run.stderr
    displayed = {
        node.attrs["data-lookup"]: [normalized(value.text()) for value in node.find("dd")]
        for node in lab.find("div")
        if "data-lookup" in node.attrs
    }
    assert {node.attrs["value"] for node in lab.find("input")} == set(cases) == set(displayed)
    for line in run.stdout.splitlines():
        key, *values = json.loads(line)
        assert displayed[key] == [f"{value}%" for value in values]
    assert len(run.stdout.splitlines()) == len(cases)
    data = _run_example(cli_runner, tmp_path, "discounts.py", source, lines[1:])
    assert not data["summary"]["partial_success"] and data["summary"]["scoped_paths"] == ["discounts.py"]
    assert data["summary"]["truncated"] is False and data["summary"]["detectors_failed"] == 0
    (finding,) = data["findings"]
    selected = json.loads(snippets["lookup-finding"])
    assert set(selected) == {"symbol_name", "location", "task_id", "suggested_way", "confidence"}
    # The published sample was captured on 14.2.3. Scoring can change even
    # when the same function and alternative are identified.
    assert any(link.attrs.get("href") == "https://pypi.org/project/roam-code/14.2.3/" for link in lab.find("a"))
    assert selected.pop("confidence") == "low"
    assert finding["confidence"] in {"low", "medium"}
    assert selected == {key: finding[key] for key in selected}


def test_homepage_refund_reproduces_missing_credit_and_repair(tmp_path, cli_runner):
    homepage = HomepageParser((SITE / "index.html").read_text(encoding="utf-8"))
    demo = next(node for node in homepage.elements if node.attrs.get("id") == "compare-behavior")
    assert any(a.attrs.get("href") == "/docs/command-reference#refund-example" for a in demo.find("a"))
    guide = HomepageParser((SITE / "docs/command-reference.html").read_text(encoding="utf-8"))
    snippets = {
        node.attrs["id"]: next(node.find("code")).text()
        for node in guide.root.find("pre")
        if node.attrs.get("id", "").startswith("refund-example-")
    }
    source = snippets["refund-example-source"]
    commands = snippets["refund-example-commands"].splitlines()
    assert commands == [
        "git init --quiet",
        "git add -- shop.py",
        "git -c user.name=Example -c user.email=local-example commit --no-gpg-sign -qm Example -- shop.py",
        "roam index",
        "python shop.py",
        "roam --json --budget 0 case-table shop.py:rewrite --cases ../refunds.json",
    ]
    shop = tmp_path / "shop"
    shop.mkdir()
    script = shop / "shop.py"
    script.write_text(source, encoding="utf-8")
    for line in commands[:3]:
        subprocess.run(line.split(), cwd=shop, check=True, capture_output=True, timeout=30)

    def capture(filename):
        index = invoke_cli(cli_runner, commands[3].split()[1:], cwd=shop)
        assert index.exit_code == 0, index.output
        subprocess.run([sys.executable, "-I", "-B", "shop.py"], cwd=shop, check=True, timeout=20)
        line = commands[-1].replace("refunds.json", filename)
        result = invoke_cli(cli_runner, line.split()[1:], cwd=shop)
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["summary"]["compared"] == 2 and data["summary"]["missing"] == 0
        assert data["summary"]["partial_success"] is False
        return data

    before = capture("refunds.json")
    rows = {row["id"]: row for row in before["rows"]}
    assert before["summary"]["differences"] == 1
    assert rows["card-only"]["comparison"] == "equal"
    split = rows["split-payment"]
    assert split["reference"] == {"charge": 9000, "refund": 9000, "restored_credit": 1000}
    assert split["observed"] == {"charge": 9000, "refund": 9000, "restored_credit": 0}
    fixed = source.replace('"restored_credit": 0', '"restored_credit": credit')
    script.write_text(fixed.replace("../refunds.json", "../repaired.json"), encoding="utf-8")
    after = capture("repaired.json")
    assert after["summary"]["differences"] == 0 and after["summary"]["equal"] == 2
    assert after["sha256"] != before["sha256"]


def test_checkout_example_finds_lost_credit_and_rechecks_the_repair(tmp_path, cli_runner):
    page = HomepageParser((SITE / "docs/command-reference.html").read_text(encoding="utf-8"))
    lab = next(section for section in page.root.find("section") if section.attrs.get("id") == "compare-behavior")
    snippets = {node.attrs["id"]: next(node.find("code")).text() for node in lab.find("pre") if "id" in node.attrs}
    source = snippets["cart-example-source"]
    commands = snippets["cart-example-commands"].splitlines()
    assert commands == [
        "git init --quiet",
        "git add -- cart.py",
        "git -c user.name=Example -c user.email=local-example commit --no-gpg-sign -qm Example -- cart.py",
        "roam index",
        "python cart.py",
        "roam --json case-table cart.py:checkout --cases ../cart-cases.json",
    ]
    fixed = "roam --json case-table cart.py:checkout --cases ../fixed.json"
    views = ["roam --json algo --cases ../fixed.json", "roam --json fingerprint --cases ../fixed.json --counts-only"]
    assert [next(n.find("code")).text() for n in lab.find("pre") if "id" not in n.attrs] == [fixed, "\n".join(views)]

    shop = tmp_path / "shop"
    shop.mkdir()
    script = shop / "cart.py"
    script.write_text(source, encoding="utf-8")
    for line in commands[:3]:
        subprocess.run(line.split(), cwd=shop, check=True, capture_output=True, timeout=30)

    def collect():
        result = invoke_cli(cli_runner, commands[3].split()[1:], cwd=shop)
        assert result.exit_code == 0, result.output
        subprocess.run([sys.executable, "-I", "-B", "cart.py"], cwd=shop, check=True, timeout=20)

    def report(line):
        result = invoke_cli(cli_runner, line.split()[1:], cwd=shop)
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    collect()
    initial = report(commands[-1])
    assert initial["summary"]["differences"] == 1
    assert initial["rows"][0]["id"] == "restored-save"
    assert initial["followup_report"]["next"]["kind"] == "observe"
    assert initial["followup_report"]["field_review"]["add"] == ["credit"]

    def widen(text):
        return text.replace('"checks": ["total"]', '"checks": ["total", "credit"]').replace(
            ', "consider": ["credit"]', ""
        )

    cases = tmp_path / "cart-cases.json"
    cases.write_text(widen(cases.read_text(encoding="utf-8")), encoding="utf-8")
    plan = report(commands[-1])["followup_report"]
    assert plan["next"]["kind"] == "inspect"
    assert plan["next"]["ids"] == ["new-save", "restored-save"]
    assert plan["selected_actions"] == ["save", "view"]

    repaired = widen(source).replace('kept = 0 if action == "save" else credit', "kept = credit")
    script.write_text(repaired.replace("../cart-cases.json", "../fixed.json"), encoding="utf-8")
    collect()
    for line in [fixed, *views]:
        summary = report(line)["summary"]
        assert summary["compared"] == summary["equal"] == 4
        assert summary["differences"] == summary["missing"] == 0
        assert summary["partial_success"] is False


def _example():
    page = HomepageParser((SITE / "docs/command-reference.html").read_text(encoding="utf-8"))
    section = next(node for node in page.root.find("section") if node.attrs.get("id") == "algorithm-choices")
    sources = [node for node in section.find("pre") if node.attrs.get("id") == "algorithm-example-source"]
    assert len(sources) == 1, "Publish a reproducible source fixture beside the algorithm guidance"
    return section, next(sources[0].find("code")).text()


def test_published_algorithm_fixture_produces_the_selected_finding(tmp_path, cli_runner):
    section, source = _example()
    commands = next(node for node in section.find("pre") if node.attrs.get("id") == "algorithm-example-commands")
    lines = next(commands.find("code")).text().splitlines()
    assert lines[-1] == "roam --json algo --task loop-lookup --path lookup.js"
    payload = _run_example(cli_runner, tmp_path, "lookup.js", source, lines)
    summary = payload["summary"]
    assert summary["partial_success"] is False
    assert summary["detectors_failed"] == 0
    assert summary["truncated"] is False
    assert summary["scope_file_count"] == 1 and summary["scoped_paths"] == ["lookup.js"]
    assert [item["symbol_name"] for item in payload["findings"]] == ["countAllowed"], (
        "Retain the repeated-membership finding without advising Set for positions or an existing Set"
    )
    excerpt = next(node for node in section.find("pre") if node.attrs.get("id") == "algorithm-example-finding")
    selected = json.loads(next(excerpt.find("code")).text())
    assert selected == {key: payload["findings"][0][key] for key in selected}
    assert {"symbol_name", "task_id", "suggested_way", "confidence", "location"} <= selected.keys()
    text = normalized(section.text())
    assert "synthetic fixture" in text and "selected fields" in text
    assert "No speedup was measured" in text


def test_published_algorithm_alternative_preserves_strings_but_not_every_semantic_contract():
    _, source = _example()
    node = shutil.which("node")
    if not node:
        pytest.skip("The JavaScript semantic controls require Node.js")
    checks = r"""
const assert = require('node:assert/strict');
for (const [values, allowed, expected] of [
  [[], [], 0],
  [['guest'], [], 0],
  [['admin', 'guest', 'admin'], ['admin', 'admin'], 2],
  [['Admin', 'admin'], ['admin'], 1],
]) {
  const before = JSON.stringify([values, allowed]);
  assert.equal(countAllowed(values, allowed), expected);
  assert.equal(countAllowedWithSet(values, allowed), expected);
  assert.equal(JSON.stringify([values, allowed]), before);
}
assert.deepEqual(findPositions(['admin', 'guest', 'admin'], ['guest', 'admin', 'admin']), [1, 0, 1]);
assert.deepEqual(findPositions(['missing'], ['admin']), [-1]);
assert.equal(countAllowed([NaN], [NaN]), 0);
assert.equal(countAllowedWithSet([NaN], [NaN]), 1);
console.log('PASS: 4 string cases; inputs preserved; first positions and missing sentinel preserved; NaN refutes blanket replacement');
"""
    # Intentionally execute the published JavaScript in a real JS engine.
    # The fixed source/controls use no network, clock, random values or disk I/O;
    # a mock would not catch indexOf/Set semantic differences. Bound execution.
    run = subprocess.run([node, "-e", source + "\n" + checks], capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stdout + run.stderr
