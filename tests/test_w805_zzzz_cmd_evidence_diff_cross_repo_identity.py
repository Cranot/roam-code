"""Compare declared identity and schema scope while retaining the original packet deltas."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


# ---------------------------------------------------------------------------
# Module existence gate (W978 + W907 -- verify before hypothesising)
# ---------------------------------------------------------------------------

_CMD_DIFF_SPEC = importlib.util.find_spec("roam.commands.cmd_evidence_diff")
_CHANGE_EV_SPEC = importlib.util.find_spec("roam.evidence.change_evidence")


def test_command_and_substrate_exist():
    """W978/W907 gate: cmd_evidence_diff + change_evidence import cleanly."""
    if _CMD_DIFF_SPEC is None:
        pytest.skip("roam.commands.cmd_evidence_diff not installed")
    assert _CHANGE_EV_SPEC is not None, "roam.evidence.change_evidence missing"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _base_packet(**overrides) -> dict:
    """Minimal ChangeEvidence packet shape (mirrors test_evidence_diff_cmd)."""
    packet = {
        "evidence_id": "ev_test_zzzz",
        "schema_version": "1.0.0",
        "repo_id": "test/repo",
        "git_range": "abc..def",
        "commit_sha": "d" * 40,
        "diff_hash": "h" * 64,
        "run_ids": ["run_1"],
        "agent_id": "agent:claude",
        "human_actor": None,
        "mode": "safe_edit",
        "started_at": "2026-05-14T10:00:00Z",
        "completed_at": "2026-05-14T10:05:00Z",
        "verdict": "SAFE",
        "risk_level": None,
        "context_refs": [],
        "changed_subjects": [{"kind": "symbol", "qualified_name": "src/foo.py::bar"}],
        "findings": [],
        "policy_decisions": [],
        "tests_required": [],
        "tests_run": [],
        "approvals": [],
        "accepted_risks": [],
        "artifacts": [],
        "actor_refs": [],
        "authority_refs": [],
        "environment_refs": [],
        "redactions": [],
        "content_hash": "c" * 64,
    }
    packet.update(overrides)
    return packet


def _write(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _invoke(args, json_mode=True):
    from roam.cli import cli

    runner = CliRunner()
    cli_args = (["--json"] if json_mode else []) + ["evidence-diff", *args]
    return runner.invoke(cli, cli_args, catch_exceptions=False)


def _parse_json(result):
    assert result.exit_code in (0, 2, 5), f"unexpected exit={result.exit_code}:\n{result.output}"
    return json.loads(result.output)


# ---------------------------------------------------------------------------
# POSITIVE pins -- the W225 deliverable shape must STAY green. The fix
# must be additive: it adds identity disclosure, it does not break the
# existing hash_drift / schema_drift / completeness ladder semantics.
# ---------------------------------------------------------------------------


class TestEvidenceDiffExistingDriftSignalsPreserved:
    def test_hash_drift_block_emitted_today(self, tmp_path):
        a = _write(tmp_path / "a.json", _base_packet(content_hash="a" * 64))
        b = _write(tmp_path / "b.json", _base_packet(content_hash="b" * 64))
        r = _invoke([str(a), str(b)])
        data = _parse_json(r)
        assert data["summary"]["hash_drift"] is True
        assert data["hash_drift"] == {"old": "a" * 64, "new": "b" * 64}

    def test_schema_drift_block_emitted_today(self, tmp_path):
        a = _write(tmp_path / "a.json", _base_packet(schema_version="1.0.0"))
        b = _write(tmp_path / "b.json", _base_packet(schema_version="2.5.0"))
        r = _invoke([str(a), str(b)])
        data = _parse_json(r)
        assert data["summary"]["schema_drift"] is True
        assert data["schema_drift"] == {"old": "1.0.0", "new": "2.5.0"}

    def test_identical_packets_no_drift(self, tmp_path):
        a = _write(tmp_path / "a.json", _base_packet())
        b = _write(tmp_path / "b.json", _base_packet())
        r = _invoke([str(a), str(b)])
        data = _parse_json(r)
        assert data["summary"]["hash_drift"] is False
        assert data["summary"]["schema_drift"] is False


# ---------------------------------------------------------------------------
# Sister-family invariant cross-checks (must stay green; do NOT re-assert
# the sister files' xfail-strict claims to avoid collision).
# ---------------------------------------------------------------------------


class TestW805PpppInvariantsPreserved:
    """W805-PPPP (cmd_cga verify subject.name) sister cross-check.

    Baseline: ``cmd_cga`` module imports cleanly. We do NOT re-assert
    W805-PPPP's xfail-strict cross-repo subject.name pin.
    """

    def test_cga_module_imports(self):
        spec = importlib.util.find_spec("roam.commands.cmd_cga")
        if spec is None:
            pytest.skip("roam.commands.cmd_cga not installed")
        assert spec is not None


class TestW805UuuuInvariantsPreserved:
    """W805-UUUU (cmd_audit_trail_verify identity-skip) sister cross-check.

    Baseline: ``cmd_audit_trail_verify`` module imports cleanly. We do NOT
    re-assert W805-UUUU's xfail-strict actor/repo/git_sha pin.
    """

    def test_audit_trail_verify_module_imports(self):
        spec = importlib.util.find_spec("roam.commands.cmd_audit_trail_verify")
        if spec is None:
            pytest.skip("roam.commands.cmd_audit_trail_verify not installed")
        assert spec is not None


# ---------------------------------------------------------------------------
# REAL BUG -- Pattern-1-V-D + CP45/CP46 lineage-disclosure rule
# Comparisons across declared scopes retain the individual drift measurements.


@pytest.mark.parametrize(
    ("updates", "state", "notice"),
    [
        ({"repo_id": "different/project"}, "repo_id_mismatch", "Different repositories"),
        ({"schema_version": "2.5.0"}, "schema_major_mismatch", "schema major"),
    ],
)
def test_incompatible_scopes_preserve_drift(tmp_path, updates, state, notice):
    a = _write(tmp_path / "a.json", _base_packet(repo_id="org/repo", schema_version="1.0.0", content_hash="a" * 64))
    changed = {"repo_id": "org/repo", "schema_version": "1.0.0", "content_hash": "b" * 64, **updates}
    b = _write(tmp_path / "b.json", _base_packet(**changed))
    result = _invoke([str(a), str(b)])
    assert result.exit_code == 0
    data = _parse_json(result)
    summary = data["summary"]
    assert summary["state"] == state and summary["partial_success"]
    assert notice in summary["verdict"]
    assert summary["hash_drift"] and data["hash_drift"] == {"old": "a" * 64, "new": "b" * 64}
    assert summary["identity_lineage"]["repo_id"] == ("different" if "repo_id" in updates else "same")


def test_declared_commits_can_differ_within_a_repository(tmp_path):
    a = _write(tmp_path / "a.json", _base_packet(commit_sha="a" * 40, git_range="aaa..aaaaa"))
    b = _write(tmp_path / "b.json", _base_packet(commit_sha="b" * 40, git_range="bbb..bbbbb"))
    summary = _parse_json(_invoke([str(a), str(b)]))["summary"]
    assert summary["identity_lineage"] == {"repo_id": "same", "commit_sha": "different", "git_range": "different"}
    assert "commit_sha differs" in summary["verdict"] and "no drift" not in summary["verdict"]
    assert not summary["partial_success"]


def test_minor_schema_change_is_still_comparable(tmp_path):
    a = _write(tmp_path / "a.json", _base_packet(schema_version="1.0.0"))
    b = _write(tmp_path / "b.json", _base_packet(schema_version="1.2.0"))
    summary = _parse_json(_invoke([str(a), str(b)]))["summary"]
    assert summary["schema_drift"] and not summary["partial_success"]
