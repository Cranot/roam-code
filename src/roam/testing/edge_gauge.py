"""Precision/recall gauge for resolved edges against a ground-truth fixture.

The fixture is a small project whose dependency facts are known by
construction (``tests/fixtures/edge_gauge``): ``project/`` holds the code and
``ground_truth.json`` lists every file-import edge, every in-repo call edge,
the consumers ``roam uses`` should report and the direct tests ``roam
test-map`` should report. The gauge indexes a throw-away copy of the project,
reads the edges back out of the index and runs the real ``uses`` /
``test-map`` commands, then scores each edge kind separately.

Precision answers "how many reported edges are real" and recall answers "how
many real edges were reported". A resolver that binds a call to an arbitrary
same-named symbol loses precision; one that drops calls it cannot bind loses
recall. The gauge reports both so neither can be traded away silently.

Usage::

    python -m roam.testing.edge_gauge [FIXTURE_DIR] [--json]
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

EDGE_KINDS = ("file_imports", "calls", "uses", "test_map_direct")


def default_fixture_dir() -> Path:
    """Return the in-repository fixture (source checkouts only)."""
    return Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "edge_gauge"


def _score(predicted: set, truth: set) -> dict:
    tp = len(predicted & truth)
    fp = len(predicted - truth)
    fn = len(truth - predicted)
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    return {
        "precision": round(precision, 3),
        "recall": round(recall, 3),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "false_positives": sorted(map(str, predicted - truth)),
        "false_negatives": sorted(map(str, truth - predicted)),
    }


def _git_init(path: Path) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "gauge", "GIT_AUTHOR_EMAIL": "gauge@example.invalid"}
    env.update(
        GIT_COMMITTER_NAME="gauge",
        GIT_COMMITTER_EMAIL="gauge@example.invalid",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_COUNT="0",
    )
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "fixture"]):
        subprocess.run(["git", *args], cwd=path, env=env, capture_output=True, check=True, timeout=60)


def _invoke(args: list[str], cwd: Path) -> tuple[str, int]:
    """Run one roam CLI command in-process from ``cwd``."""
    from click.testing import CliRunner

    from roam.cli import cli

    old_cwd = os.getcwd()
    try:
        os.chdir(cwd)
        result = CliRunner().invoke(
            cli,
            args,
            catch_exceptions=False,
            env={"ROAM_TELEMETRY_LOCAL": "0"},
        )
    finally:
        os.chdir(old_cwd)
    return (result.stdout if "--json" in args else result.output), result.exit_code


def _json_command(args: list[str], cwd: Path) -> dict:
    output, code = _invoke(["--json", *args], cwd)
    if code != 0:
        raise RuntimeError(f"roam {args[0]} failed on the gauge fixture: {output}")
    return json.loads(output)


def _predicted_file_imports(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    rows = conn.execute(
        "SELECT a.path, b.path FROM file_edges fe "
        "JOIN files a ON a.id = fe.source_file_id JOIN files b ON b.id = fe.target_file_id "
        "WHERE fe.kind = 'imports'"
    ).fetchall()
    return {(a, b) for a, b in rows}


def _predicted_calls(conn: sqlite3.Connection, source_prefixes: list[str]) -> set[tuple[str, str]]:
    from roam.db.edge_kinds import CALL_EDGE_KINDS

    placeholders = ", ".join("?" for _ in CALL_EDGE_KINDS)
    rows = conn.execute(
        "SELECT fs.path, s.qualified_name, ft.path, t.qualified_name FROM edges e "
        "JOIN symbols s ON s.id = e.source_id JOIN symbols t ON t.id = e.target_id "
        "JOIN files fs ON fs.id = s.file_id JOIN files ft ON ft.id = t.file_id "
        f"WHERE e.kind IN ({placeholders})",
        CALL_EDGE_KINDS,
    ).fetchall()
    return {
        (f"{sp}::{sq}", f"{tp}::{tq}")
        for sp, sq, tp, tq in rows
        if any(sp.startswith(prefix) for prefix in source_prefixes)
    }


def _uses_keys(payload: dict) -> set[str]:
    keys: set[str] = set()
    for group in (payload.get("consumers") or {}).values():
        for row in group:
            path = (row.get("location") or "").rsplit(":", 1)[0]
            if row.get("scope") == "test":
                keys.add(path)
            else:
                keys.add(f"{path}::{row.get('name')}")
    return keys


def _test_map_files(payload: dict) -> set[str]:
    return {row.get("file") for row in payload.get("direct_tests") or []}


def measure_indexed(project: Path, truth: dict) -> dict:
    """Score an already-indexed copy of the fixture project."""
    from roam.db.connection import get_db_path

    db_uri = get_db_path(project, create=False).resolve().as_uri()
    conn = sqlite3.connect(db_uri + "?mode=ro", uri=True)
    try:
        file_imports = _predicted_file_imports(conn)
        calls = _predicted_calls(conn, truth["call_edge_source_prefixes"])
    finally:
        conn.close()

    uses_pred: set[tuple[str, str]] = set()
    uses_truth: set[tuple[str, str]] = set()
    for name, expected in truth["uses"].items():
        uses_truth |= {(name, key) for key in expected}
        uses_pred |= {(name, key) for key in _uses_keys(_json_command(["uses", name, "--full"], project))}

    tm_pred: set[tuple[str, str]] = set()
    tm_truth: set[tuple[str, str]] = set()
    for name, expected in truth["test_map_direct"].items():
        tm_truth |= {(name, path) for path in expected}
        tm_pred |= {(name, path) for path in _test_map_files(_json_command(["test-map", name], project))}

    return {
        "file_imports": _score(file_imports, {tuple(pair) for pair in truth["file_imports"]}),
        "calls": _score(calls, {tuple(pair) for pair in truth["calls"]}),
        "uses": _score(uses_pred, uses_truth),
        "test_map_direct": _score(tm_pred, tm_truth),
    }


def measure(fixture_dir: Path | None = None, workdir: Path | None = None) -> dict:
    """Index a fresh copy of the fixture project and score every edge kind."""
    fixture_dir = Path(fixture_dir or default_fixture_dir())
    truth = json.loads((fixture_dir / "ground_truth.json").read_text(encoding="utf-8"))
    owned = workdir is None
    base = Path(workdir).resolve() if workdir is not None else Path(tempfile.mkdtemp(prefix="roam-edge-gauge-"))
    project = base / "project"
    try:
        shutil.copytree(fixture_dir / "project", project)
        _git_init(project)
        # Restoring the entire environment can drop inherited empty Git
        # configuration values from later Windows child processes.
        previous = os.environ.get("ROAM_DB_DIR")
        os.environ["ROAM_DB_DIR"] = str(base / "index")
        try:
            output, code = _invoke(["index"], project)
            if code != 0:
                raise RuntimeError(f"roam index failed on the gauge fixture:\n{output}")
            return measure_indexed(project, truth)
        finally:
            if previous is None:
                os.environ.pop("ROAM_DB_DIR", None)
            else:
                os.environ["ROAM_DB_DIR"] = previous
    finally:
        if owned:
            shutil.rmtree(base, ignore_errors=True)


def format_report(result: dict) -> str:
    lines = [f"{'edge kind':<17} {'precision':>9} {'recall':>7} {'tp':>4} {'fp':>4} {'fn':>4}"]
    for kind in EDGE_KINDS:
        row = result[kind]
        lines.append(
            f"{kind:<17} {row['precision']:>9.3f} {row['recall']:>7.3f} {row['tp']:>4} {row['fp']:>4} {row['fn']:>4}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    rest = [a for a in argv if a != "--json"]
    result = measure(Path(rest[0]) if rest else None)
    print(json.dumps(result, indent=2, sort_keys=True) if as_json else format_report(result))  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
