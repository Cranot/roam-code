"""Tests for `roam why-slow` — runtime hotspot finder."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from click.testing import CliRunner

from roam.cli import cli


def _make_repo(tmp: Path):
    """Initialize a tiny git repo + run `roam init` so why-slow has an index."""
    (tmp / "app.py").write_text(
        "def slow_fn():\n    pass\n\ndef fast_fn():\n    pass\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "."], cwd=tmp, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "init", "-q"],
        cwd=tmp,
        check=True,
    )
    # Run roam init so .roam/index.sqlite exists
    runner = CliRunner()
    cwd = os.getcwd()
    os.chdir(tmp)
    try:
        result = runner.invoke(cli, ["init"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
    finally:
        os.chdir(cwd)


def _seed_runtime_stats(tmp: Path, rows: list[dict]):
    """Manually seed runtime_stats so we don't need a real trace ingest."""
    from roam.db.connection import open_db

    cwd = os.getcwd()
    os.chdir(tmp)
    try:
        with open_db() as conn:
            for r in rows:
                conn.execute(
                    """INSERT INTO runtime_stats
                       (symbol_name, file_path, call_count, p50_latency_ms,
                        p99_latency_ms, error_rate, trace_source)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        r["name"],
                        r.get("file_path", "app.py"),
                        r["call_count"],
                        r.get("p50_ms", 1.0),
                        r.get("p99_ms", 10.0),
                        r.get("error_rate", 0.0),
                        r.get("source", "test"),
                    ),
                )
            conn.commit()
    finally:
        os.chdir(cwd)


def _runtime_json(project, *args):
    from tests.conftest import invoke_cli, parse_json_output

    return parse_json_output(
        invoke_cli(CliRunner(), list(args), cwd=project, json_mode=True), args[-1] if args[0] == "--detail" else args[0]
    )


def test_trace_binding_survives_ranking_and_filtering(project_factory, tmp_path):
    source = "def score(s: str):\n    return s.split(':')[0]\n"
    project = project_factory({"left.py": source, "right.py": source})
    trace = tmp_path / "observations.json"
    records = [
        {"function": "score", "file": "left.py", "call_count": 8000, "p99_ms": 411},
        {"function": "score", "file": "right.py", "call_count": 1, "p99_ms": 10000},
    ]
    for rows in (records, records[::-1]):
        trace.write_text(json.dumps(rows), encoding="utf-8")
        ingested = _runtime_json(project, "ingest-trace", "--generic", str(trace))
        assert not ingested["summary"]["partial_success"]
        assert len({r["symbol_id"] for r in ingested["spans"]}) == 2
        assert {r["resolution"] for r in ingested["spans"]} == {"file"}
        page = _runtime_json(project, "why-slow", "--top", "1", "--min-calls", "100")
        assert [r["file_path"] for r in page["hotspots"]] == ["left.py"]
        algo = _runtime_json(project, "algo", "--task", "avoid-materialization")
        assert [f["location"] for f in algo["findings"]] == ["left.py:2", "right.py:2"]
        assert [f["evidence"]["runtime"]["call_count"] for f in algo["findings"]] == [8000, 1]
        assert all(f["review_only"] and f["confidence"] != "high" for f in algo["findings"])

    trace.write_text(
        json.dumps(
            [
                {"function": "score", "call_count": 90000},
                {"function": "score", "file": "missing.py", "call_count": 30000},
            ]
        ),
        encoding="utf-8",
    )
    ingested = _runtime_json(project, "ingest-trace", "--generic", str(trace))
    assert ingested["summary"]["partial_success"] and ingested["summary"]["unmatched"] == 2
    assert {r["resolution"] for r in ingested["spans"]} == {"ambiguous", "path_mismatch"}
    result = _runtime_json(project, "--detail", "hotspots")
    assert result["summary"]["partial_success"] and result["summary"]["unmatched_observations"] == 2
    assert {row["file"] for row in result["hotspots"]} == {"left.py", "right.py"}
    assert len(result["hotspots"]) == 2
    assert sum(not row["indexed"] for row in _runtime_json(project, "why-slow")["hotspots"]) == 2


def test_min_calls_before_page_and_zero_latency(project_factory, tmp_path):
    project = project_factory({"app.py": "def once(): pass\ndef busy(): pass\ndef instant(): pass\n"})
    trace = tmp_path / "rows.json"
    trace.write_text(
        json.dumps(
            [
                {"function": "once", "call_count": 1, "p99_ms": 10000},
                {"function": "busy", "call_count": 500, "p99_ms": 10},
                {"function": "instant", "call_count": 1000, "p99_ms": 0},
            ]
        ),
        encoding="utf-8",
    )
    _runtime_json(project, "ingest-trace", "--generic", str(trace))
    page = _runtime_json(project, "why-slow", "--min-calls", "100", "--top", "1")
    assert [row["name"] for row in page["hotspots"]] == ["busy"]
    assert page["summary"]["eligible"] == 2 and page["summary"]["truncated"]
    rows = _runtime_json(project, "why-slow", "--min-calls", "100")["hotspots"]
    assert rows[-1]["name"] == "instant" and rows[-1]["score"] == 0


def test_different_sources_stay_separate_without_creating_a_synthetic_peak(project_factory):
    from roam.db.connection import open_db

    project = project_factory({"app.py": "def first(s: str):\n    return s.split(':')[0]\n"})
    for order in (1, -1):
        with open_db(readonly=False, project_root=project) as conn:
            sid = conn.execute("SELECT id FROM symbols WHERE name='first'").fetchone()[0]
            conn.execute("DELETE FROM runtime_stats")
            conn.executemany(
                "INSERT INTO runtime_stats (symbol_id, symbol_name, file_path, trace_source, call_count, p99_latency_ms) "
                "VALUES (?, 'first', 'app.py', ?, ?, ?)",
                [(sid, "generic", 6000, 3), (sid, "otel", 1, 1000)][::order],
            )
            conn.commit()
        algo = _runtime_json(project, "algo", "--task", "avoid-materialization")
        (hit,) = algo["findings"]
        detail = hit["evidence"]["runtime"]
        assert (detail["call_count"], detail["p99_latency_ms"]) == (6000, 3)
        assert detail["trace_source"] == "generic" and detail["observation_count"] == 2
        (hot,) = _runtime_json(project, "--detail", "hotspots")["hotspots"]
        assert hot["stats"]["runtime"]["trace_source"] == "generic"
        assert hot["stats"]["runtime"]["observation_count"] == 2
        all_rows = _runtime_json(project, "why-slow")["hotspots"]
        assert {row["source"] for row in all_rows} == {"generic", "otel"}


def test_wrong_format_and_empty_trace_are_distinguishable(project_factory, tmp_path):
    from tests.conftest import invoke_cli

    project = project_factory({"app.py": "def testable(): pass\n"})
    trace = tmp_path / "trace.json"
    for fmt, empty in [("--otel", {"resourceSpans": []}), ("--jaeger", {"data": []}), ("--zipkin", [])]:
        for payload, state in [({"wrong": []}, "wrong_format"), (empty, "empty_trace")]:
            trace.write_text(json.dumps(payload), encoding="utf-8")
            raw = invoke_cli(CliRunner(), ["ingest-trace", fmt, str(trace)], cwd=project, json_mode=True)
            assert raw.exit_code == (1 if state == "wrong_format" else 0)
            result = json.loads(raw.stdout)
            assert result["summary"]["partial_success"] and result["summary"]["state"] == state
            assert state.replace("_", " ") in result["summary"]["verdict"].lower()


def test_unassigned_only_disclosed_to_hotspots_consumers(project_factory, tmp_path):
    from tests.conftest import invoke_cli

    project = project_factory({"app.py": "def present(): pass\n"})
    trace = tmp_path / "trace.json"
    trace.write_text('[{"function":"absent","call_count":123}]', encoding="utf-8")
    _runtime_json(project, "ingest-trace", "--generic", str(trace))
    summary = _runtime_json(project, "hotspots")["summary"]
    assert summary["total"] == 0 and summary["partial_success"]
    assert summary["run_state"] == "DEGRADED"
    assert summary["unmatched_observations"] == 1
    raw = invoke_cli(CliRunner(), ["--sarif", "hotspots"], cwd=project)
    assert raw.exit_code == 0, raw.output
    run = json.loads(raw.stdout)["runs"][0]
    assert not run["results"]
    assert "hotspots_unmatched_observations:1" in json.dumps(run["invocations"])


def test_why_slow_no_data(tmp_path):
    _make_repo(tmp_path)
    runner = CliRunner()
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        result = runner.invoke(cli, ["why-slow"])
        assert result.exit_code == 0
        assert "NO RUNTIME DATA" in result.output
    finally:
        os.chdir(cwd)


def test_why_slow_no_data_json(tmp_path):
    _make_repo(tmp_path)
    runner = CliRunner()
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        result = runner.invoke(cli, ["--json", "why-slow"])
        assert result.exit_code == 0, result.output
        # Extract the JSON object from output (may have preamble noise)
        out = result.output
        start = out.find("{")
        assert start >= 0, f"No JSON in output: {out!r}"
        data = json.loads(out[start:])
        assert data["summary"]["verdict"] == "NO RUNTIME DATA"
        assert data["hotspots"] == []
    finally:
        os.chdir(cwd)


def test_why_slow_finds_hotspots(tmp_path):
    _make_repo(tmp_path)
    _seed_runtime_stats(
        tmp_path,
        [
            {"name": "slow_fn", "call_count": 1_000_000, "p99_ms": 250.0},
            {"name": "fast_fn", "call_count": 10, "p99_ms": 0.5},
            {"name": "medium_fn", "call_count": 5_000, "p99_ms": 25.0},
        ],
    )
    runner = CliRunner()
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        result = runner.invoke(cli, ["--json", "why-slow"])
        assert result.exit_code == 0, result.output
        out = result.output
        start = out.find("{")
        assert start >= 0, f"No JSON in output: {out!r}"
        data = json.loads(out[start:])
        assert "HOTSPOT" in data["summary"]["verdict"]
        names = [h["name"] for h in data["hotspots"]]
        assert "slow_fn" in names
        # slow_fn should rank first (highest call_count * latency)
        assert data["hotspots"][0]["name"] == "slow_fn"
    finally:
        os.chdir(cwd)


def test_why_slow_min_calls_filter(tmp_path):
    _make_repo(tmp_path)
    _seed_runtime_stats(
        tmp_path,
        [
            {"name": "slow_fn", "call_count": 1_000_000, "p99_ms": 250.0},
            {"name": "fast_fn", "call_count": 10, "p99_ms": 0.5},
        ],
    )
    runner = CliRunner()
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        result = runner.invoke(cli, ["--json", "why-slow", "--min-calls", "1000"])
        assert result.exit_code == 0
        out = result.output
        start = out.find("{")
        assert start >= 0
        data = json.loads(out[start:])
        names = [h["name"] for h in data["hotspots"]]
        assert "slow_fn" in names
        assert "fast_fn" not in names
    finally:
        os.chdir(cwd)


def test_why_slow_top_limit(tmp_path):
    _make_repo(tmp_path)
    _seed_runtime_stats(
        tmp_path,
        [{"name": f"fn_{i}", "call_count": 100 * (i + 1), "p99_ms": 5.0} for i in range(10)],
    )
    runner = CliRunner()
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        result = runner.invoke(cli, ["--json", "why-slow", "--top", "3"])
        assert result.exit_code == 0
        out = result.output
        start = out.find("{")
        assert start >= 0
        data = json.loads(out[start:])
        assert len(data["hotspots"]) == 3
    finally:
        os.chdir(cwd)
