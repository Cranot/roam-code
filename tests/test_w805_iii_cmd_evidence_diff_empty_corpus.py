"""Empty evidence comparisons must remain distinguishable from identical supported packets."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

pytestmark = pytest.mark.usefixtures("pinned_index_freshness_budget")


# Local conftest helpers
sys.path.insert(0, str(Path(__file__).parent))

_CMD_PATH = Path(__file__).resolve().parents[1] / "src" / "roam" / "commands" / "cmd_evidence_diff.py"


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _invoke_diff(old_path: Path, new_path: Path, json_mode: bool = True):
    """Invoke ``roam evidence-diff old new`` via CliRunner."""
    from roam.cli import cli

    runner = CliRunner()
    args = (["--json"] if json_mode else []) + [
        "evidence-diff",
        str(old_path),
        str(new_path),
    ]
    return runner.invoke(cli, args, catch_exceptions=False)


def _parse_envelope(result, command: str = "evidence-diff") -> dict:
    """Parse JSON envelope from CliRunner result."""
    raw = result.output
    idx = raw.find("{")
    if idx < 0:
        pytest.fail(f"No JSON object in {command} output:\n{raw[:500]}")
    last_err: Exception | None = None
    for start in range(idx, min(len(raw), idx + 5000)):
        if raw[start] != "{":
            continue
        try:
            data = json.loads(raw[start:])
        except json.JSONDecodeError as e:  # pragma: no cover - resilience
            last_err = e
            continue
        if data.get("command") == command:
            return data
    pytest.fail(f"No JSON envelope with command={command!r} (last err: {last_err}):\n{raw[:600]}")


def _write_empty(path: Path) -> Path:
    """Write a degenerate ``{}`` packet to disk."""
    path.write_text("{}", encoding="utf-8")
    return path


def _write_real(path: Path, **overrides) -> Path:
    """Write a realistic ChangeEvidence-shaped packet to disk."""
    payload = {
        "evidence_id": "ev_test_real",
        "schema_version": "1.0.0",
        "repo_id": "test/repo",
        "git_range": "abc..def",
        "commit_sha": "d" * 40,
        "diff_hash": "h" * 64,
        "run_ids": ["run_1"],
        "agent_id": "agent:claude-opus-4.7",
        "mode": "safe_edit",
        "verdict": "SAFE",
        "risk_level": None,
        "context_refs": [],
        "changed_subjects": [
            {"kind": "symbol", "qualified_name": "src/foo.py::bar"},
        ],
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
        "content_hash": "0" * 64,
        "signature_ref": None,
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. Existence guard (W978 + W907 discipline)
# ---------------------------------------------------------------------------


def test_command_exists_or_skip():
    """If cmd_evidence_diff.py vanishes, this whole module skips."""
    if not _CMD_PATH.is_file():
        pytest.skip(f"cmd_evidence_diff.py absent at {_CMD_PATH}")
    assert _CMD_PATH.stat().st_size > 0


# ---------------------------------------------------------------------------
# 2. Empty packets must not crash
# ---------------------------------------------------------------------------


def test_empty_corpus_no_crash(tmp_path):
    """Two ``{}`` packets on disk -- evidence-diff must NOT traceback.
    The current code path tolerates absent fields via ``.get(...)``
    fallbacks, so the diff completes cleanly. We pin this so a future
    refactor cannot accidentally introduce a KeyError on degenerate
    input."""
    p1 = _write_empty(tmp_path / "old.json")
    p2 = _write_empty(tmp_path / "new.json")
    result = _invoke_diff(p1, p2)
    assert "Traceback" not in result.output, result.output
    assert result.exit_code in (0, 1, 5), f"unexpected exit code {result.exit_code}: {result.output[:400]}"


# ---------------------------------------------------------------------------
# 3. Envelope always has a verdict (LAW 6 baseline)
# ---------------------------------------------------------------------------


def test_empty_corpus_envelope_has_verdict(tmp_path):
    """LAW 6: ``summary.verdict`` must be a non-empty string regardless
    of input-packet state. Positive regression pin -- holds under both
    pre- and post-fix behaviour."""
    p1 = _write_empty(tmp_path / "old.json")
    p2 = _write_empty(tmp_path / "new.json")
    result = _invoke_diff(p1, p2)
    data = _parse_envelope(result)
    verdict = data["summary"].get("verdict")
    assert isinstance(verdict, str) and verdict.strip(), f"summary.verdict must be non-empty, got {verdict!r}"


# ---------------------------------------------------------------------------
# 4. State is explicit on empty packets
#
#     Pattern-2 invariant: degenerate input (both packets are ``{}``)
#     must disclose summary.state.
# ---------------------------------------------------------------------------


def test_empty_corpus_state_explicit(tmp_path):
    """Empty packets -> ``summary.state`` MUST be explicitly set (e.g.
    ``"empty_packets"`` / ``"degenerate_input"``), NOT a silent green
    "no drift" verdict. Pattern-2 invariant."""
    p1 = _write_empty(tmp_path / "old.json")
    p2 = _write_empty(tmp_path / "new.json")
    result = _invoke_diff(p1, p2)
    data = _parse_envelope(result)
    state = data["summary"].get("state")
    assert state is not None and state != "ok", f"empty-packet path must set a non-default `state` field; got {state!r}"


# ---------------------------------------------------------------------------
# 5. partial_success must be True on empty packets
# ---------------------------------------------------------------------------


def test_empty_corpus_partial_success_set(tmp_path):
    """Pattern-2: degenerate input flips ``partial_success``."""
    p1 = _write_empty(tmp_path / "old.json")
    p2 = _write_empty(tmp_path / "new.json")
    result = _invoke_diff(p1, p2)
    data = _parse_envelope(result)
    assert data["summary"].get("partial_success") is True, (
        f"empty packets must set partial_success=true, got {data['summary'].get('partial_success')!r}"
    )


# ---------------------------------------------------------------------------
# 6. LAW 6: verdict on empty packets names the degenerate state
# ---------------------------------------------------------------------------


def test_empty_corpus_law6_verdict_standalone(tmp_path):
    """LAW 6 (compression forces domain neutrality): the verdict alone
    must signal degeneracy on empty input."""
    p1 = _write_empty(tmp_path / "old.json")
    p2 = _write_empty(tmp_path / "new.json")
    result = _invoke_diff(p1, p2)
    data = _parse_envelope(result)
    verdict = data["summary"]["verdict"].lower()
    degeneracy_signals = (
        "empty",
        "degenerate",
        "no evidence",
        "no packets",
        "uninitialized",
        "stub",
    )
    assert any(sig in verdict for sig in degeneracy_signals), (
        f"verdict {verdict!r} contains no empty-packet signal (any of {degeneracy_signals})"
    )


# ---------------------------------------------------------------------------
# 7. Missing-packet disclosure (Click-level guard -- positive regression)
#
#     A non-existent path should exit non-zero with a usage error, NOT
#     a green "no drift" envelope. This is already enforced by Click's
#     ``Path(exists=True)`` argument validator -- we pin the contract.
# ---------------------------------------------------------------------------


def test_missing_packet_disclosure(tmp_path):
    """Non-existent NEW_PATH must fail loudly via Click validator (exit 2
    + usage error), never silently succeed with 'no drift'. Positive
    regression pin -- this guard is provided by ``click.Path(exists=True)``
    and we MUST NOT regress it."""
    p1 = _write_empty(tmp_path / "old.json")
    missing = tmp_path / "does_not_exist.json"
    result = _invoke_diff(p1, missing)
    assert result.exit_code != 0, f"missing path produced silent exit-0: {result.output[:300]}"
    # Standard Click usage error: exit 2, message names the missing path.
    assert "does not exist" in result.output.lower() or result.exit_code == 2, (
        f"missing-path failure must surface the missing file: {result.output[:300]}"
    )


# ---------------------------------------------------------------------------
# 8. No silent "no drift" verdict on empty packets
#
#     The Pattern-2 invariant pin: empty-packet input MUST NOT emit a
#     verdict indistinguishable from a real valid-identical-packets
#     comparison. This is the W805-FFF empty-hash family on the
#     consumer side -- two empty packets agree trivially on having no
#     evidence, but the diff currently treats that as success.
# ---------------------------------------------------------------------------


def test_no_silent_no_diff_on_empty(tmp_path):
    """The verdict MUST NOT collapse to the same green 'no drift' string
    used for valid identical packets. Agent-safety: a silent 'no drift'
    on two empty packets would teach the agent the comparison was real,
    when in fact neither packet contained any evidence."""
    p1 = _write_empty(tmp_path / "old.json")
    p2 = _write_empty(tmp_path / "new.json")
    result = _invoke_diff(p1, p2)
    data = _parse_envelope(result)
    verdict = data["summary"]["verdict"].lower()
    forbidden_verdicts = (
        "no drift between packets",
        "no drift detected",
    )
    for forbidden in forbidden_verdicts:
        assert forbidden not in verdict, (
            f"Pattern-2 silent SAFE: empty packets emitted forbidden verdict {forbidden!r}: {verdict!r}"
        )


# ---------------------------------------------------------------------------
# 9. Clean corpus: realistic packets emit a real diff (positive regression)
#
#     With two genuine ChangeEvidence-shaped packets that differ in a
#     concrete field (verdict), the diff must report the delta. This is
#     the path that already works -- positive regression pin so a future
#     "fix" cannot accidentally regress real comparisons.
# ---------------------------------------------------------------------------


def test_clean_corpus_emits_real_diff(tmp_path):
    """With two realistic ChangeEvidence packets that differ on
    ``verdict``, the diff surfaces a changed-verdict delta. Positive
    regression pin."""
    p1 = _write_real(tmp_path / "old.json", verdict="SAFE", content_hash="a" * 64)
    p2 = _write_real(tmp_path / "new.json", verdict="REVIEW", content_hash="b" * 64)
    result = _invoke_diff(p1, p2)
    data = _parse_envelope(result)
    summary = data["summary"]

    # The real diff should report changed verdicts AND hash drift.
    assert summary.get("changed_verdicts", 0) >= 1, f"clean diff failed to surface changed_verdicts: {summary!r}"
    assert summary.get("hash_drift") is True, f"clean diff failed to surface hash_drift: {summary!r}"
    # And the verdict must NOT be the empty-input "no drift" string.
    verdict = summary["verdict"].lower()
    assert "no drift" not in verdict, f"real-diff verdict regressed to empty-input string: {verdict!r}"


def test_no_false_success_in_text_or_one_sided_packets(tmp_path):
    old = _write_empty(tmp_path / "old.json")
    new = _write_empty(tmp_path / "new.json")
    text = _invoke_diff(old, new, json_mode=False).output.lower()
    assert "empty packets" in text and "no drift" not in text
    new = _write_real(new)
    summary = _parse_envelope(_invoke_diff(old, new))["summary"]
    assert summary["partial_success"] and summary["state"] == "empty_packet"
    assert summary["identity_lineage"]["commit_sha"] == "unknown"
    summary = _parse_envelope(_invoke_diff(new, new))["summary"]
    assert not summary["partial_success"] and "no drift" in summary["verdict"]


def test_unreadable_packet_does_not_invent_drift_from_the_readable_packet(tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    good = _write_real(tmp_path / "good.json")
    for old, new in ((broken, good), (good, broken)):
        result = _parse_envelope(_invoke_diff(old, new))
        summary = result["summary"]
        assert summary["partial_success"] and summary["state"] == "packet_unavailable"
        assert not summary["hash_drift"] and not summary["schema_drift"]
        assert not summary["changed_verdicts"]
        assert "changed" not in summary["verdict"]
        assert "no drift" not in summary["verdict"]
