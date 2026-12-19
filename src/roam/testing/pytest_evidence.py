"""Bounded pytest execution reports, not stdout-based success inference."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

_REPORT_LIMIT = 16 * 1024 * 1024
_PROCESS_OUTPUT_LIMIT = 8 * 1024 * 1024
_OUTCOMES = ("tests", "failures", "errors", "skipped")


def read_pytest_report(path: Path, *, suites_out: list[ET.Element] | None = None) -> dict:
    """Check pytest's counters against testcase records before reporting passes.

    The report is evidence from the selected test process, not authentication
    of that process or proof of test quality/coverage. Empty collect/setup-only
    sessions, unavailable reports and inconsistent counters cannot imply a pass.
    """
    try:
        if not path.is_file():
            return {"state": "report_unavailable"}
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return {"state": "report_unavailable"}
            data = stream.read(_REPORT_LIMIT + 1)
        if len(data) > _REPORT_LIMIT:
            return {"state": "report_too_large"}
        text = data.decode("utf-8")
        if "<!DOCTYPE" in text or "<!ENTITY" in text:
            return {"state": "report_invalid"}
        root = ET.fromstring(text)
        suites = [root] if root.tag == "testsuite" else list(root)
        if root.tag not in {"testsuite", "testsuites"} or not suites:
            return {"state": "report_invalid"}
        totals = dict.fromkeys((*_OUTCOMES, "passed"), 0)
        for suite in suites:
            if suite.tag != "testsuite":
                return {"state": "report_invalid"}
            counts = {}
            for key in _OUTCOMES:
                value = suite.get(key, "")
                if not re.fullmatch(r"[0-9]{1,9}", value):
                    return {"state": "report_invalid"}
                counts[key] = int(value)
            cases = suite.findall("testcase")
            actual = {"failures": 0, "errors": 0, "skipped": 0, "passed": 0}
            for case in cases:
                outcomes = [child.tag for child in case if child.tag in {"failure", "error", "skipped"}]
                if len(outcomes) > 1:
                    return {"state": "report_invalid"}
                key = {"failure": "failures", "error": "errors", "skipped": "skipped"}.get(
                    outcomes[0] if outcomes else "", "passed"
                )
                actual[key] += 1
            if counts["tests"] != len(cases) or any(counts[key] != actual[key] for key in _OUTCOMES[1:]):
                return {"state": "report_invalid"}
            for key, value in counts.items():
                totals[key] += value
            totals["passed"] += actual["passed"]
        if suites_out is not None:
            # Only expose suites from the same read whose counters reconciled.
            suites_out.extend(suites)
        return {
            "state": "reported",
            **totals,
            "metric_definition": "pytest_junit_testcase_outcomes; skipped includes expected failures",
        }
    except (OSError, ValueError, ET.ParseError):
        return {"state": "report_unavailable"}


def _read_subject(path: Path, limit: int, *, keep_bytes: bool = False) -> tuple[str, bytes]:
    """Hash a bounded, nonempty local file without interpreting the artifact or config."""
    before = path.stat()
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:
        raise ValueError("Expected a bounded nonempty file")
    digest = hashlib.sha256()
    data = bytearray()
    size = 0
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise ValueError("Input changed before reading")
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                raise ValueError("Input exceeds the size limit")
            digest.update(chunk)
            if keep_bytes:
                data.extend(chunk)
        end = os.fstat(stream.fileno())
    after = path.stat()
    if (
        size != before.st_size
        or not os.path.samestat(before, after)
        or any(s.st_size != size or s.st_mtime_ns != before.st_mtime_ns for s in (opened, end, after))
    ):
        raise ValueError("Input changed during reading")
    return digest.hexdigest(), bytes(data)


def _required_tests(raw: bytes) -> set[tuple[str, str]]:
    from roam.review_receipt import _reject_duplicate_keys

    scope = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_reject_duplicate_keys)
    if (
        not isinstance(scope, dict)
        or set(scope) != {"schema", "review_id", "required"}
        or scope["schema"] != "roam-recheck-v1"
    ):
        raise ValueError("Invalid review scope")
    required = scope["required"]
    if (
        not isinstance(scope["review_id"], str)
        or not scope["review_id"].strip()
        or not isinstance(required, list)
        or not 1 <= len(required) <= 256
    ):
        raise ValueError("Name the review and 1 to 256 required cases")
    keys = set()
    for row in required:
        if (
            not isinstance(row, dict)
            or set(row) != {"classname", "name"}
            or not all(isinstance(s, str) and s.strip() for s in row.values())
        ):
            raise ValueError("Invalid case identity")
        keys.add((row["classname"], row["name"]))
    if len(keys) != len(required):
        raise ValueError("Repeated required test")
    return keys


def _same_subject(suite: ET.Element, expected: dict[str, str], counts: Counter) -> bool:
    """Keep ordered test sources, the subject and the review in the same suite."""
    stamps = {}
    bound = True
    for prop in suite.findall("properties/property"):
        field = prop.get("name", "")
        if not field.startswith("roam."):
            continue
        key = field.removeprefix("roam.").removesuffix("_sha256")
        value = prop.get("value", "")
        if (
            not field.endswith("_sha256")
            or key not in expected
            or key in stamps
            or not re.fullmatch("[0-9a-f]{64}", value)
        ):
            bound = False
            continue
        stamps[key] = value
    mismatches = set()
    for name, digest in expected.items():
        if name not in stamps:
            bound = False
        elif stamps[name] != digest:
            mismatches.add("test_source" if name.startswith("test_source_") else name)
    for key in mismatches:
        counts[key + "_mismatch"] += 1
    if not bound:
        counts["unbound_suites"] += 1
    return not mismatches and bound


def _applicable_cases(suite, expected, outcomes, counts):
    if not _same_subject(suite, expected, counts):
        return
    if any(c.tag not in {"testcase", "properties", "system-out", "system-err"} for c in suite):
        counts["invalid_suites"] += 1
        return
    cases = suite.findall("testcase")
    if not cases:
        counts["empty_suites"] += 1
    for case in cases:
        key = (case.get("classname"), case.get("name"))
        if key not in outcomes:
            counts["unexpected"] += 1
            continue
        # Pytest represents a pass by the absence of an outcome. Other
        # dialects need an adapter, not an assumption that they passed.
        if set(case.attrib) - {"classname", "name", "time", "file", "line", "url"} or any(
            c.tag not in {"failure", "error", "skipped", "properties", "system-out", "system-err"} for c in case
        ):
            counts["unsupported_cases"] += 1
            outcomes[key].append("unsupported")
            continue
        result = next((c.tag for c in case if c.tag in {"failure", "error", "skipped"}), "passed")
        outcomes[key].append(result)
        if result == "error":
            counts["errors"] += 1
        if result == "skipped":
            counts["skipped"] += 1


def recheck_pytest_evidence(
    scope: Path, artifact: Path, configuration: Path, test_sources: tuple[Path, ...], reports: tuple[Path, ...]
) -> tuple[dict, dict]:
    """Reconcile supplied pytest records with an independently chosen review scope.

    No execution, authentication or deployment assertion. Return aggregate data only.
    """
    if not 1 <= len(reports) <= 8:
        raise ValueError("Supply one to eight reports")
    if not 1 <= len(test_sources) <= 16 or len(set(test_sources)) != len(test_sources):
        raise ValueError("Supply one to sixteen distinct test sources")
    scope_hash, raw = _read_subject(scope, 65536, keep_bytes=True)
    required = _required_tests(raw)
    expected = {
        "scope": scope_hash,
        "artifact": _read_subject(artifact, 512 * 1024 * 1024)[0],
        "configuration": _read_subject(configuration, 16 * 1024 * 1024)[0],
    }
    for index, path in enumerate(test_sources):
        expected[f"test_source_{index}"] = _read_subject(path, 16 * 1024 * 1024)[0]
    counts = Counter(
        dict.fromkeys(
            (
                "invalid_reports",
                "unavailable_reports",
                "empty_suites",
                "invalid_suites",
                "unbound_suites",
                "scope_mismatch",
                "artifact_mismatch",
                "configuration_mismatch",
                "test_source_mismatch",
                "unexpected",
                "duplicates",
                "skipped",
                "errors",
                "unsupported_cases",
                "absent",
            ),
            0,
        )
    )
    outcomes = {key: [] for key in required}
    for path in reports:
        suites = []
        report = read_pytest_report(path, suites_out=suites)
        if report["state"] != "reported":
            counts["unavailable_reports" if report["state"] == "report_unavailable" else "invalid_reports"] += 1
            continue
        for suite in suites:
            _applicable_cases(suite, expected, outcomes, counts)
    counts["duplicates"] = sum(len(values) > 1 for values in outcomes.values())
    counts["absent"] = sum(not values for values in outcomes.values())
    passed = sum(values == ["passed"] for values in outcomes.values())
    failed = sum("failure" in values for values in outcomes.values())
    unresolved = len(required) - passed - failed
    partial = bool(unresolved or any(counts.values()))
    status = "failed" if failed else "incomplete" if partial else "matched"
    verdict = (
        f"Evidence {status}. {passed}/{len(required)} required checks passed, {failed} failed, {unresolved} unresolved"
    )
    if partial:
        # Only closed labels. Do not copy test IDs, properties or failure messages.
        reasons = [name.replace("_", " ") for name, count in counts.items() if count and name != "absent"]
        if counts["absent"]:
            reasons.append("missing checks")
        verdict += ". Review " + ", ".join(reasons)
    return {
        "status": status,
        "verdict": verdict,
        "partial_success": partial,
        "required": len(required),
        "passed": passed,
        "failed": failed,
        "unresolved": unresolved,
    }, {"reports": len(reports), **counts}


def _run_pytest_process(command: list[str], *, cwd: str, timeout: int) -> subprocess.CompletedProcess:
    """Reuse the bounded launcher, including Windows jobs/Linux subreaping.

    Keep the import lazy: merely reading a JUnit report needs no command or
    process machinery. One implementation owns containment across consumers;
    this adapter supplies pytest's output budget and structured receipt.
    """
    from roam.commands.cmd_service_report import _capture_component_output, _start_component_process

    try:
        proc = _start_component_process(command, cwd=cwd, env=dict(os.environ))
    except RuntimeError as exc:
        raise OSError("pytest process containment could not initialize") from exc
    stdout, stderr, state, terminated, error = _capture_component_output(
        proc,
        timeout_seconds=timeout,
        output_limit=_PROCESS_OUTPUT_LIMIT,
    )
    result = subprocess.CompletedProcess(
        command, proc.returncode, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
    )
    result.roam_process = {
        "state": state,
        "tree_terminated": terminated,
        "output_limit_bytes": _PROCESS_OUTPUT_LIMIT,
        "timeout_seconds": timeout,
        **({"error": error} if error else {}),
    }
    return result


# Run in the selected project interpreter, which need not have Roam installed.
# JUnit's optional "file" attribute names the definition, not necessarily
# the collecting file (e.g. inherited tests). Record actual call reports by
# node ID relative to pytest's own root. This also sees xdist worker reports.
_PYTEST_RUNNER = """
import sys
from pathlib import Path
import pytest

receipt = Path(sys.argv.pop(1))
count = int(sys.argv.pop(1))
targets = [Path(p) for p in sys.argv[1:count + 1]]
wanted = set(targets)
passed = set()

class TargetReports:
    def pytest_sessionstart(self, session):
        self.root = session.config.rootpath

    def pytest_runtest_logreport(self, report):
        if report.when == "call" and report.passed:
            path = self.root / report.nodeid.partition("::")[0]
            if path in wanted:
                passed.add(path)

code = pytest.main(plugins=[TargetReports()])
receipt.write_bytes(bytes(path in passed for path in targets))
raise SystemExit(code)
"""


def run_pytest_with_report(
    interpreter: str, targets: list[str], cwd: Path, timeout: int
) -> tuple[subprocess.CompletedProcess, dict]:
    """Collect aggregate JUnit outcomes and one pass flag per requested file."""
    with tempfile.TemporaryDirectory(prefix="roam-verify-") as directory:
        report = Path(directory) / "pytest.xml"
        flags = Path(directory) / "targets.bin"
        command = [
            interpreter,
            "-B",
            "-c",
            _PYTEST_RUNNER,
            str(flags),
            str(len(targets)),
            *targets,
            "--tb=line",
            "-q",
            "-p",
            "no:cacheprovider",
            "--junitxml",
            str(report),
            "-o",
            "junit_logging=no",
            "-o",
            "junit_log_passing_tests=false",
        ]
        result = _run_pytest_process(command, cwd=str(cwd), timeout=timeout)
        process = result.roam_process
        if process["state"] != "completed" or process["tree_terminated"] is not True:
            # Even a valid report may have been written before capture failed
            # or a descendant escaped. Do not convert it to completed evidence.
            return result, {"state": "process_incomplete", "process": process}
        execution = {**read_pytest_report(report), "process": process}
        if result.returncode == 0 and execution["state"] == "reported":
            try:
                _, receipt = _read_subject(flags, len(targets), keep_bytes=True)
            except (OSError, ValueError):
                receipt = b""
            if len(receipt) != len(targets) or max(receipt, default=0) > 1 or sum(receipt) > execution["passed"]:
                execution["state"] = "target_evidence_invalid"
            else:
                execution["target_passes"] = [bool(value) for value in receipt]
        return result, execution
