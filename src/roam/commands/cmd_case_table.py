"""Propose pre-change known-answer cases from input partitions or helper calls.

Displaces manually reading branch comparisons, multiplying input values, and
searching tests/callers with grep. Unlike invariants (implicit contracts),
path-coverage (graph paths), test-gaps (symbol priorities), and calc-golden
(recorded value replay), this command proposes an input table for review.
SARIF is deliberately NOT emitted: proposed cases are not code violations.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import sqlite3
from collections import Counter
from pathlib import Path

import click

from roam.capability import roam_capability
from roam.commands.case_table_analysis import (
    MAX_CASE_BYTES,
    UNKNOWN,
    bind_call,
    combinations,
    dimensions,
    js_model,
    outcome,
    python_model,
)
from roam.commands.changed_files import is_test_file
from roam.commands.resolve import ensure_index, find_symbol_with_alternatives
from roam.db.connection import find_project_root, open_db
from roam.db.edge_kinds import CALL_EDGE_KINDS
from roam.output.formatter import json_envelope, to_json

SUPPORTED = {"python", "javascript", "typescript", "tsx", "vue", "svelte"}


def _foxpro_method(source, packed, symbol):
    """Confirm an indexed method against the same memo bytes used for its digest."""
    from dataclasses import asdict

    from roam.languages.foxpro_lang import FoxProMethodIndex

    if symbol["kind"] != "method":
        raise ValueError("Choose a qualified FoxPro method inside the form or class library")
    method = FoxProMethodIndex(packed, str(source)).by_name(symbol["qualified_name"])
    if method is None or method.qualified_name != symbol["qualified_name"]:
        raise ValueError("Resolve one decoded FoxPro method in a complete table and memo pair")
    if method.synthetic_line != symbol["line_start"]:
        raise ValueError("FoxPro method location differs from the index. Refresh and rerun cases")
    return asdict(method)


def _bind_cases(conn, document, symbol):
    from roam.db.connection import batched_in
    from roam.index.incremental import file_hash
    from roam.index.parser import FOXPRO_MEMO_SUFFIXES, _pack_scx_sct

    target = document["target"]
    path, _, name = target.rpartition(":")
    if not path or not name or (symbol is not None and target != symbol):
        raise ValueError("Use the same exact path:symbol for the command and cases")
    matches = conn.execute(
        "SELECT f.hash, s.line_start, s.kind, s.qualified_name FROM symbols s JOIN files f ON f.id=s.file_id "
        "WHERE f.path=? AND (s.name=? OR s.qualified_name=?) LIMIT 2",
        (path, name, name),
    ).fetchall()
    if len(matches) != 1:
        raise ValueError("Resolve one indexed definition by exact repository path and name")
    root = find_project_root().resolve()
    dependencies = document.get("dependencies", {})
    if path in dependencies:
        raise ValueError("List the target once, outside dependencies")
    indexed = {path: matches[0]["hash"]}
    if dependencies:
        for row in batched_in(conn, "SELECT path, hash FROM files WHERE path IN ({ph})", list(dependencies)):
            indexed[row["path"]] = row["hash"]
    location = {"line": matches[0]["line_start"]}
    for filename, digest in [(path, document["sha256"]), *dependencies.items()]:
        if indexed.get(filename) != digest:
            raise ValueError("Source differs from index or supplied SHA-256. Refresh and rerun cases")
        source = (root / filename).resolve()
        if not source.is_relative_to(root) or not source.is_file():
            raise ValueError("Source unavailable or changed. Refresh and rerun cases")
        if Path(filename).suffix.lower() in FOXPRO_MEMO_SUFFIXES:
            if source != root / filename:
                raise ValueError("Use the indexed FoxPro table and memo in their original directory")
            table = source.read_bytes()
            packed = _pack_scx_sct(source, table, report=False)
            if len(packed) <= len(table) + 4 or hashlib.sha256(packed).hexdigest() != digest:
                raise ValueError("Check for a unique, unchanged FoxPro memo companion. Refresh and rerun cases")
            if filename == path:
                location.update(line_kind="synthetic", foxpro_method=_foxpro_method(source, packed, matches[0]))
        elif file_hash(source) != digest:
            raise ValueError("Source unavailable or changed. Refresh and rerun cases")
    return location


def _emit_counts(ctx, command, summary, counts):
    """Keep the CLI artifact independent of the project, clock and automatic sidecars."""
    from roam.output.formatter import aggregate_envelope

    summary["mode"] = "paired_counts"
    if not (ctx.obj or {}).get("json"):
        click.echo(f"VERDICT: {summary['verdict']}")
        for name, items in counts.items():
            click.echo(f"{name}: {json.dumps(items, sort_keys=True)}")
        return
    click.echo(to_json(aggregate_envelope(command, summary, counts)))


def _translation_verdict(plan):
    remaining = len(plan["remaining"])
    if not remaining:
        return "Every candidate conflicts with a supplied answer. Review the reference and predictions"
    if remaining == 1:
        return "One candidate fits the supplied answers"
    if not plan["minimum"]:
        return f"{remaining} candidates still agree. Add distinguishing inputs"
    minimum = plan["minimum"]
    pairs = plan["separable_pairs"]
    ties = plan["tied_pairs"]
    batch = "1 check separates" if minimum == 1 else f"{minimum} checks separate"
    verdict = f"{remaining} candidates remain. {batch} {pairs} {'pair' if pairs == 1 else 'pairs'} at minimum"
    if ties:
        verdict += f", with {ties} {'pair' if ties == 1 else 'pairs'} still tied"
    challenge = plan.get("challenge_minimum")
    if challenge and challenge < minimum:
        tests = "1 check challenges" if challenge == 1 else f"{challenge} checks challenge"
        verdict += f". {tests} the current result against all distinguishable alternatives"
    return verdict


def _check_verdict(checks):
    scope = "direct and probe" if "observed" in checks else "direct"
    if checks["minimum_extra"] is None:
        return f"No {scope} comparisons on selected fields"
    return f"{checks['hidden']} hidden {scope} comparisons on selected fields"


def _history_verdict(pairs):
    if pairs["compared"]:
        text = f"{pairs['collapsed']} collapsed and {pairs['split']} split across {pairs['compared']}/{pairs['total']} history pairs"
    else:
        text = f"No comparable history pairs among {pairs['total']} same-key pairs"
    if pairs["value_rows"]:
        count, rows = pairs["value_mismatches"], pairs["value_rows"]
        text += f". {count} selected value mismatch{'es' if count != 1 else ''} in {rows} row{'s' if rows != 1 else ''}"
    for side in ("reference", "observed"):
        counts = pairs[side]
        if counts["compared"] and (counts["hidden"] or counts["compared"] != pairs["compared"]):
            text += f". {counts['different']}/{counts['compared']} {side} pairs differ, {counts['hidden']} hidden"
    return text


def _include_followups(summary, report):
    """Keep the next decision visible without leaking private IDs in counts mode."""
    counts = report["counts"]
    action = {
        "resolve_conflict": "Resolve conflicting repeats",
        "capture": "Capture missing results",
        "obtain_reference": "Obtain an independent answer and update reference_kind",
        "observe": "Inspect additional fields",
        "inspect": "Inspect differing results",
        "extend": "Try another action or observe more fields",
        "replay": "Replay the selected actions",
    }[report["next"]["kind"]]
    summary["verdict"] += (
        f". {action}. {counts['paired']}/{counts['planned_pairs']} follow-up pairs compared,"
        f" {counts['stable_cells']}/{counts['histories'] * counts['actions']} stable cells compared,"
        f" {counts['mismatched_cells']} differing"
    )
    if report["status"] not in {"conflict", "needs_results"} and counts["minimum_actions"]:
        summary["verdict"] += (
            f". Minimum replay for measured distinctions and discrepancies uses {counts['minimum_actions']}/{counts['actions']} actions"
        )
    if counts.get("extra_fields"):
        summary["verdict"] += f". Review {counts['extra_fields']} additional fields"
    if counts["unchallenged"]:
        summary["verdict"] += f". {counts['unchallenged']} alternatives remain indistinguishable on selected fields"
    if report["status"] != "compared":
        summary.update(status="incomplete", partial_success=True)
    summary["verdict"] += ". Rerun the full matrix after changes"


def _missing_evidence(groups):
    """Count each absent side independently. An explicit JSON null is a value."""
    rows = groups["missing"]
    counts = {
        "missing_references": sum("reference" not in row for row in rows),
        "missing_observations": sum("observed" not in row for row in rows),
    }
    labels = []
    for key, count in counts.items():
        if count:
            label = key.removeprefix("missing_")
            labels.append(f"{count} missing {label[:-1] if count == 1 else label}")
    return counts, ", ".join(labels)


def _membership_summary(summary, report):
    unknown = report["unknown"]
    left, right = report["reference_true"], report["observed_true"]
    hidden = None if unknown else left == right and report["different_members"] > 0
    summary["equal_counts_different_members"] = hidden
    if unknown:
        summary.update(status="incomplete", partial_success=True)
        label = f"Membership incomplete ({unknown} unknown)"
    elif hidden:
        label = f"Equal counts ({left} vs {right}) hide {report['different_members']} different members"
    else:
        label = f"Membership {left} vs {right}"
    violations, compared = report["violations"], report["compared"]
    summary["verdict"] += (
        f". {label}. {report['reference_only']} reference-only, {report['observed_only']} observed-only, "
        f"{violations} rule violation{'s' if violations != 1 else ''} on "
        f"{compared} complete pair{'s' if compared != 1 else ''}"
    )
    if "same_decision_different_evidence" in report:
        hidden = report["same_decision_different_evidence"]
        summary["verdict"] += (
            f". {hidden} pair{'s' if hidden != 1 else ''} with the same decision and different evidence"
        )


def _sequence_verdict(report):
    counts = report["counts"]
    return (
        f". Compared {counts['compared']} array pairs. Differences by order only {counts['order_only']}, "
        f"multiplicity {counts['multiplicity_only']}, distinct values {counts['different_values']}. "
        f"Array type mismatches {counts['type_mismatch']}"
    )


def _case_counts(
    ctx, command, groups, probe, checks, state, plan, followups, membership, *, sequences=None, receipt_matched=False
):
    """Build only fixed names and aggregate values. Never project a full case report."""
    from roam.db.freshness import query_index_freshness

    freshness = query_index_freshness()
    index = freshness.state if freshness is not None and not freshness.skipped else "unknown"
    compared = len(groups["different"]) + len(groups["equal"])
    missing = len(groups["missing"])
    missing_counts, missing_label = _missing_evidence(groups)
    pending = probe["pending"] if probe else 0
    incomplete = bool(missing or pending or index != "fresh" or (plan and plan["status"] != "one_remaining"))
    differences = len(groups["different"])
    verdict = (
        f"{differences} difference{'s' if differences != 1 else ''} in {compared}/{compared + missing} supplied pairs"
    )
    if not compared:
        verdict = f"No complete reference comparisons in {missing} supplied rows"
    if missing or pending or index != "fresh":
        detail = f"{missing_label}, " if missing_label else ""
        verdict += f". Incomplete ({detail}{pending} pending, index {index})"
    summary = {
        "status": "incomplete" if incomplete else "compared",
        "partial_success": incomplete,
        "index_state": index,
        "total": compared + missing,
        "compared": compared,
        "missing": missing,
        **missing_counts,
        "differences": differences,
        "equal": len(groups["equal"]),
    }

    def per_side(report, keys, sides=("reference", "observed")):
        return {s: {k: report[s][k] for k in keys} for s in sides if s in report}

    counts = {}
    if sequences:
        counts["sequences"] = sequences["counts"]
        verdict += _sequence_verdict(sequences)
    if plan:
        keys = (
            "candidates",
            "answered",
            "unanswered",
            "minimum",
            "separable_pairs",
            "tied_pairs",
            "challenge_minimum",
            "tied_to_observed",
        )
        counts["translations"] = {**{k: plan[k] for k in keys}, "remaining": len(plan["remaining"])}
        resilient = plan["resilient"]
        counts["translations"]["resilient"] = {
            "minimum_additional": resilient["minimum_additional"],
            "protected_pairs": resilient["protected_pairs"],
            "single_witness_pairs": len(resilient["single_witness_pairs"]),
        }
        if "least_cost" in plan:
            low = plan["least_cost"]
            counts["translations"]["least_cost"] = {
                "selected": len(low["selected_ids"]),
                "additional": len(low["resilient"]["additional_ids"]),
            }
        verdict += ". " + _translation_verdict(plan)
    if probe:
        counts["probe"] = {"pairs": probe["pairs"], "pending": pending, **per_side(probe, ("checked", "changed"))}
        if probe["observed"]["checked"]:
            verdict += f"; {probe['observed']['changed']}/{probe['observed']['checked']} observed probe pairs changed"
        else:
            verdict += "; no comparable observed probe pairs"
    if checks:
        counts["checks"] = per_side(checks, ("checked", "different", "hidden"), ("direct", "reference", "observed"))
        summary["hidden_comparisons"] = checks["hidden"]
        verdict += ". " + _check_verdict(checks)
    if state:
        keys = ("checked", "repeated_groups", "conflicting_groups", "minimum_mismatches")
        counts["state"] = {"groups": state["groups"], **per_side(state, keys)}
        for side in ("reference", "observed"):
            conflicts = state[side]["conflicting_groups"]
            if conflicts:
                verdict += f"; {conflicts} conflicting {side} group{'s' if conflicts != 1 else ''}"
        if pairs := state.get("history_pairs"):
            metrics = (
                "total",
                "compared",
                "missing",
                "collapsed",
                "split",
                "both_equal",
                "both_different",
                "value_rows",
                "value_mismatches",
            )
            counts["state"]["history_pairs"] = {
                **{k: pairs[k] for k in metrics},
                **per_side(pairs, ("compared", "different", "hidden")),
            }
            verdict += ". " + _history_verdict(pairs)
            if not pairs["compared"]:
                summary.update(status="incomplete", partial_success=True)
    summary["verdict"] = verdict
    if membership:
        counts["membership"] = membership
        _membership_summary(summary, membership)
    if followups:
        counts["followups"] = followups["counts"]
        _include_followups(summary, followups)
    if receipt_matched:
        summary["capture_receipt"] = "matched"
        summary["verdict"] += ". Capture receipt matched"
    return _emit_counts(ctx, command, summary, counts)


def _read_case_file(filename, label):
    path = Path(filename)
    try:
        if path.is_file() and path.stat().st_size <= MAX_CASE_BYTES:
            with path.open("rb") as stream:
                raw = stream.read(MAX_CASE_BYTES + 1)
            if len(raw) <= MAX_CASE_BYTES:
                return raw
    except OSError as exc:
        raise ValueError(f"Cannot read the local {label} file") from exc
    raise ValueError(f"Supply a local {label} file up to 1 MiB")


def _handover_status(ctx, decision):
    """Emit only fixed decision fields. Do not construct a detailed report first."""
    from roam.exit_codes import EXIT_GATE_FAILURE, EXIT_PARTIAL, EXIT_SUCCESS
    from roam.output.formatter import aggregate_envelope

    verdict, action, code = {
        "satisfied": ("Reviewed membership rule satisfied", "record_comparison", EXIT_SUCCESS),
        "different": ("Reviewed membership rule violated", "review_locally", EXIT_GATE_FAILURE),
        "unknown": ("Handover unverified. Recover evidence locally", "recover_evidence", EXIT_PARTIAL),
    }[decision]
    if (ctx.obj or {}).get("json"):
        summary = {
            "mode": "handover_status",
            "status": "incomplete" if decision == "unknown" else "compared",
            "partial_success": decision == "unknown",
            "decision": decision,
            "next_action": action,
            "verdict": verdict,
        }
        result = aggregate_envelope("case-table", summary, {})
        del result["counts"]
        click.echo(to_json(result))
    else:
        click.echo(f"VERDICT: {verdict}")
    ctx.exit(code)


def paired_report(
    ctx,
    command,
    cases,
    *,
    symbol=None,
    cap=256,
    counts_only=False,
    emit_test=False,
    runner_results=None,
    require_receipt=False,
    expect_capture_sha256=None,
    handover_status=None,
):
    """Three views of the same observations. Never execute a target or infer an oracle."""
    from roam.catalog.tasks import REVIEW_EXAMPLES
    from roam.commands.case_table_analysis import (
        case_probe,
        compare_case_pairs,
        field_checks,
        followup_plan,
        join_runner_results,
        membership_report,
        membership_test,
        read_case_pairs,
        sequence_report,
        state_groups,
        translation_plan,
    )
    from roam.db.freshness import StaleQueryIndexError
    from roam.graph.fingerprint import case_fingerprints, case_value

    options = ctx.obj or {}
    status_only = handover_status is not None
    if (counts_only or status_only) and options.get("select"):
        if status_only:
            raise click.UsageError("Use --handover-status without --select to retain the complete decision.")
        raise click.UsageError("Use --counts-only without --select to retain the complete aggregate report.")

    def emit(summary, **fields):
        # A local case document can contain private observations and free text.
        # The response collector runs before projection, even for an active PR bundle.
        envelope = json_envelope(
            command,
            summary=summary,
            budget=options.get("budget", 0),
            persist_response=False,
            allow_cache=False,
            **fields,
        )
        click.echo(to_json(envelope))

    receipt_error = {}
    try:
        allowed = {"cases", "counts_only"}
        if counts_only and command == "fingerprint":
            allowed.add("compact")
        if command == "case-table":
            allowed.update(
                ("symbol", "max_rows", "emit_test", "runner_results", "require_receipt", "expect_capture_sha256")
            )
        if status_only:
            allowed.add("handover_status")
            if (
                command != "case-table"
                or counts_only
                or emit_test
                or require_receipt
                or expect_capture_sha256 is None
                or not re.fullmatch("[0-9a-fA-F]{64}", handover_status)
            ):
                return _handover_status(ctx, "unknown")
        if require_receipt and not emit_test:
            raise ValueError("Use --require-receipt with --emit-test to generate a receipt-bound checker")
        if expect_capture_sha256 is not None and not re.fullmatch("[0-9a-fA-F]{64}", expect_capture_sha256):
            receipt_error["capture_receipt"] = "invalid"
            raise ValueError("Supply the expected capture SHA-256 as 64 hex digits")
        if emit_test and (counts_only or not options.get("json") or options.get("select")):
            raise ValueError("Use --emit-test with --json and a full --cases report")
        if cases is None:
            option = "--runner-results" if runner_results else "--emit-test" if emit_test else "--counts-only"
            if expect_capture_sha256 is not None:
                option = "--expect-capture-sha256"
            raise ValueError(f"Supply --cases with {option}")
        if any(
            ctx.get_parameter_source(k) == click.core.ParameterSource.COMMANDLINE for k in ctx.params.keys() - allowed
        ):
            raise ValueError("Use --cases separately from scanning, generation and topology options")
        raw = _read_case_file(cases, "JSON")
        document = read_case_pairs(raw.decode("utf-8-sig"), counts_only=counts_only)
        receipt = None
        if runner_results:
            reference, observed = runner_results
            captures = {
                "reference": _read_case_file(reference, "reference JSONL"),
                "observed": _read_case_file(observed, "observed JSONL"),
            }
            document, receipt = join_runner_results(document, hashlib.sha256(raw).hexdigest(), captures)
        # Direct captures retain their exact file bytes. A join has no paired file
        # on disk, so bind the compact UTF-8 serialization before mutating the doc.
        capture_digest = None
        if emit_test or expect_capture_sha256 is not None:
            payload = case_value(document).encode("utf-8") if receipt else raw
            capture_digest = hashlib.sha256(payload).hexdigest()
            if expect_capture_sha256 is not None and expect_capture_sha256.lower() != capture_digest:
                receipt_error["capture_receipt"] = "mismatch"
                raise ValueError("Capture receipt mismatch. Retrieve the current paired file from the producing job")
        review = REVIEW_EXAMPLES.get(document["task"])
        if not review:
            raise ValueError("Choose an algo task with a review example, such as accumulation, membership or groupby")
        if counts_only or status_only:
            from roam.commands.resolve import _existing_index_recovery_state
            from roam.db.connection import db_exists

            if not db_exists() or _existing_index_recovery_state():
                raise click.ClickException("Index unavailable")
        else:
            ensure_index()
        from roam.index.parser import memo_lookup_scope

        with open_db(readonly=True) as conn, memo_lookup_scope():
            location = _bind_cases(conn, document, symbol)
        rows = document.pop("cases")
        membership = membership_report(rows, document.get("membership"), counts_only=counts_only or status_only)
        if emit_test or status_only:
            test_document = document.copy()
            from roam.db.freshness import query_index_freshness

            if "membership" not in document or not membership or membership["unknown"]:
                raise ValueError("Test generation requires explicit membership keys and a complete population")
            freshness = query_index_freshness()
            if freshness is None or freshness.skipped or freshness.state != "fresh":
                raise ValueError("Refresh the index before generating a regression test")
            # Bind the reviewed population, rule, inputs and reference without loading
            # or executing a script from the job. The current observation can differ.
            checker = membership_test(test_document, rows, require_receipt=status_only or require_receipt)
            checker_sha256 = hashlib.sha256(checker.encode("utf-8")).hexdigest()
            if status_only:
                if checker_sha256 != handover_status.lower():
                    return _handover_status(ctx, "unknown")
                return _handover_status(ctx, "different" if membership["violations"] else "satisfied")
        plan = (
            translation_plan(document["alternatives"], rows, case_costs=document.pop("case_costs", None))
            if "alternatives" in document
            else None
        )
        alternatives = document.pop("alternatives", {})
        groups, contrast = compare_case_pairs(rows, find_contrast=not counts_only)
        sequences = sequence_report(groups, counts_only=counts_only)
        fingerprints = None if counts_only else case_fingerprints(rows)
        probe = None
        if "probe" in document:
            probe = case_probe(document["probe"], rows, proposal_cap=cap if command == "case-table" else None)
        checks = (
            field_checks(
                document["checks"],
                rows,
                probe,
                alternatives,
                # Both runners can finish with no captured IDs. Keep the plan and the missing sides.
                allow_empty="followups" in document or receipt is not None,
            )
            if "checks" in document
            else None
        )
        followups = followup_plan(document, rows, alternatives) if "followups" in document else None
        state = state_groups(document["state_key"], rows, document.get("checks")) if "state_key" in document else None
    except (OSError, ValueError, RecursionError, click.ClickException, sqlite3.Error) as exc:
        if status_only:
            return _handover_status(ctx, "unknown")
        if counts_only:
            status, verdict, code = (
                "invalid_cases",
                "Review --cases, the comparison options and source binding locally",
                2,
            )
            if isinstance(exc, StaleQueryIndexError):
                status, verdict, code = "stale_index", "Run roam index to refresh the stale index", 1
            elif isinstance(exc, (click.ClickException, sqlite3.Error)):
                status, verdict, code = "index_unavailable", "Complete roam index before comparing cases", 1
            if receipt_error:
                verdict = f"Capture receipt {receipt_error['capture_receipt']}. Check the producing job"
            _emit_counts(
                ctx, command, {"verdict": verdict, "status": status, "partial_success": True, **receipt_error}, {}
            )
            ctx.exit(code)
        if isinstance(exc, (click.ClickException, sqlite3.Error)):
            raise
        reason = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, UnicodeError) else type(exc).__name__
        summary = {
            "verdict": f"Cannot compare cases. {reason}",
            "status": "invalid_cases",
            "partial_success": True,
            **receipt_error,
        }
        if options.get("json"):
            emit(summary, rows=[])
        else:
            click.echo(f"VERDICT: {summary['verdict']}")
        ctx.exit(2)

    if counts_only:
        return _case_counts(
            ctx,
            command,
            groups,
            probe,
            checks,
            state,
            plan,
            followups,
            membership,
            sequences=sequences,
            receipt_matched=expect_capture_sha256 is not None,
        )
    different = len(groups["different"])
    missing = len(groups["missing"])
    missing_counts, missing_label = _missing_evidence(groups)
    omitted = max(len(rows) - cap, 0)
    compared = len(rows) - missing
    verdict = f"{different} difference{'s' if different != 1 else ''} in {compared}/{len(rows)} supplied pairs ({document['reference_kind']})"
    if not compared:
        verdict = f"No complete reference comparisons in {len(rows)} supplied rows ({document['reference_kind']})"
    if missing:
        verdict += f", {missing_label}"
    if omitted:
        verdict += f", {omitted} rows omitted"
    summary = {
        "verdict": verdict,
        "status": "incomplete" if missing else "compared",
        "mode": "paired_cases",
        "partial_success": bool(missing or omitted),
        "compared": compared,
        "total": len(rows),
        "differences": different,
        "equal": len(groups["equal"]),
        "missing": missing,
        **missing_counts,
        "omitted": omitted,
    }
    data = {
        **document,
        **location,
        "fingerprints": fingerprints,
        "definition": "Typed JSON on supplied inputs. Hashes bind the target and listed files. Reference and execution are caller-supplied.",
    }
    if sequences:
        data["sequence_report"] = sequences
        summary["verdict"] += _sequence_verdict(sequences)
    if membership:
        _membership_summary(summary, membership)
        data["membership_report"] = membership
    if receipt:
        data["runner_results"] = receipt
    if emit_test:
        data["regression_test"] = checker
        data["handover"] = {
            "checker_sha256": checker_sha256,
            "receipt_required": require_receipt,
            "capture_sha256": capture_digest,
            "serialization": "joined_compact_utf8" if receipt else "exact_file_bytes",
            "scope": "Paired file only. Confirm the current run independently before sharing the digest.",
        }
        if receipt:
            data["joined_cases"] = {**test_document, "cases": rows}
    if plan:
        data["translation_plan"] = plan
        summary["verdict"] += ". " + _translation_verdict(plan)
        if plan["status"] != "one_remaining":
            summary.update(status="incomplete", partial_success=True)
    if probe:
        data["probe_report"] = probe
        changes = ", ".join(
            f"{s} {probe[s]['changed']}/{probe[s]['checked']}" if probe[s]["checked"] else f"{s} unchecked"
            for s in ("observed", "reference")
        )
        summary["verdict"] += (
            f". {document['probe']['kind']} changes among checked pairs: {changes}"
            f" ({probe['pairs']} planned, pending inputs {probe['pending']})"
        )
        if probe["pending"]:
            summary.update(status="incomplete", partial_success=True)
    if checks:
        data["check_report"] = checks
        summary["hidden_comparisons"] = checks["hidden"]
        summary["verdict"] += ". " + _check_verdict(checks)
    if state:
        data["state_report"] = state
        for side in ("reference", "observed"):
            result = state[side]
            if result["conflicting_groups"]:
                summary["verdict"] += (
                    f". Using only the state key misses at least {result['minimum_mismatches']}"
                    f" of {result['checked']} {side} results"
                )
            elif result["checked"]:
                summary["verdict"] += f". No {side} conflicts in {result['repeated_groups']} repeated keys"
        if pairs := state.get("history_pairs"):
            summary["verdict"] += ". " + _history_verdict(pairs)
            if not pairs["compared"]:
                summary.update(status="incomplete", partial_success=True)
    if followups:
        data["followup_report"] = followups
        _include_followups(summary, followups)
    if command != "fingerprint":
        data.update(contrast=contrast, contrast_definition="Fewest changed top-level input fields, ties by case ID")
    if command == "algo":
        data["review"] = review
    if command == "case-table":
        display = groups["different"] + groups["missing"] + groups["equal"]
        if plan:
            order = {key: i for i, key in enumerate(plan["selected_ids"])}
            display.sort(key=lambda row: order.get(row["id"], len(order)))
        if followups:
            order = {key: i for i, key in enumerate(followups["next"]["ids"])}
            display.sort(key=lambda row: order.get(row["id"], len(order)))
        data["rows"] = display[:cap]
    if emit_test or expect_capture_sha256 is not None:
        matched = expect_capture_sha256 is not None
        summary["capture_receipt"] = "matched" if matched else "unverified"
        summary["verdict"] += ". Capture receipt matched" if matched else ". Capture receipt unverified"
    if options.get("json"):
        emit(summary, **data)
        return
    click.echo(f"VERDICT: {summary['verdict']}")
    click.echo(data["definition"])
    if method := location.get("foxpro_method"):
        click.echo(
            f"FoxPro {method['qualified_name']} at zero-based record {method['record_index']}, "
            f"procedure {method['procedure_index']} (synthetic line {location['line']})"
        )
        click.echo(f"Logical source SHA-256: {method['logical_source_sha256']}")
    if followups:
        click.echo(followups["definition"])
        step = followups["next"]
        if step["ids"]:
            click.echo(f"{step['kind']} {step.get('side', '')}".strip() + ": " + ", ".join(step["ids"]))
        if followups["unchallenged"]:
            click.echo("Indistinguishable alternatives: " + ", ".join(followups["unchallenged"]))
        if review_fields := followups["field_review"]:
            for key, label in (("add", "Review fields"), ("unstable", "Unstable fields")):
                if review_fields[key]:
                    click.echo(label + ": " + ", ".join(review_fields[key]))
            for option in review_fields["tradeoffs"]:
                if option["add"]:
                    click.echo("With " + ", ".join(option["add"]) + " replay: " + ", ".join(option["actions"]))
        if followups["selected_actions"]:
            click.echo("Replay actions: " + ", ".join(followups["selected_actions"]))
        click.echo("Follow-up plan SHA-256: " + followups["plan_sha256"])
    if plan:
        click.echo(plan["definition"])
        if plan["remaining"]:
            click.echo("Remaining candidates: " + ", ".join(plan["remaining"]))
        if plan["selected_ids"]:
            click.echo("Check next: " + ", ".join(plan["selected_ids"]))
            resilient = plan["resilient"]
            if resilient["additional_ids"]:
                click.echo("Extra checks if one result may be missing: " + ", ".join(resilient["additional_ids"]))
            click.echo(
                f"{resilient['protected_pairs']}/{plan['separable_pairs']} separable pairs stay distinct "
                "if any one check in the extended batch is lost."
            )
            for lone in resilient["single_witness_pairs"]:
                click.echo(f"Only {lone['id']} separates {lone['pair'][0]} from {lone['pair'][1]}.")
        if plan["challenge_ids"] and plan["challenge_ids"] != plan["selected_ids"]:
            click.echo("To challenge observed only: " + ", ".join(plan["challenge_ids"]))
        if "least_cost" in plan:
            low = plan["least_cost"]
            click.echo(f"Lowest supplied cost: {low['total_cost']} for {len(low['selected_ids'])} checks")
            if low["selected_ids"]:
                click.echo("Check at lowest cost: " + ", ".join(low["selected_ids"]))
            reserve = low["resilient"]
            if reserve["additional_ids"]:
                click.echo(
                    f"With reserves, total cost {reserve['total_cost']}. Add " + ", ".join(reserve["additional_ids"])
                )
            if low["challenge_ids"] and low["challenge_ids"] != low["selected_ids"]:
                click.echo(f"Challenge observed at cost {low['challenge_cost']}: " + ", ".join(low["challenge_ids"]))
        for names in plan["unresolved"]:
            click.echo("Still tied: " + ", ".join(names))
        for name, key in plan["rejected"].items():
            click.echo(f"{name} conflicts with the reference on {key}")
    if state:
        click.echo(state["definition"])
        if pairs := state.get("history_pairs"):
            click.echo(pairs["definition"])
            for kind in ("collapsed", "split"):
                if ids := pairs[kind + "_witness"]:
                    click.echo(f"{kind.capitalize()} on selected fields: {ids[0]} and {ids[1]}")
        for side in ("reference", "observed"):
            if witness := state[side]["witness"]:
                click.echo(f"Same state key, different {side} results for {witness[0]} and {witness[1]}")
    if checks:
        click.echo(checks["definition"])
        if checks["minimum_extra"]:
            click.echo("Additional fields: " + ", ".join(checks["minimum_extra"]))
        for channel in ("direct", "observed", "reference"):
            if witness := checks.get(channel, {}).get("witness"):
                click.echo(f"{channel}: {', '.join(witness['ids'])} differ on {', '.join(witness['fields'])}")
    if probe:
        click.echo(probe["review"])
        for step in probe.get("timeline", []):
            click.echo(
                f"Step {step['step']} ({', '.join(step['ids'])}): observed {step['observed']}, reference {step['reference']}"
            )
        if command == "fingerprint":
            click.echo(f"probe inputs: {probe['fingerprints']['inputs']}")
        for side in ("observed", "reference"):
            if witness := probe[side]["witness"]:
                click.echo(f"{side}: compare {witness[0]} with {witness[1]}")
            if command == "fingerprint" and probe["fingerprints"][side]:
                click.echo(f"probe {side}: {probe['fingerprints'][side]}")
        for proposal in probe.get("proposals", []):
            click.echo(f"Proposed input: {json.dumps(proposal, ensure_ascii=True)}")
        if probe.get("proposals_omitted"):
            click.echo(f"Proposals omitted: {probe['proposals_omitted']}")
    if command == "fingerprint":
        for side, stamp in (fingerprints or {}).items():
            click.echo(f"{side}: {stamp}")
    elif command == "algo":
        click.echo(review["question"])
        click.echo(review["observe"])
        if contrast:
            click.echo(
                f"Compare {contrast['difference']} with {contrast['control']} on {', '.join(contrast['changed_inputs'])}"
            )
    else:
        for row in data["rows"]:
            click.echo(f"{row['comparison']} {json.dumps(row, ensure_ascii=True)}")


def _model(source, line, language):
    return python_model(source, line) if language == "python" else js_model(source, line, language)


def build_table(conn, sym, root, cap, pairwise, call_sites):
    file = conn.execute("SELECT language FROM files WHERE id = ?", (sym["file_id"],)).fetchone()
    language = file["language"]
    if language not in SUPPORTED:
        return {"status": "unsupported_language", "language": language, "dimensions": [], "rows": [], "coverage": {}}
    try:
        source = (root / sym["file_path"]).read_text(encoding="utf-8")
        model = _model(source, sym["line_start"], language)
    except (OSError, UnicodeError, ValueError, SyntaxError) as exc:
        return {"status": "source_unavailable", "reason": str(exc), "dimensions": [], "rows": [], "coverage": {}}
    callers = conn.execute(
        "SELECT s.id, s.name, s.kind, s.line_start, s.line_end, f.path, f.language, e.line "
        "FROM edges e JOIN symbols s ON s.id=e.source_id JOIN files f ON f.id=s.file_id "
        "WHERE e.target_id=? AND e.kind IN (?, ?, ?, ?) ORDER BY f.path, e.line, s.id",
        (sym["id"], *CALL_EDGE_KINDS, "tested_by", "tested-by"),
    ).fetchall()
    observed, sites, unparsed = [], [], 0
    cache = {}
    seen = set()
    for caller in callers:
        key = caller["id"]
        if key in seen:
            continue
        seen.add(key)
        test = is_test_file(caller["path"])
        site = {
            "caller": caller["name"],
            "caller_kind": "test" if test else caller["kind"],
            "file": caller["path"],
            "line": caller["line"],
            "coverage": "unresolved_caller",
            "inputs": UNKNOWN,
        }
        try:
            path = caller["path"]
            # Anonymous callbacks may be indexed under <module>. Anchor them
            # to the call edge, never to the first line of the source file.
            anchor_line = caller["line"] if caller["kind"] == "module" else caller["line_start"]
            if not anchor_line or caller["language"] not in SUPPORTED:
                raise ValueError("Unsupported caller source")
            local_test_helper = (
                test
                and caller["kind"] == "module"
                and caller["language"] in {"javascript", "typescript", "tsx"}
                and path == sym["file_path"]
                and sym["kind"] == "function"
            )
            cache_key = (path, anchor_line, local_test_helper)
            if cache_key not in cache:
                text = (root / path).read_text(encoding="utf-8")
                if local_test_helper:
                    target = (sym["name"], sym["line_start"])
                    cache[cache_key] = js_model(text, anchor_line, caller["language"], module_target=target).calls
                else:
                    cache[cache_key] = _model(text, anchor_line, caller["language"]).calls
            calls = cache[cache_key]
            candidates = [c for c in calls if c[0] == sym["name"]]
            anchors = {c[4] for c in candidates if c[1] == caller["line"]}
            if not anchors and len({c[4] for c in candidates}) == 1:
                anchors = {c[4] for c in candidates}
            if not anchors:
                # An indexed alias can be recovered when its call line has a
                # single callee. Multiple receivers on one line remain unknown.
                anchors = {c[4] for c in calls if c[1] == caller["line"]}
            if len(anchors) != 1:
                unparsed += 1
                sites.append(site)
                continue
            matches = sorted((c for c in calls if c[4] in anchors), key=lambda c: c[1])
            for _, line, positional, keywords, _ in matches:
                call_site = dict(site, line=line, inputs=bind_call(model, positional, keywords))
                call_site["coverage"] = "test_call_observed" if test else "no_test_observed"
                sites.append(call_site)
                if test:
                    observed.append((call_site["inputs"], {"file": path, "line": line, "name": caller["name"]}))
            if matches:
                continue
        except (OSError, UnicodeError, ValueError, SyntaxError):
            unparsed += 1
        sites.append(site)
    dims = dimensions(model)
    examples = model.mapping_examples if all(d["values"] == [UNKNOWN] for d in dims) else []
    if call_sites:
        rows = sites[:cap]
        for row in rows:
            row["outcome"] = outcome(model.body, row["inputs"]) if row["inputs"] != UNKNOWN else {"kind": "unknown"}
            row["expected_answer"] = None
        total = len(sites)
        complete = None
        dims = [
            {
                "name": "caller_kind",
                "values": sorted({s["caller_kind"] for s in sites}),
                "source": "indexed_incoming_call_edges",
                "exhaustive": False,
            }
        ]
    elif examples:
        rows = [
            {
                "scenario": scenario,
                "inputs": {name: values.get(name, UNKNOWN) for name in model.parameters},
                "coverage": "no_test_observed",
                "tests": [],
                "outcome": UNKNOWN,
                "expected_answer": None,
            }
            for scenario, values in examples[:cap]
        ]
        total, complete = len(examples), None
        dims = [
            {
                "name": "scenario",
                "values": [s for s, _ in examples],
                "source": "mapping_loop_examples",
                "exhaustive": False,
            }
        ]
    else:
        indices, total, complete = combinations(dims, cap, pairwise)
        rows = []
        for index in indices:
            inputs = {d["name"]: d["values"][v] for d, v in zip(dims, index)}
            tests = [
                test
                for args, test in observed
                if json.dumps(args, sort_keys=True) == json.dumps(inputs, sort_keys=True)
                and all(not isinstance(v, dict) or v.get("kind") == "undefined" for v in args.values())
            ]
            rows.append(
                {
                    "inputs": inputs,
                    "coverage": "test_call_observed" if tests else "no_test_observed",
                    "tests": tests,
                    "outcome": outcome(model.body, inputs),
                    "expected_answer": None,
                }
            )
    covered = sum(r["coverage"] == "test_call_observed" for r in rows)
    truncated = total > len(rows) if not pairwise or call_sites or complete is None else complete is False
    return {
        "status": "ok",
        "language": language,
        "dimensions": dims,
        "rows": rows,
        "coverage": {
            "total_rows": total,
            "emitted_rows": len(rows),
            "test_call_observed": covered,
            "no_test_observed": len(rows) - covered,
            "truncated": truncated,
            "pairwise_complete": complete,
            "reduction": "none"
            if call_sites
            else "mapping_loop_examples"
            if examples
            else "pairwise"
            if pairwise
            else "none",
            "definition": "Static literal call arguments in indexed direct tests; not runtime branch coverage",
            "unparsed_callers": unparsed,
        },
        "caller_groups": dict(Counter(s["caller_kind"] for s in sites)),
        "caller_metric_definition": "Source call occurrences plus unresolved indexed caller placeholders, grouped by caller kind",
        "test_map": {
            "direct_tests": sorted({s["file"] for s in sites if s["coverage"] == "test_call_observed"}),
            "definition": "Indexed test-file calls with a resolved source occurrence",
        },
        "limitations": [
            "Review and fill expected_answer before changing code; current outcomes are not an independent oracle.",
            "OTHER and unknown partitions require concrete representatives; computed arguments and indirect tests stay unproven.",
            "Local annotations and comparisons supply candidate domains; imported enums, loops, switch/match, assignments and effects may remain unknown.",
        ],
    }


@roam_capability(
    name="case-table",
    category="reports",
    summary="Propose pre-change input cases and static test-call evidence",
    displaces=("manual_branch_enumeration", "grep_test_calls"),
    ai_safe=True,
    requires_index=True,
    mcp_expose=True,
    mcp_preset=("full",),
    side_effect=False,
    stale_sensitive=True,
    inputs=("symbol",),
    outputs=("dimensions", "rows", "coverage", "next_commands"),
)
@click.command("case-table")
@click.argument("symbol")
@click.option(
    "--counts-only",
    is_flag=True,
    help="With --cases and an existing index, aggregate up to 4096 direct pairs or 256 with analysis options (1 MiB).",
)
@click.option(
    "--cases", metavar="FILE", help="Compare paired reference and observed JSON values for an exact path:symbol."
)
@click.option(
    "--runner-results",
    nargs=2,
    metavar="REFERENCE.jsonl OBSERVED.jsonl",
    help="Join separate captures to an input-only --cases plan by ID and typed inputs (1 MiB per file and joined).",
)
@click.option("--max-rows", type=click.IntRange(1, 256), default=64, show_default=True, help="Cap emitted rows.")
@click.option(
    "--emit-test", is_flag=True, help="Include a standalone Python membership regression in the full JSON case report."
)
@click.option(
    "--require-receipt", is_flag=True, help="Require a separate expected capture SHA-256 in the emitted test."
)
@click.option(
    "--expect-capture-sha256", metavar="HEX", help="Check the paired capture against a separately retained SHA-256."
)
@click.option(
    "--handover-status",
    metavar="CHECKER_SHA256",
    help="Return only the reviewed membership decision. Supply the strict checker digest and --expect-capture-sha256.",
)
@click.option("--pairwise", is_flag=True, help="Cover input-value pairs without expanding the full product.")
@click.option("--call-sites", is_flag=True, help="Propose one property-check row per indexed helper call site.")
@click.pass_context
def case_table(
    ctx,
    symbol,
    max_rows,
    pairwise,
    call_sites,
    cases=None,
    counts_only=False,
    emit_test=False,
    runner_results=None,
    require_receipt=False,
    expect_capture_sha256=None,
    handover_status=None,
):
    """Propose a known-answer table for SYMBOL before editing code.

    Fill expected answers independently; static current returns are observations.
    Use --call-sites for a property required at every call of a helper.
    Add alternatives to a --cases document to plan the fewest checks that
    separate competing translations on the supplied inputs.
    Add followups and checks to select a repeatable set of actions across
    distinct histories and identify the next missing observation.

    With --runner-results each JSONL starts with side (reference or observed)
    and plan_sha256 (exact --cases bytes). Supply id, inputs and output per
    result, then exit_code 0 and rows (captured count) on the final line.
    Missing IDs stay unknown. Run both programs separately before comparison.

    Boolean pairs reveal equal counts with different members. Declare
    membership.key and membership.population to check a business identity.
    Use --emit-test with --json to include a standalone Python regression
    for a complete, explicitly scoped membership comparison. With
    --runner-results this also returns joined_cases for replay.

    Add --require-receipt to require a separately supplied SHA-256 at replay.
    --expect-capture-sha256 checks this comparison against exact --cases bytes
    or compact sorted UTF-8 joined_cases for runner results. A match establishes
    file identity only. Verify which run produced it independently.
    Use --handover-status with the approved strict checker SHA-256 and the
    current capture digest. Exit 0 means satisfied, 5 different, 6 unknown.
    """
    if (
        cases is not None
        or counts_only
        or emit_test
        or runner_results
        or require_receipt
        or expect_capture_sha256 is not None
        or handover_status is not None
    ):
        return paired_report(
            ctx,
            "case-table",
            cases,
            symbol=symbol,
            cap=max_rows,
            counts_only=counts_only,
            emit_test=emit_test,
            runner_results=runner_results,
            require_receipt=require_receipt,
            expect_capture_sha256=expect_capture_sha256,
            handover_status=handover_status,
        )
    ensure_index()
    with open_db(readonly=True) as conn:
        sym, alternatives = find_symbol_with_alternatives(conn, symbol)
        if sym is None:
            data = {"status": "symbol_not_found", "dimensions": [], "rows": [], "coverage": {}}
        else:
            data = build_table(conn, sym, find_project_root(), max_rows, pairwise, call_sites)
            data["symbol"] = {"name": sym["name"], "file": sym["file_path"], "line": sym["line_start"]}
            data["resolution"] = sym.get("_resolution_tier", "symbol")
            data["alternatives"] = [{"name": s["qualified_name"], "file": s["file_path"]} for s in alternatives]
    status = data.pop("status")
    coverage = data["coverage"]
    name = sym["name"] if sym else symbol
    degraded = bool(alternatives) if sym else False
    degraded = degraded or data.get("resolution") == "fuzzy"
    if status == "ok":
        verdict = f"{name}: {len(data['rows'])} proposed cases; {coverage['no_test_observed']} lack observed test calls"
        if coverage["truncated"]:
            verdict += f"; row cap reached ({len(data['rows'])} of {coverage['total_rows']} shown)"
        if coverage.get("unparsed_callers"):
            verdict += f"; {coverage['unparsed_callers']} caller sources unresolved"
        if coverage["reduction"] == "mapping_loop_examples":
            verdict += "; review example keys and record shapes, loop outcomes unknown"
        if degraded:
            verdict += "; review symbol resolution"
    else:
        verdict = f"{name}: {status.replace('_', ' ')}; no case table generated"
    quoted = shlex.quote(symbol)
    next_commands = [f"roam test-map {quoted}", f"roam context {quoted}"]
    data["next_commands"] = next_commands
    summary = {
        "verdict": verdict,
        "status": status,
        "partial_success": status != "ok"
        or degraded
        or bool(coverage.get("unparsed_callers"))
        or bool(coverage.get("truncated")),
        "mode": "call_sites" if call_sites else "input_dimensions",
        "next_commands": next_commands,
        "resolution": data.get("resolution", "unresolved"),
    }
    obj = ctx.obj or {}
    if obj.get("json"):
        click.echo(to_json(json_envelope("case-table", summary=summary, budget=obj.get("budget", 0), **data)))
        return
    click.echo(f"VERDICT: {verdict}")
    for dim in data["dimensions"]:
        click.echo(f"DIMENSION {dim['name']}: {json.dumps(dim['values'])}")
    for i, row in enumerate(data["rows"], 1):
        label = {"test_call_observed": "TEST CALL", "unresolved_caller": "UNRESOLVED CALLER"}.get(
            row["coverage"], "NO TEST OBSERVED"
        )
        context = f" {row['caller_kind']} {row['caller']} ({row['file']}:{row['line']})" if call_sites else ""
        click.echo(
            f"{i}. [{label}]{context} {json.dumps(row['inputs'])} -> {json.dumps(row['outcome'])}; expected: REVIEW"
        )
    click.echo("Coverage: static direct test calls; runtime execution and expected answers require review.")
    for command in next_commands:
        click.echo(f"Next: Run {command}")
