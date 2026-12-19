"""W225 - tests for ``roam evidence-diff``.

These tests exercise the CLI command from end to end via ``CliRunner``
against two synthetic ``ChangeEvidence`` packets written to ``tmp_path``.

Test inventory (matches the W225 deliverable list):

1. ``test_evidence_diff_identical_packets_returns_no_drift``
2. ``test_evidence_diff_detects_hash_drift``
3. ``test_evidence_diff_detects_schema_drift``
4. ``test_evidence_diff_finds_added_refs``
5. ``test_evidence_diff_finds_removed_refs``
6. ``test_evidence_diff_classifies_completeness_regression``
7. ``test_evidence_diff_classifies_completeness_improvement``
8. ``test_evidence_diff_detects_changed_verdict``
9. ``test_evidence_diff_handles_v0_packet_without_w210_fields``
10. ``test_evidence_diff_text_mode_renders``
"""

from __future__ import annotations

import json as _json
from pathlib import Path

from click.testing import CliRunner

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _invoke(*args: str, json_mode: bool = False) -> tuple[int, str]:
    """Invoke ``roam evidence-diff`` and return ``(exit_code, captured_output)``."""
    from roam.cli import cli

    runner = CliRunner()
    cli_args = (["--json"] if json_mode else []) + ["evidence-diff", *args]
    result = runner.invoke(cli, cli_args, catch_exceptions=False)
    return result.exit_code, result.output


def _write_packet(path: Path, payload: dict) -> Path:
    """Serialise a packet to disk and return the path."""
    path.write_text(_json.dumps(payload), encoding="utf-8")
    return path


def _base_packet(**overrides) -> dict:
    """Minimal-but-realistic ChangeEvidence packet, dict-shaped.

    Mirrors the on-wire shape of ``ChangeEvidence.to_canonical_json``,
    populated with enough fields to exercise the diff cleanly.
    """
    packet: dict = {
        "evidence_id": "ev_test_1",
        "schema_version": "1.0.0",
        "repo_id": "test/repo",
        "git_range": "abc..def",
        "commit_sha": "def" + "0" * 37,
        "diff_hash": "h" * 64,
        "run_ids": ["run_1"],
        "agent_id": "agent:claude-opus-4.7",
        "human_actor": None,
        "mode": "safe_edit",
        "started_at": "2026-05-14T10:00:00Z",
        "completed_at": "2026-05-14T10:05:00Z",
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
    packet.update(overrides)
    return packet


# ---------------------------------------------------------------------------
# 1. Identical packets
# ---------------------------------------------------------------------------


def test_evidence_diff_identical_packets_returns_no_drift(tmp_path):
    """Two byte-identical packets diff cleanly with no drift signalled."""
    payload = _base_packet()
    old = _write_packet(tmp_path / "old.json", payload)
    new = _write_packet(tmp_path / "new.json", payload)

    code, out = _invoke(str(old), str(new), json_mode=True)
    assert code == 0, out
    env = _json.loads(out)
    summary = env["summary"]
    assert summary["hash_drift"] is False
    assert summary["schema_drift"] is False
    assert summary["regressions"] == 0
    assert summary["improvements"] == 0
    assert summary["changed_verdicts"] == 0
    assert env["hash_drift"] is None
    assert env["schema_drift"] is None
    assert env["added_findings"] == []
    assert env["removed_findings"] == []
    assert env["regressions"] == []
    assert env["improvements"] == []
    assert "no drift" in summary["verdict"]


# ---------------------------------------------------------------------------
# 2. Hash drift
# ---------------------------------------------------------------------------


def test_evidence_diff_detects_hash_drift(tmp_path):
    """A different ``content_hash`` triggers ``hash_drift``."""
    old = _write_packet(tmp_path / "old.json", _base_packet(content_hash="a" * 64))
    new = _write_packet(tmp_path / "new.json", _base_packet(content_hash="b" * 64))

    code, out = _invoke(str(old), str(new), json_mode=True)
    assert code == 0, out
    env = _json.loads(out)
    assert env["summary"]["hash_drift"] is True
    assert env["hash_drift"] == {"old": "a" * 64, "new": "b" * 64}


# ---------------------------------------------------------------------------
# 3. Schema drift
# ---------------------------------------------------------------------------


def test_evidence_diff_detects_schema_drift(tmp_path):
    """A bumped ``schema_version`` lands in the schema_drift block."""
    old = _write_packet(tmp_path / "old.json", _base_packet(schema_version="1.0.0"))
    new = _write_packet(tmp_path / "new.json", _base_packet(schema_version="1.1.0"))

    code, out = _invoke(str(old), str(new), json_mode=True)
    assert code == 0, out
    env = _json.loads(out)
    assert env["summary"]["schema_drift"] is True
    assert env["schema_drift"] == {"old": "1.0.0", "new": "1.1.0"}
    assert "schema_version" in env["summary"]["verdict"].lower()


# ---------------------------------------------------------------------------
# 4. Added refs
# ---------------------------------------------------------------------------


def test_evidence_diff_finds_added_refs(tmp_path):
    """Refs present in NEW but not OLD land in ``added_refs``."""
    old = _write_packet(tmp_path / "old.json", _base_packet())
    new = _write_packet(
        tmp_path / "new.json",
        _base_packet(
            actor_refs=[
                {
                    "actor_kind": "human",
                    "actor_id": "human:alice@example.com",
                    "display_name": "Alice",
                    "trust_tier": "git_author",
                    "extra": {},
                }
            ],
            authority_refs=[
                {
                    "authority_kind": "mode",
                    "authority_id": "mode:safe_edit",
                    "granted_by": None,
                    "source": "active_mode",
                    "extra": {},
                }
            ],
        ),
    )

    code, out = _invoke(str(old), str(new), json_mode=True)
    assert code == 0, out
    env = _json.loads(out)
    assert env["summary"]["added_refs_total"] == 2
    assert len(env["added_refs"]["actor_refs"]) == 1
    assert env["added_refs"]["actor_refs"][0]["actor_id"] == ("human:alice@example.com")
    assert len(env["added_refs"]["authority_refs"]) == 1
    assert env["added_refs"]["environment_refs"] == []


# ---------------------------------------------------------------------------
# 5. Removed refs
# ---------------------------------------------------------------------------


def test_evidence_diff_finds_removed_refs(tmp_path):
    """Refs present in OLD but not NEW land in ``removed_refs``."""
    actor = {
        "actor_kind": "agent",
        "actor_id": "agent:claude",
        "display_name": None,
        "trust_tier": "unknown",
        "extra": {},
    }
    old = _write_packet(tmp_path / "old.json", _base_packet(actor_refs=[actor]))
    new = _write_packet(tmp_path / "new.json", _base_packet())

    code, out = _invoke(str(old), str(new), json_mode=True)
    assert code == 0, out
    env = _json.loads(out)
    assert env["summary"]["removed_refs_total"] == 1
    assert len(env["removed_refs"]["actor_refs"]) == 1
    assert env["removed_refs"]["actor_refs"][0]["actor_id"] == "agent:claude"


# ---------------------------------------------------------------------------
# 6. Completeness regression
# ---------------------------------------------------------------------------


def test_evidence_diff_classifies_completeness_regression(tmp_path):
    """A Q3 transition from complete -> missing is flagged as a regression.

    OLD has populated ``context_refs`` (Q3 = complete); NEW empties it
    (Q3 = missing). That's a regression down the ladder.
    """
    context_ref = {
        "artifact_id": "ctx:abc",
        "kind": "report",
        "content_inline": "context",
        "path": None,
        "content_hash": None,
        "byte_size": 7,
        "redactions": [],
    }
    old = _write_packet(tmp_path / "old.json", _base_packet(context_refs=[context_ref]))
    new = _write_packet(tmp_path / "new.json", _base_packet(context_refs=[]))

    code, out = _invoke(str(old), str(new), json_mode=True)
    assert code == 0, out
    env = _json.loads(out)
    assert env["summary"]["regressions"] == 1
    regressions = env["regressions"]
    assert len(regressions) == 1
    assert regressions[0]["q"] == "Q3"
    assert regressions[0]["old"] == "complete"
    assert regressions[0]["new"] == "missing"
    assert "regression" in env["summary"]["verdict"].lower()


# ---------------------------------------------------------------------------
# 7. Completeness improvement
# ---------------------------------------------------------------------------


def test_evidence_diff_classifies_completeness_improvement(tmp_path):
    """A Q1 transition from partial -> complete is flagged as an improvement.

    OLD has only ``agent_id`` (Q1 = partial). NEW adds an ``actor_refs``
    entry (Q1 = complete). That's an improvement up the ladder.
    """
    old = _write_packet(tmp_path / "old.json", _base_packet(actor_refs=[]))
    new = _write_packet(
        tmp_path / "new.json",
        _base_packet(
            actor_refs=[
                {
                    "actor_kind": "agent",
                    "actor_id": "agent:claude",
                    "display_name": None,
                    "trust_tier": "unknown",
                    "extra": {},
                }
            ]
        ),
    )

    code, out = _invoke(str(old), str(new), json_mode=True)
    assert code == 0, out
    env = _json.loads(out)
    assert env["summary"]["improvements"] >= 1
    improvements = env["improvements"]
    q1 = [i for i in improvements if i["q"] == "Q1"]
    assert len(q1) == 1
    assert q1[0]["old"] == "partial"
    assert q1[0]["new"] == "complete"


# ---------------------------------------------------------------------------
# 8. Changed verdict
# ---------------------------------------------------------------------------


def test_evidence_diff_detects_changed_verdict(tmp_path):
    """A verdict change is surfaced in ``changed_verdicts``."""
    old = _write_packet(tmp_path / "old.json", _base_packet(verdict="SAFE", risk_level=None))
    new = _write_packet(
        tmp_path / "new.json",
        _base_packet(verdict="REVIEW", risk_level="medium"),
    )

    code, out = _invoke(str(old), str(new), json_mode=True)
    assert code == 0, out
    env = _json.loads(out)
    assert env["summary"]["changed_verdicts"] == 2
    fields = {entry["field"] for entry in env["changed_verdicts"]}
    assert fields == {"verdict", "risk_level"}


# ---------------------------------------------------------------------------
# 9. v0 packet without W210 fields
# ---------------------------------------------------------------------------


def test_evidence_diff_handles_v0_packet_without_w210_fields(tmp_path):
    """A pre-W210 packet (no evidence_stale, no W210 timestamps) loads cleanly.

    The diff must NOT crash when optional W210 fields are missing — it
    should treat them as absent and degrade gracefully.
    """
    # Strip every W210-era field plus the W182 ref lists. Simulates a
    # pre-W182 / pre-W210 packet that was stored before those waves
    # shipped.
    pre_w210: dict = {
        "evidence_id": "ev_old",
        "schema_version": "1.0.0",
        "repo_id": "test/repo",
        "git_range": "abc..def",
        "commit_sha": "def" + "0" * 37,
        "diff_hash": "h" * 64,
        "run_ids": ["run_old"],
        "agent_id": "agent:legacy",
        "human_actor": None,
        "mode": "safe_edit",
        "started_at": "2026-05-01T10:00:00Z",
        "completed_at": "2026-05-01T10:05:00Z",
        "verdict": "SAFE",
        "risk_level": None,
        "context_refs": [],
        "changed_subjects": [],
        "findings": [],
        "policy_decisions": [],
        "tests_required": [],
        "tests_run": [],
        "approvals": [],
        "accepted_risks": [],
        "artifacts": [],
        "redactions": [],
        "content_hash": "z" * 64,
        "signature_ref": None,
        # NOTE: no actor_refs, no authority_refs, no environment_refs,
        # no context_read_at / edits_started_at / edits_completed_at,
        # no evidence_stale, no stale_reasons, no roam_version, etc.
    }
    # NEW packet adds W210 fields plus an actor ref.
    new_packet = dict(pre_w210)
    new_packet.update(
        {
            "actor_refs": [
                {
                    "actor_kind": "agent",
                    "actor_id": "agent:claude",
                    "display_name": None,
                    "trust_tier": "unknown",
                    "extra": {},
                }
            ],
            "edits_started_at": "2026-05-14T10:00:00Z",
            "content_hash": "y" * 64,
        }
    )

    old = _write_packet(tmp_path / "old.json", pre_w210)
    new = _write_packet(tmp_path / "new.json", new_packet)

    code, out = _invoke(str(old), str(new), json_mode=True)
    assert code == 0, out
    env = _json.loads(out)
    # No crash + the new actor ref is detected as added.
    assert env["summary"]["added_refs_total"] == 1
    # The new edits_started_at is surfaced as timing drift.
    timing_fields = {t["field"] for t in env["timing_drift"]}
    assert "edits_started_at" in timing_fields
    # Hash drift is also caught.
    assert env["summary"]["hash_drift"] is True


# ---------------------------------------------------------------------------
# 10. Text mode renders
# ---------------------------------------------------------------------------


def test_evidence_diff_text_mode_renders(tmp_path):
    """Without ``--json``, the command emits a human-readable verdict line.

    Exercises a packet with one regression + one improvement so both
    headers appear in the text body.
    """
    # OLD: Q3 complete (context_refs populated), Q1 missing.
    # NEW: Q3 missing (context_refs cleared), Q1 complete (actor_refs added).
    old = _write_packet(
        tmp_path / "old.json",
        _base_packet(
            context_refs=[
                {
                    "artifact_id": "ctx:1",
                    "kind": "report",
                    "content_inline": "ctx",
                    "path": None,
                    "content_hash": None,
                    "byte_size": 3,
                    "redactions": [],
                }
            ],
            agent_id=None,
            actor_refs=[],
        ),
    )
    new = _write_packet(
        tmp_path / "new.json",
        _base_packet(
            context_refs=[],
            agent_id=None,
            actor_refs=[
                {
                    "actor_kind": "agent",
                    "actor_id": "agent:claude",
                    "display_name": None,
                    "trust_tier": "unknown",
                    "extra": {},
                }
            ],
        ),
    )

    code, out = _invoke(str(old), str(new), json_mode=False)
    assert code == 0, out
    assert out.startswith("VERDICT:")
    assert "Regressions" in out
    assert "Improvements" in out
    assert "Q3" in out
    assert "Q1" in out


def _claim_pair(tmp_path, monkeypatch, before, after):
    import subprocess

    monkeypatch.chdir(tmp_path)

    def git(*args):
        return (
            subprocess.check_output(
                ["git", "-c", "user.name=Example", "-c", "user.email=test@example.invalid", *args], cwd=tmp_path
            )
            .decode()
            .strip()
        )

    git("init", "--quiet")

    def commit(contents):
        for name, value in contents.items():
            path = tmp_path / name
            if value is None:
                path.unlink()
            else:
                path.write_bytes(value.encode())
        git("add", ".")
        git("commit", "--no-gpg-sign", "-qm", "example")
        return git("rev-parse", "HEAD")

    return commit(before), commit(after)


def _screen(tmp_path, base, head, claims, context=()):
    manifest = _write_packet(
        tmp_path / "claims.json", {"base": base, "head": head, "claims": claims, "context": list(context)}
    )
    rc, out = _invoke("--claims", str(manifest), json_mode=True)
    assert rc == 0, out
    return _json.loads(out)


def test_claims_unchanged_citation_reaches_changed_php_helper(tmp_path, monkeypatch):
    header = "<?php\nnamespace Demo;\n"
    old = header + "class Price {\n public static function get() { return 7; }\n}\n"
    owner = (
        header
        + "class Cart {\n function total() { return $this->amount(); }\n function amount() { return Price::get(); }\n}\n"
    )
    base, head = _claim_pair(
        tmp_path, monkeypatch, {"Price.php": old, "Cart.php": owner}, {"Price.php": old.replace("7", "8")}
    )
    # The checkout disagrees with both the caller and the implementation at HEAD.
    (tmp_path / "Price.php").write_text(old, encoding="utf-8")
    (tmp_path / "Cart.php").write_text("<?php", encoding="utf-8")
    cite = {"path": "Cart.php", "start": 4, "end": 4}
    payload = _screen(
        tmp_path, base, head, [{"id": "a", "citations": [cite]}, {"id": "b", "citations": [cite, cite]}], ["Price.php"]
    )
    assert payload["summary"]["review"] == 2
    assert payload["summary"]["citations"] == 3
    assert payload["summary"]["blobs_read"] == 3
    assert payload["summary"]["git_processes"] == 2
    assert payload["summary"]["owners_checked"] == 1
    assert len(payload["claims"][1]["citations"]) == 2
    assert [r["id"] for r in payload["claims"]] == ["a", "b"]
    result = payload["claims"][0]["citations"][0]
    assert result["reason"] == "callee_changed"
    assert result["chain"] == [r"Cart.php:Demo\Cart\total", r"Cart.php:Demo\Cart\amount", r"Price.php:Demo\Price\get"]
    assert not (tmp_path / ".roam/index.db").exists()


def test_claims_unknown_and_second_read_are_preserved(tmp_path, monkeypatch):
    source = "const factor = 1\nexport function value() {\n return factor\n}\n"
    calc = "export function sum() {\n return 3\n}\n"
    base, head = _claim_pair(
        tmp_path,
        monkeypatch,
        {"calc.ts": calc, "a.ts": source, "gone.ts": source},
        {"calc.ts": calc.replace("3", "4"), "a.ts": source.replace("1", "2"), "gone.ts": None},
    )

    def at(name):
        return {"path": name, "start": 2, "end": 2}

    payload = _screen(
        tmp_path,
        base,
        head,
        [{"id": "one", "citations": [at("a.ts")]}, {"id": "two", "citations": [at("gone.ts"), at("calc.ts")]}],
    )
    assert payload["summary"]["partial_success"] is True
    assert payload["summary"]["unknown"] == 1
    first, second = payload["claims"]
    assert first["state"] == "unknown"
    assert first["citations"][0]["reason"] == "outside_owner"
    assert second["state"] == "review"
    assert [q["reason"] for q in second["citations"]] == ["missing_head", "owner_changed"]
    assert payload["summary"]["unresolved_citations"] == 2
    rc, text = _invoke("--claims", str(tmp_path / "claims.json"))
    assert rc == 0 and "outside_owner" in text and "owner_changed" in text
    assert "unknown" in text.lower()


def test_claims_refuse_unbound_input_and_duplicate_ids(tmp_path, monkeypatch):
    base, head = _claim_pair(
        tmp_path, monkeypatch, {"a.py": "def rate(): return 1\n"}, {"a.py": "def rate(): return 2\n"}
    )
    row = {"id": "dup", "citations": [{"path": "a.py", "start": 1, "end": 1}]}
    for rev, claims in (
        ("HEAD", [row]),
        ("0" * 40, [row]),
        (base, [row, row]),
        (base, []),
        (base, [dict(row, citations=[{"path": "../a.py", "start": 1, "end": 1}])]),
    ):
        path = _write_packet(tmp_path / "claims.json", {"base": rev, "head": head, "claims": claims})
        rc, out = _invoke("--claims", str(path), json_mode=True)
        assert rc == 2
        value = _json.loads(out)
        assert value["summary"]["partial_success"] is True
        assert value["summary"]["state"] == "unavailable"


def test_claims_keep_repeated_evidence_and_unmapped_inputs(tmp_path, monkeypatch):
    file = "fees.py"
    source = "def fee():\n    return 3\n"
    base, head = _claim_pair(tmp_path, monkeypatch, {file: source}, {file: source.replace("3", "4")})
    claims = [{"id": f"id{i}", "citations": [{"path": file, "start": 1, "end": 2}]} for i in range(1024)]
    result = _screen(tmp_path, base, head, claims)
    assert len(result["claims"]) == 1024
    assert result["summary"]["owners_checked"] == 1
    assert not result.get("_meta", {}).get("cacheable", False)
    assert result["review_groups"] == [{"target": "fees.py:fee", "ids": [q["id"] for q in claims]}]
    rc, lines = _invoke("--claims", str(tmp_path / "claims.json"))
    assert rc == 0 and "id1023" in lines


def test_claims_decorated_python_uses_the_indexed_span_and_full_declaration(tmp_path, monkeypatch):
    decorated = "@logged\n@cached(1)\ndef fee():\n    return 3\n"
    method = "class Pricing:\n    @staticmethod\n    def rate():\n        return 2\n"
    plain = "def fee():\n    return 3\n"
    exported = "export\nfunction fee() { return 3; }\n"
    base, head = _claim_pair(
        tmp_path,
        monkeypatch,
        {"fees.py": decorated, "model.py": method, "same.py": decorated, "plain.py": plain, "fees.ts": exported},
        {
            "fees.py": decorated.replace("@cached(1)", "@cached(2)"),
            "model.py": method.replace("return 2", "return 4"),
            "plain.py": plain.replace("return 3", "return 4"),
            "fees.ts": exported.replace("return 3", "return 4"),
        },
    )

    def claim(path, line):
        return {"id": path, "citations": [{"path": path, "start": line, "end": line}]}

    changed = [claim("fees.py", 1), claim("model.py", 4), claim("plain.py", 2), claim("fees.ts", 2)]
    result = _screen(tmp_path, base, head, changed)
    assert [row["citations"][0]["reason"] for row in result["claims"]] == ["owner_changed"] * 4
    assert result["summary"]["partial_success"] is False
    same = _screen(tmp_path, base, head, [claim("same.py", 4)])
    assert same["claims"][0]["state"] == "unchanged_inputs"
    assert same["summary"]["partial_success"] is False


def test_claims_decline_shadowed_calls_and_ignore_sibling_on_same_line(tmp_path, monkeypatch):
    py = "def helper(): return 111\ndef run(helper): return helper()\ndef caller(): return helper()\n"
    js = "function helper(){ return 111 }\nfunction run(helper){ return helper() }\nfunction caller(){ return helper() }\n"
    sib = "function run(){\n return 0};function other(){return 111}\n"
    files = {"ops.py": py, "ops.ts": js, "sib.ts": sib}
    base, head = _claim_pair(tmp_path, monkeypatch, files, {p: s.replace("111", "222") for p, s in files.items()})
    calls = [(p, i) for p in ("ops.py", "ops.ts") for i in [2, 3]] + [("sib.ts", 1)]
    claims = [{"id": str(j), "citations": [dict(path=p, start=i, end=i)]} for j, (p, i) in enumerate(calls)]
    result = _screen(tmp_path, base, head, claims)
    assert [r["state"] for r in result["claims"]] == ["unknown", "review", "unknown", "review", "unknown"]


def test_revision_blobs_bound_path_versions_and_reject_git_diagnostics(tmp_path, monkeypatch):
    import subprocess

    import pytest

    from roam.git_utils import read_revision_blobs

    rev = "a" * 40
    oid = "b" * 40
    paths = [f"{n}.py" for n in range(17)]
    headers = (f"{rev} commit 100\n" * 2 + f"{oid} blob 2097152\n" * 34).encode()
    calls = []

    def mock_run(args, **kwargs):
        calls.append(args[-1])
        return subprocess.CompletedProcess(args, 0, stdout=headers, stderr=b"")

    monkeypatch.setattr(subprocess, "run", mock_run)
    with pytest.raises(ValueError, match="32 MiB"):
        read_revision_blobs(tmp_path, rev, rev, paths)
    assert calls == ["--batch-check"]
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=headers, stderr=b"failed object read"),
    )
    with pytest.raises(ValueError, match="diagnostic"):
        read_revision_blobs(tmp_path, rev, rev, paths)


def test_claims_disclose_missing_php_context_and_require_recorded_blob(tmp_path, monkeypatch):
    import subprocess

    owner = "<?php\nnamespace Demo;\nclass Cart {\n function total() { return Price::get(); }\n}\n"
    old = "<?php\nnamespace Demo;\nclass Price {\n public static function get() { return 7; }\n}\n"
    base, head = _claim_pair(
        tmp_path, monkeypatch, {"Cart.php": owner, "Price.php": old}, {"Price.php": old.replace("7", "8")}
    )
    blob = subprocess.check_output(["git", "rev-parse", base + ":Cart.php"]).decode().strip()
    c = {"path": "Cart.php", "start": 4, "end": 4, "base_blob": blob}
    claims = [{"id": "ok", "citations": [c]}, {"id": "stale", "citations": [dict(c, base_blob="a" * 40)]}]
    narrow = _screen(tmp_path, base, head, claims)
    assert narrow["summary"]["partial_success"] is True
    assert narrow["claims"][1]["citations"][0]["reason"] == "base_blob_mismatch"
    assert narrow["context_hints"] == [{"target": r"Demo\Price\get", "ids": ["ok"]}]
    wider = _screen(tmp_path, base, head, claims, ["Price.php"])
    assert wider["claims"][0]["state"] == "review"
    assert wider["claims"][1]["state"] == "unknown"
    assert not wider["context_hints"]
    assert wider["review_groups"] == [{"target": r"Price.php:Demo\Price\get", "ids": ["ok"]}]


def test_claims_missing_php_helper_is_visible_before_widening_context(tmp_path, monkeypatch):
    header = "<?php\nnamespace Demo;\n"
    owner = (
        header
        + """class Cart {
 function total() { return $this->amount(); }
 function amount() { return $this->tax(); }
 function tax() { return Price::get(); }
 function sibling() { return Other::get(); }
 function tooFar() { return $this->total(); }
}
"""
    )
    price = header + "class Price {\n public static function get() { return 7; }\n}\n"
    base, head = _claim_pair(
        tmp_path, monkeypatch, {"Cart.php": owner, "Price.php": price}, {"Price.php": price.replace("7", "8")}
    )
    total = {"path": "Cart.php", "start": 4, "end": 4}
    amount = dict(total, start=5, end=5)
    claims = [{"id": "b", "citations": [amount, total]}, {"id": "a", "citations": [total, total]}]
    narrow = _screen(tmp_path, base, head, claims)
    summary = narrow["summary"]
    assert summary["partial_success"] is True
    assert summary["unchanged_inputs"] == summary["context_claims"] == summary["indirect_only_claims"] == 2
    assert narrow["context_hints"] == [{"target": r"Demo\Price\get", "ids": ["a", "b"]}]
    assert "only via helpers" in summary["verdict"]
    assert [r["unresolved_php_context"] for r in narrow["claims"]] == ["indirect_only", "indirect_only"]
    stale = dict(total, base_blob="a" * 40)
    far = dict(total, start=8, end=8)
    control = _screen(tmp_path, base, head, [{"id": "other", "citations": [stale, far]}])
    assert not control["context_hints"]
    assert control["summary"]["unknown"] == 1
    wider = _screen(tmp_path, base, head, claims, ["Price.php"])
    assert wider["summary"]["review"] == 2
    assert wider["summary"]["partial_success"] is False
    assert wider["summary"]["context_claims"] == 0
    assert wider["review_groups"] == [{"target": r"Price.php:Demo\Price\get", "ids": ["b", "a"]}]


def test_claims_context_ranks_distinct_claims_and_counts_omitted(tmp_path, monkeypatch):
    calls = " ".join(f"A{i}::get();" for i in range(21))
    cart = (
        "<?php\nnamespace Demo;\nclass Cart {\n"
        f" function low() {{ {calls} }}\n"
        " function high() { return Z::get(); }\n}\n"
    )
    base, head = _claim_pair(tmp_path, monkeypatch, {"Cart.php": cart}, {"other": "changed"})
    low = {"path": "Cart.php", "start": 4, "end": 4}
    high = dict(low, start=5, end=5)
    claims = [{"id": "x", "citations": [low] * 4}, {"id": "a", "citations": [high]}, {"id": "z", "citations": [high]}]
    narrow = _screen(tmp_path, base, head, claims)
    assert narrow["context_hints"][0] == {"target": r"Demo\Z\get", "ids": ["a", "z"]}
    assert len(narrow["context_hints"]) == 20
    assert narrow["summary"]["context_hints_omitted"] == 2
    assert narrow["summary"]["context_claims"] == 3
    assert narrow["summary"]["indirect_only_claims"] == 0
    assert narrow["summary"]["context_search_limited"] is False
    rc, text = _invoke("--claims", str(tmp_path / "claims.json"))
    assert rc == 0
    assert "2 additional PHP targets omitted" in text
    assert "x  unchanged_inputs  unresolved PHP context (direct)" in text


def test_claims_context_keeps_revisions_separate_and_bounds_cycles():
    from types import SimpleNamespace

    from roam.commands.cmd_evidence_diff import _claim_context

    a, b, c = [(f"{n}.php", n) for n in "abc"]
    old = SimpleNamespace(calls={a: {b}, b: {a}}, pending={b: {"X"}})
    new = SimpleNamespace(calls={b: {c}}, pending={a: {"Y"}, c: {"Z"}})
    hints, exposure, summary = _claim_context({a: {"one"}, b: {"two"}}, old, new)
    assert hints == [
        {"target": "X", "ids": ["one", "two"]},
        {"target": "Y", "ids": ["one"]},
        {"target": "Z", "ids": ["two"]},
    ]
    assert exposure == {"one": "direct", "two": "direct"}
    assert summary["indirect_only_claims"] == 0
    assert summary["context_search_limited"] is False


def test_claims_cut_context_search_discloses_partial_result(tmp_path, monkeypatch):
    from roam.commands import cmd_evidence_diff

    monkeypatch.setattr(cmd_evidence_diff, "_CLAIM_CONTEXT_BUDGET", 1)
    cart = """<?php
namespace Demo;
class Cart {
 function total() { return $this->amount() + $this->tax(); }
 function amount() { return 3; }
 function tax() { return 2; }
}
"""
    base, head = _claim_pair(tmp_path, monkeypatch, {"Cart.php": cart}, {"other": "changed"})
    row = {"path": "Cart.php", "start": 4, "end": 4}
    summary = _screen(tmp_path, base, head, [{"id": "a", "citations": [row]}])["summary"]
    assert summary["partial_success"] is True
    assert summary["context_search_limited"] is True
    assert "context search limited" in summary["verdict"]


def test_claims_cut_never_relabels_direct_context_as_indirect(monkeypatch):
    from types import SimpleNamespace

    from roam.commands import cmd_evidence_diff as cmd

    a, b, d = [(f"{n}.php", n) for n in "abd"]
    old = SimpleNamespace(calls={b: {a, d}}, pending={b: {"DIRECT"}, d: {"LATER"}})
    new = SimpleNamespace(calls={b: {d}}, pending={d: {"INDIRECT"}})
    for budget in (2, 3, 10):
        monkeypatch.setattr(cmd, "_CLAIM_CONTEXT_BUDGET", budget)
        for graphs in ((old, new), (new, old)):
            _, exposure, summary = cmd._claim_context({b: {"one"}}, *graphs)
            assert exposure == {"one": "direct"}
            assert summary["indirect_only_claims"] == 0
            _, exposure, summary = cmd._claim_context({b: {"one"}, d: {"two"}}, *graphs)
            assert exposure == {"one": "direct", "two": "direct"}
            assert summary["indirect_only_claims"] == 0
            assert summary["context_search_limited"] is (budget < 10)


def _expand_claims(tmp_path, base, head, claims, limit=1, **extra):
    manifest = _write_packet(tmp_path / "claims.json", {"base": base, "head": head, "claims": claims, **extra})
    rc, out = _invoke("--claims", str(manifest), "--changed-context", str(limit), json_mode=True)
    assert rc == 0, out
    return _json.loads(out)


def test_changed_context_selects_shared_method_by_identity_and_keeps_stale_citations_out(tmp_path, monkeypatch):
    header = "<?php\nnamespace Demo;\n"
    owner = (
        header
        + """class Cart {
 function price() { return $this->amount(); }
 function amount() { return Rate::get(); }
 function tax() { return Tax::get(); }
}
"""
    )
    rate = header + "class Rate {\n public static function get() { return 7; }\n}\n"
    tax = rate.replace("Rate", "Tax")
    other = rate.replace("Demo", "Other")
    files = {"Z rules.php": rate, "A.php": tax, "B.php": other}
    base, head = _claim_pair(
        tmp_path, monkeypatch, {"Cart.php": owner, **files}, {k: v.replace("7", "8") for k, v in files.items()}
    )
    # The checked-out file is not part of this comparison.
    (tmp_path / "Z rules.php").write_text("<?php", encoding="utf-8")
    cite = {"path": "Cart.php", "start": 4, "end": 4}
    levy = dict(cite, start=6, end=6)
    claims = [
        {"id": "tax", "citations": [levy] * 5},
        {"id": "a", "citations": [cite]},
        {"id": "b", "citations": [cite]},
        {"id": "stale", "citations": [dict(levy, base_blob="a" * 40)]},
    ]
    first = _expand_claims(tmp_path, base, head, claims)
    manual = _screen(tmp_path, base, head, claims, ["Z rules.php"])
    for key in ("claims", "context_hints", "review_groups", "files"):
        assert first[key] == manual[key]
    plan = first["changed_context"]
    assert plan["selected"] == ["Z rules.php"]
    assert plan["candidates"] == 3 and plan["matching_files"] == 2
    assert plan["omitted"] == 1
    assert first["summary"]["partial_success"] is True
    assert first["review_groups"] == [{"target": r"Z rules.php:Demo\Rate\get", "ids": ["a", "b"]}]
    assert first["claims"][-1]["citations"][0]["reason"] == "base_blob_mismatch"
    both = _expand_claims(tmp_path, base, head, claims[:-1], 2)
    assert both["summary"]["review"] == 3
    assert not both["summary"]["partial_success"]
    assert both["changed_context"]["selected"] == ["Z rules.php", "A.php"]
    rc, text = _invoke("--claims", str(tmp_path / "claims.json"), "--changed-context", "1")
    assert rc == 0 and "Z rules.php" in text and "1 matching" in text
    assert not (tmp_path / ".roam/index.db").exists()


def test_changed_context_does_not_guess_ambiguous_names_or_drop_direct_reviews(tmp_path, monkeypatch):
    header = "<?php\nnamespace Demo;\n"
    cart = header + "class Cart {\n function run() { return Rate::get(); }\n function other() {return 1;}\n}\n"
    rate = header + "class Rate {\n public static function get() { return 7; }\n}\n"
    before = {"Cart.php": cart, "first.php": rate, "second.php": rate}
    base, head = _claim_pair(
        tmp_path, monkeypatch, before, {p: v.replace("7", "9").replace("1", "3") for p, v in before.items()}
    )
    rows = [{"id": str(i), "citations": [dict(path="Cart.php", start=i, end=i)]} for i in [4, 5]]
    data = _expand_claims(tmp_path, base, head, rows)
    assert data["changed_context"]["selected"] == []
    assert data["changed_context"]["ambiguous_targets"] == 1
    assert data["summary"]["partial_success"] is True
    assert data["review_groups"] == [{"target": r"Cart.php:Demo\Cart\other", "ids": ["5"]}]
    from roam.commands import cmd_evidence_diff as cmd

    monkeypatch.setattr(cmd, "_CHANGED_CONTEXT_MAX_FILES", 1)
    limited = _expand_claims(tmp_path, base, head, rows)
    assert limited["changed_context"]["state"] == "file_limit"
    assert limited["changed_context"]["candidates"] == 2
    assert limited["review_groups"] == data["review_groups"]
    assert "file_limit" in limited["summary"]["verdict"]


def test_changed_context_uses_hidden_target_and_discloses_unparsed_candidate(tmp_path, monkeypatch):
    header = "<?php\nnamespace Demo;\n"
    missing = " ".join(f"A{i}::get();" for i in range(24))
    cart = header + "class Cart {\n function run() { " + missing + " return ZZ::get(); }\n}\n"
    z = header + "class ZZ {\n public static function get() { return 7; }\n}\n"
    base, head = _claim_pair(
        tmp_path,
        monkeypatch,
        {"Cart.php": cart, "z.php": z},
        {"z.php": z.replace("7", "8"), "bad.php": "<?php function broken("},
    )
    rows = [{"id": "cart", "citations": [dict(path="Cart.php", start=4, end=4)]}]
    narrow = _screen(tmp_path, base, head, rows)
    assert all(r["target"] != r"Demo\ZZ\get" for r in narrow["context_hints"])
    result = _expand_claims(tmp_path, base, head, rows)
    assert result["changed_context"]["unexamined"] == ["bad.php"]
    assert result["summary"]["review"] == 1 and result["summary"]["partial_success"]
    assert result["summary"]["context_hints_omitted"] == 4


def test_compact_claim_indices_round_trip_both_group_orders(tmp_path, monkeypatch):
    header = "<?php\nnamespace Demo;\n"
    owner = header + "class Cart {\n function run() { return Missing::get() + 1; }\n}\n"
    base, head = _claim_pair(tmp_path, monkeypatch, {"Cart.php": owner}, {"Cart.php": owner.replace("+ 1", "+ 2")})
    claims = [{"id": cid * 80, "citations": [dict(path="Cart.php", start=4, end=4)]} for cid in "zba"]
    normal = _screen(tmp_path, base, head, claims)
    rc, out = _invoke("--claims", str(tmp_path / "claims.json"), "--compact-claims", json_mode=True)
    assert rc == 0
    data = _json.loads(out)
    assert data["claims"] == normal["claims"]
    assert data["summary"] == normal["summary"]
    assert data["group_id_format"] == "zero_based_claim_indices"
    for field in ("context_hints", "review_groups"):
        assert normal[field]
        for group, expected in zip(data[field], normal[field], strict=True):
            assert "ids" not in group
            assert group["target"] == expected["target"]
            assert [data["claims"][n]["id"] for n in group["claim_indices"]] == expected["ids"]


def test_mcp_claims_without_index_uses_pinned_objects_and_refuses_stdin(tmp_path, monkeypatch):
    from roam.mcp_server import roam_evidence_diff

    src = "<?php\nnamespace Demo;\nclass Cart {\n function run() { return Tax::get(); }\n}\n"
    tax = "<?php\nnamespace Demo;\nclass Tax {\n static function get() { return 1; }\n}\n"
    base, head = _claim_pair(
        tmp_path, monkeypatch, {"Cart.php": src, "Tax.php": tax}, {"Tax.php": tax.replace("1", "2")}
    )
    claims = [{"id": "total", "citations": [{"path": "Cart.php", "start": 4, "end": 4}]}]
    packet = _write_packet(tmp_path / "manifest.json", {"base": base, "head": head, "claims": claims})
    result = roam_evidence_diff(claims=str(packet), changed_context=1, compact_claims=True)
    assert result["summary"]["review"] == 1, result
    assert result["review_groups"][0]["claim_indices"] == [0]
    assert not (tmp_path / ".roam/index.db").exists()
    assert roam_evidence_diff(claims="-")["error_code"] == "USAGE_ERROR"
    assert roam_evidence_diff(old_path="a", claims=str(packet))["error_code"] == "USAGE_ERROR"


def test_changed_context_scan_failure_keeps_base_results(tmp_path, monkeypatch):
    from roam.commands import cmd_evidence_diff as cmd

    def fail(*args):
        raise OSError("listing unavailable")

    original = "<?php\nnamespace Demo;\nclass Order {\n function run() { return Tax::get() + 1; }\n}\n"
    base, head = _claim_pair(tmp_path, monkeypatch, {"order.php": original}, {"order.php": original.replace("1", "2")})
    rows = [{"id": "order", "citations": [dict(path="order.php", start=4, end=4)]}]
    narrow = _screen(tmp_path, base, head, rows)
    monkeypatch.setattr(cmd, "_changed_php_paths", fail)
    extra = _expand_claims(tmp_path, base, head, rows)
    assert extra["claims"] == narrow["claims"]
    assert extra["summary"]["review"] == 1
    assert extra["changed_context"]["state"] == "unavailable"
    assert extra["summary"]["partial_success"] is True
    assert extra["summary"]["git_processes"] is None
    assert "unavailable" in extra["summary"]["verdict"]


def test_changed_context_unchanged_inputs_skip_listing_and_validate_options(tmp_path, monkeypatch):
    original = "<?php\nnamespace Demo;\nclass Cart {\n function run() { return 1; }\n}\n"
    base, head = _claim_pair(tmp_path, monkeypatch, {"cart.php": original}, {"other.txt": "x"})
    rows = [{"id": "cart", "citations": [dict(path="cart.php", start=4, end=4)]}]
    data = _expand_claims(tmp_path, base, head, rows)
    assert data["changed_context"]["state"] == "no_targets"
    assert data["summary"]["git_processes"] == 2 and not data["summary"]["partial_success"]
    assert data["summary"]["unchanged_inputs"] == 1
    for args in (
        ["--changed-context", "1"],
        ["--changed-context", "33"],
        ["--compact-claims"],
        ["--claims", str(tmp_path / "claims.json"), "--compact-claims"],
    ):
        assert _invoke(*args)[0] == 2


def test_changed_context_never_manufactures_a_unique_callee_across_snapshots(tmp_path, monkeypatch):
    header = "<?php\nnamespace Demo;\n"
    owner = header + "class Cart {\n function run() { return Tax::get(); }\n}\n"
    tax = header + "class Tax {\n static function get() { return 7; }\n}\n"
    base, head = _claim_pair(
        tmp_path,
        monkeypatch,
        {"Cart.php": owner, "a.php": tax, "b.php": tax},
        {"a.php": tax.replace("7", "8"), "b.php": tax.replace("get", "other")},
    )
    claims = [{"id": "total", "citations": [dict(path="Cart.php", start=4, end=4)]}]
    result = _expand_claims(tmp_path, base, head, claims)
    assert not result["review_groups"]
    assert result["changed_context"]["ambiguous_targets"] == 1
    assert result["summary"]["unresolved_php_targets"] == 1
    assert result["summary"]["partial_success"]


def test_changed_context_single_path_cannot_stand_in_for_a_move(tmp_path, monkeypatch):
    header = "<?php\nnamespace Demo;\n"
    owner = header + "class Cart {\n function run() { return Tax::get(); }\n}\n"
    tax = header + "class Tax {\n static function get() { return 7; }\n}\n"
    blank = header + "class EmptyClass {}\n"
    base, head = _claim_pair(
        tmp_path, monkeypatch, {"Cart.php": owner, "a.php": tax, "b.php": blank}, {"a.php": blank, "b.php": tax}
    )
    claims = [{"id": "total", "citations": [dict(path="Cart.php", start=4, end=4)]}]
    result = _expand_claims(tmp_path, base, head, claims)
    assert not result["review_groups"]
    assert result["changed_context"]["unpaired_targets"] == 1
    assert result["summary"]["unresolved_php_targets"] == 1
    assert result["summary"]["partial_success"]
