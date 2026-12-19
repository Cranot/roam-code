"""Tests for state separation and directed cutover evidence, including independent oracles."""

from __future__ import annotations

import hashlib
import itertools
import json
import random

import pytest
from click.testing import CliRunner

from roam.cli import cli
from roam.commands.cmd_cutover import cutover_report
from roam.commands.cmd_states import parse_model, state_report


def _at(label):
    return {"build": label}


def _edge(a, b, phase="forward", status="pass"):
    return {"from": _at(a), "to": _at(b), "phase": phase, "status": status, "evidence": f"{a}-{b}"}


def _doc(labels="abc", edges=None):
    doc = {
        "schema": "roam-transition-v1",
        "axes": {"build": list(labels)},
        "checks": ["control", "identity"],
        "observations": [
            {"at": _at(v), "values": {"control": True, "identity": v}, "status": "pass", "evidence": v} for v in labels
        ],
    }
    if edges is not None:
        doc["cutover"] = {"start": _at(labels[0]), "goal": _at(labels[-1]), "transitions": edges}
    return doc


def _plan():
    return _doc(edges=[_edge("a", "b"), _edge("b", "c"), _edge("b", "a", "rollback"), _edge("c", "b", "rollback")])


def _call(tmp_path, doc, *args, exit_code=0):
    p = tmp_path / "model.json"
    p.write_text(json.dumps(doc) if isinstance(doc, dict) else doc, encoding="utf-8")
    result = CliRunner().invoke(cli, ["--budget", "0", "--json", *args, str(p)])
    assert result.exit_code == exit_code, (str(result.exception), result.output[:450])
    data = json.loads(result.output)
    assert data["_meta"]["cacheable"] is False
    if exit_code == 0:
        assert data["input_sha256"] == hashlib.sha256(p.read_bytes()).hexdigest()
    else:
        assert data["summary"]["partial_success"] and data["summary"]["status"] == "invalid"
    return data


def test_goal_return_is_ordered_and_requires_a_supported_route(tmp_path):
    doc = _plan()
    report = _call(tmp_path, doc, "cutover")
    assert report["goal_return_path"] == ["s2", "s1", "s0"]
    result = CliRunner().invoke(cli, ["cutover", str(tmp_path / "model.json")])
    assert result.exit_code == 0 and "From goal  s2 -> s1 -> s0" in result.output
    for status in ("unknown", "fail"):
        doc["cutover"]["transitions"][2]["status"] = status
        assert _call(tmp_path, doc, "cutover")["goal_return_path"] == []
    assert _call(tmp_path, _doc(edges=[]), "cutover")["goal_return_path"] == []


def test_single_selected_check(tmp_path):
    assert "1 check separates 3/3 pairs" in _call(tmp_path, _plan(), "states")["summary"]["verdict"]


def test_same_input_reused_with_changes_and_no_index(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    doc = _plan()
    states = _call(tmp_path, doc, "states", "--using", "control")
    assert states["selection"] == dict(using=["control"], separated=0, missed=3, add_checks=["identity"])
    assert states["selected_checks"] == ["identity"]
    assert states["witnesses"][0]["reason"] == "missed_by_selection"
    first = _call(tmp_path, doc, "cutover")
    assert first["summary"]["status"] == "supported"
    assert first["forward_path"] == ["s0", "s1", "s2"]
    assert [s["evidence"] for s in first["return_steps"]] == ["b-a", "c-b"]
    doc["cutover"]["transitions"][2]["status"] = "fail"
    second = _call(tmp_path, doc, "cutover")
    assert second["summary"]["status"] == "blocked"
    assert second["input_sha256"] != first["input_sha256"]
    assert second["issues"][0]["reason"] == "rollback_fail"
    assert not (tmp_path / ".roam/index.db").exists()
    for cmd in ("states", "cutover"):
        result = CliRunner().invoke(cli, [cmd, "model.json"])
        assert result.exit_code == 0 and result.output.startswith("VERDICT: ")
        assert "build=b" in result.output


def test_null_is_unknown_bool_is_distinct_from_integer_and_ties_are_explicit():
    doc = _doc("abcd")
    for row, value in zip(doc["observations"], [False, 0, False, None]):
        row["values"]["identity"] = value
    data = state_report(parse_model(doc))
    assert data["summary"]["separated_pairs"] == 2
    assert data["summary"]["unknown_pairs"] == 3
    assert data["summary"]["identical_pairs"] == 1
    assert data["summary"]["partial_success"]
    assert parse_model(doc).states["s3"]["status"] == "unknown"
    doc["observations"].pop()
    assert state_report(parse_model(doc)) == data


def test_axes_constraints_and_singleton():
    doc = _doc()
    doc["axes"]["cache"] = ["new", "old"]
    doc["exclude"] = [{"cache": "old"}, {"build": "b"}, {"build": "c"}]
    doc["observations"] = doc["observations"][:1]
    doc["observations"][0]["at"]["cache"] = "new"
    model = parse_model(doc)
    assert model.excluded == 5
    assert state_report(model)["selected_checks"] == []
    assert state_report(model)["summary"]["pairs"] == 0
    doc["observations"][0]["at"]["cache"] = "old"
    with pytest.raises(ValueError):
        parse_model(doc)


@pytest.mark.parametrize(
    "bad",
    [
        '{"schema": "roam-transition-v1", "schema":"roam-transition-v1"}',
        "{",
        "[" * 1100,
        pytest.param(" " * 1048577, id="oversize"),
        {"axes": {}},
        ["secret_raw_reading"],
    ],
)
def test_bad_files_are_structured(tmp_path, monkeypatch, bad):
    monkeypatch.chdir(tmp_path)
    data = _call(tmp_path, bad if not isinstance(bad, list) else json.dumps(bad), "states", exit_code=2)
    assert "secret_raw_reading" not in str(data)


@pytest.mark.parametrize(
    "case",
    [
        "evidence",
        "check",
        "unhashable",
        "status",
        "duplicate",
        "value",
        "edge",
        "unknown_axis",
        "axis_cap",
        "allowed_cap",
        "product_cap",
        "extra",
        "repeat",
        "missing_edge_evidence",
        "phase",
    ],
)
def test_reject_ambiguous_malformed_or_oversized_models(case):
    doc = _plan()
    obs = doc["observations"][0]
    edges = doc["cutover"]["transitions"]
    if case == "evidence":
        del obs["evidence"]
    elif case == "check":
        doc["checks"] *= 2
    elif case == "unhashable":
        obs["at"]["build"] = []
    elif case == "status":
        obs["status"] = "PASS"
    elif case == "duplicate":
        doc["observations"].append(obs)
    elif case == "value":
        obs["values"]["identity"] = 0.25
    elif case == "edge":
        edges.append(_edge("a", "b", "both"))
    elif case == "unknown_axis":
        edges[0]["to"] = _at("missing")
    elif case == "axis_cap":
        doc["axes"]["build"] = [str(i) for i in range(33)]
    elif case in ("allowed_cap", "product_cap"):
        doc["axes"] = {str(i): [str(v) for v in range(10)] for i in range(3 if case == "allowed_cap" else 4)}
    elif case == "extra":
        doc["excludes"] = []
    elif case == "repeat":
        edges[0]["to"] = _at("a")
    elif case == "missing_edge_evidence":
        del edges[1]["evidence"]
    else:
        edges[0]["phase"] = "reverse"
    with pytest.raises(ValueError):
        parse_model(doc)


def test_no_plan_unknown_check_and_omitted_rows(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    doc = _doc()
    _call(tmp_path, doc, "cutover", exit_code=2)
    _call(tmp_path, doc, "states", "--using", "missing", exit_code=2)
    doc["observations"] = []
    missing = _call(tmp_path, doc, "states")
    assert missing["summary"]["unknown_pairs"] == 3 and missing["selected_checks"] == []


def test_rollback_required_from_intermediate_and_goal_never_inferred():
    edges = [_edge("a", "b", "both"), _edge("b", "c"), _edge("c", "a", "rollback")]
    data = cutover_report(parse_model(_doc(edges=edges)))
    assert data["summary"]["status"] == "unknown"
    assert data["issues"] == [dict(reason="no_return_path", state="s1")]
    edges.append(_edge("b", "a", "rollback", "unknown"))
    assert cutover_report(parse_model(_doc(edges=edges)))["issues"][0]["reason"] == "rollback_unknown"
    assert cutover_report(parse_model(_doc(edges=[])))["summary"]["status"] == "unknown"


def test_reject_unverified_shortcut_and_require_rollback_only_vertices():
    edges = [
        _edge("a", "d", "forward", "unknown"),
        _edge("a", "b"),
        _edge("b", "d"),
        _edge("d", "b", "rollback"),
        _edge("b", "c", "rollback"),
        _edge("c", "a", "rollback"),
    ]
    doc = _doc("abcd", edges)
    data = cutover_report(parse_model(doc))
    assert data["forward_path"] == ["s0", "s1", "s3"]
    assert data["summary"]["status"] == "supported" and data["summary"]["partial_success"]
    doc["observations"][2]["values"].pop("identity")
    assert cutover_report(parse_model(doc))["summary"]["status"] == "unknown"
    doc["observations"][2]["status"] = "fail"
    assert cutover_report(parse_model(doc))["summary"]["status"] == "blocked"


def test_exact_check_selection_against_subsets():
    rng = random.Random(3781)
    for count in (1, 3, 6, 12):
        for _ in range(9):
            doc = _doc("abcdefgh")
            keys = doc["checks"] = [f"k{i:02}" for i in range(count)]
            for row in doc["observations"]:
                row["values"] = {k: rng.choice([True, False, None]) for k in keys}
            result = state_report(parse_model(doc), keys[:1])
            rows = [r["values"] for r in doc["observations"]]
            groups = [{k for k in keys if {a[k], b[k]} == {False, True}} for a, b in itertools.combinations(rows, 2)]
            for initial, actual in [(set(), result["selected_checks"]), ({keys[0]}, result["selection"]["add_checks"])]:
                best = next(
                    combo
                    for size in range(count + 1)
                    for combo in itertools.combinations(keys, size)
                    if all(not g or g.intersection(initial.union(combo)) for g in groups)
                )
                assert list(best) == actual


def test_supported_paths_against_simple_path_enumeration():
    rng = random.Random(372)
    nodes = "abcd"
    pairs = list(itertools.permutations(nodes, 2))
    for _ in range(120):
        edges = [
            _edge(a, b, phase, rng.choice(["pass", "pass", "pass", "unknown", "fail"]))
            for a, b in pairs
            for phase in ("forward", "rollback")
            if rng.random() < 0.5
        ]
        doc = _doc(nodes, edges)
        for obs in doc["observations"]:
            if rng.random() < 0.1:
                obs["status"] = "unknown"
        good = {obs["at"]["build"] for obs in doc["observations"] if obs["status"] == "pass"}

        def shortest(src, dst, phase, allowed):
            usable = {
                (e["from"]["build"], e["to"]["build"]) for e in edges if e["phase"] == phase and e["status"] == "pass"
            }
            for length in range(len(nodes) - 1):
                for mid in itertools.permutations(set(nodes) - {src, dst}, length):
                    path = [src, *mid, dst]
                    if set(path) <= allowed and set(zip(path, path[1:])) <= usable:
                        return len(path)
            return None

        reversible = {"a"} | {n for n in nodes[1:] if shortest(n, "a", "rollback", good)}
        expected = shortest("a", "d", "forward", good & reversible)
        result = cutover_report(parse_model(doc))
        assert (result["summary"]["status"] == "supported") == bool(expected)
        if expected:
            assert len(result["forward_path"]) == expected


def test_identical_readings_can_hide_opposing_outcomes():
    doc = _doc()
    for row, status in zip(doc["observations"], ["pass", "fail", "unknown"]):
        row["status"] = status
        row["values"]["identity"] = 2
    data = state_report(parse_model(doc), ["control"])
    assert data["summary"]["unknown_outcomes"] == 1
    assert data["summary"]["complete_states"] == 3
    assert data["summary"]["partial_success"]
    assert data["outcomes"]["opposing_pairs"] == data["outcomes"]["unseparated"] == 1
    assert data["outcomes"]["first_unseparated"] == ["s0", "s1"]
    assert data["outcomes"]["minimum_checks"] is None
    doc["observations"][1]["values"]["identity"] = 3
    data = state_report(parse_model(doc), ["control"])
    assert data["outcomes"]["minimum_checks"] == ["identity"]
    assert data["outcomes"]["missed_by_selection"] == 1
    assert data["outcomes"]["unseparated"] == 0


def test_surface_failed_shortcut_and_reused_evidence():
    doc = _plan()
    failed = _edge("a", "c", status="fail")
    doc["cutover"]["transitions"].append(failed)
    result = cutover_report(parse_model(doc))
    assert result["summary"]["status"] == "supported"
    assert result["summary"]["failed_steps"] == 1
    assert result["failed_examples"][0]["evidence"] == "a-c"
    failed.update(evidence="a-b", status="pass")
    result = cutover_report(parse_model(doc))
    assert result["summary"]["reused_step_ids"] == 1
    assert result["shared_evidence"] == ["a-b"]
    assert result["summary"]["partial_success"]
    assert "evidence" in result["summary"]["verdict"]


def test_mcp_no_index_passes_actual_path_and_refreshes_same_name(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    server = pytest.importorskip("roam.mcp_server")
    doc = _plan()
    p = tmp_path / "--sample.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    states = server.roam_states(path=p.name, using=["control"], root=str(tmp_path))
    assert states["selection"]["missed"] == 3
    assert server.roam_cutover(path=p.name, root=str(tmp_path))["summary"]["status"] == "supported"
    doc["cutover"]["transitions"].pop()
    p.write_text(json.dumps(doc), encoding="utf-8")
    assert server.roam_cutover(path=p.name, root=str(tmp_path))["summary"]["status"] == "unknown"
    assert not (tmp_path / ".roam/index.db").exists()


def test_checks_splitting_known_results_can_still_hide_an_unknown():
    doc = _doc()
    doc["checks"] = ["receipt", "selected"]
    for row, status, selected, receipt in zip(doc["observations"], ["pass", "fail", "unknown"], [1, 0, 1], [1, 1, 0]):
        row.update(status=status, values=dict(selected=selected, receipt=receipt))
    report = state_report(parse_model(doc))
    assert report["outcomes"]["minimum_checks"] == ["selected"]
    assert report["pass_boundary"]["minimum_checks"] == ["receipt", "selected"]
    assert report["pass_boundary"]["unknown_pairs_hidden_by_outcome_checks"] == 1
    assert report["pass_boundary"]["first_hidden"] == ["s0", "s2"]
    doc["observations"][-1]["values"]["receipt"] = None
    report = state_report(parse_model(doc))
    assert report["pass_boundary"]["minimum_checks"] is None
    assert report["pass_boundary"]["unseparated"] == 1
    assert report["summary"]["partial_success"]


def test_sixteen_independent_checks_are_all_necessary():
    doc = _doc("abcdefghijklmnopq")
    keys = doc["checks"] = [f"k{i:02}" for i in range(16)]
    for i, obs in enumerate(doc["observations"]):
        obs["values"] = {key: (i == j) for j, key in enumerate(keys)}
    result = state_report(parse_model(doc), keys[:-1])
    assert result["selected_checks"] == keys
    assert result["selection"]["add_checks"] == [keys[-1]]
    assert result["summary"]["separated_pairs"] == 136
