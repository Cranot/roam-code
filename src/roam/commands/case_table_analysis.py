"""Bounded, non-executing input partitions and static outcomes for case-table."""

from __future__ import annotations

import ast
import itertools
import json
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

UNKNOWN = {"kind": "unknown"}
OTHER = {"kind": "other"}


def _unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return obj


def _checked_float(text):
    value = float(text)
    if not math.isfinite(value) or Decimal(str(value)) != Decimal(text):
        raise ValueError("Use integer minor units or strings for exact decimals")
    return value


_COSTS = ("total_bytes", "encode_us", "decode_us", "peak_bytes")


def _trial_label(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}", value)


def _cost(value, minimum=0):
    return type(value) is int and minimum <= value <= 2**53 - 1


def _compression_row(trial, limits):
    columns = {"name", "context", "input_sha256", "decoded_sha256", "archive_bytes", "overhead", *_COSTS[1:]}
    if not isinstance(trial, dict) or set(trial) != columns or not _trial_label(trial["name"]):
        raise ValueError("Supply the required compression trial fields and a short name")
    if not _trial_label(trial["context"]) or not all(
        isinstance(trial[key], str) and re.fullmatch("[a-f0-9]{64}", trial[key])
        for key in ("input_sha256", "decoded_sha256")
    ):
        raise ValueError("Supply a context label and lowercase input and decoded SHA-256 digests")
    overhead = trial["overhead"]
    if (
        not isinstance(overhead, dict)
        or len(overhead) > 12
        or any(not _trial_label(k) or k == "archive" or not _cost(v) for k, v in overhead.items())
        or not _cost(trial["archive_bytes"], 1)
        or not _cost(trial["archive_bytes"] + sum(overhead.values()))
    ):
        raise ValueError("Supply positive archive_bytes and up to 12 named, nonnegative overhead byte counts")
    if any(trial[k] is not None and not _cost(trial[k], 1) for k in _COSTS[1:]):
        raise ValueError("Report time and memory as positive integers or null when unavailable")

    total = trial["archive_bytes"] + sum(overhead.values())
    costs = {"total_bytes": total, **{k: trial[k] for k in _COSTS[1:]}}
    excess = {k: costs[k] - cap for k, cap in limits.items() if costs[k] is not None and costs[k] > cap}
    # A necessary bound, holding every other cost fixed. A zero residual does not imply a realizable design.
    gap = excess.get("total_bytes", 0)
    components = {"archive": trial["archive_bytes"], **overhead}
    return {
        "name": trial["name"],
        "archive_bytes": trial["archive_bytes"],
        "overhead": overhead,
        **costs,
        "roundtrip_match": trial["input_sha256"] == trial["decoded_sha256"],
        "missing": [k for k in _COSTS if costs[k] is None],
        "excess": excess,
        "gap_after_removing": {k: max(0, gap - v) for k, v in components.items()} if gap else {},
    }


def _compression_ablation(spec, baseline, by_name):
    """Signed two-factor contrast in charged bytes. Positive means joint removal costs more than addition predicts."""
    if (
        not isinstance(spec, dict)
        or set(spec) != {"without_a", "without_b", "without_both"}
        or not all(_trial_label(name) and name in by_name for name in spec.values())
        or len({baseline["name"], *spec.values()}) != 4
    ):
        raise ValueError("Name four distinct trials for baseline, without_a, without_b and without_both")
    if not baseline["roundtrip_match"] or not all(by_name[name]["roundtrip_match"] for name in spec.values()):
        return None
    separate = -by_name[spec["without_a"]]["saved_bytes"] - by_name[spec["without_b"]]["saved_bytes"]
    joint = -by_name[spec["without_both"]]["saved_bytes"]
    return {
        **spec,
        "joint_penalty_bytes": joint,
        "sum_of_separate_penalties_bytes": separate,
        "interaction_bytes": joint - separate,
    }


def review_compression_trials(raw):
    """Compare reported observations for one workload. No execution, prediction or corpus extrapolation."""
    doc = json.loads(raw, object_pairs_hook=_unique_fields)
    if not isinstance(doc, dict) or set(doc) - {"ablation"} != {"objective", "limits", "baseline", "trials"}:
        raise ValueError("Supply objective, limits, baseline and trials")
    objective, limits, trials = doc["objective"], doc["limits"], doc["trials"]
    if (
        objective not in _COSTS
        or not isinstance(limits, dict)
        or any(k not in _COSTS or not _cost(v) for k, v in limits.items())
    ):
        raise ValueError("Choose total_bytes, encode_us, decode_us or peak_bytes with integer upper limits")
    if not isinstance(trials, list) or not 1 <= len(trials) <= 16:
        raise ValueError("Supply 1 to 16 trials on one input")
    rows = [_compression_row(t, limits) for t in trials]
    if len({(t["context"], t["input_sha256"]) for t in trials}) != 1:
        raise ValueError("Compare the same input and measurement context")
    by_name = {r["name"]: r for r in rows}
    if len(by_name) != len(rows) or not _trial_label(doc["baseline"]) or doc["baseline"] not in by_name:
        raise ValueError("Use distinct trial names and name an included baseline")
    required = {objective, *limits}
    baseline = by_name[doc["baseline"]]
    for row in rows:
        if row["overhead"].keys() != baseline["overhead"].keys():
            raise ValueError("Declare the same overhead categories for every trial. Use zero for an absent cost.")
        row["saved_bytes"] = (
            baseline["total_bytes"] - row["total_bytes"]
            if baseline["roundtrip_match"] and row["roundtrip_match"]
            else None
        )
        row["feasible"] = row["roundtrip_match"] and not row["excess"] and not required.intersection(row["missing"])
    feasible = [r for r in rows if r["feasible"]]
    incomplete = any(not r["roundtrip_match"] or required.intersection(r["missing"]) for r in rows)
    partial = incomplete or any(r["missing"] for r in rows)
    best = []
    frontier = None
    if incomplete:
        status = "incomplete"
        verdict = "Incomplete comparison. Check decoded digests and required measurements before ranking."
    elif not feasible:
        status = "infeasible"
        verdict = f"No reported trial meets all limits across {len(rows)} trials"
        if partial:
            verdict += ". Some optional measurements are unavailable."
    else:
        status = "compared"
        value = min(r[objective] for r in feasible)
        best = [r["name"] for r in feasible if r[objective] == value]
        verdict = f"Lowest reported {objective} among {len(feasible)}/{len(rows)} feasible trials: {value} ({', '.join(best)})"
        if partial:
            verdict += ". Missing measurements prevent a full frontier."
    if not partial:
        # Keep equal points and exclude only strictly dominated feasible choices.
        def dominates(a, b):
            return all(a[k] <= b[k] for k in _COSTS) and any(a[k] < b[k] for k in _COSTS)

        frontier = [r["name"] for r in feasible if not any(dominates(other, r) for other in feasible)]
    summary = {
        "verdict": verdict,
        "status": status,
        "partial_success": partial,
        "best": best,
        "frontier": frontier,
        "trial_count": len(rows),
        "feasible_count": len(feasible),
    }
    return summary, {
        "objective": objective,
        "limits": limits,
        "baseline": doc["baseline"],
        "ablation": _compression_ablation(doc["ablation"], baseline, by_name) if "ablation" in doc else None,
        "input_sha256": trials[0]["input_sha256"],
        "context": trials[0]["context"],
        "definition": (
            "Reported observations on one input. Total bytes include the archive plus declared overhead. "
            "Savings are relative to the baseline. Removal gaps hold other components fixed. "
            "Roam compares supplied digests and does not run codecs or verify the measurement environment."
        ),
        "trials": rows,
    }


MAX_CASE_BYTES = 1_048_576


def _case_json(raw):
    try:
        return json.loads(
            raw, object_pairs_hook=_unique_fields, parse_float=_checked_float, parse_constant=_checked_float
        )
    except InvalidOperation as exc:
        raise ValueError("Use JSON numbers with representable exponents") from exc


def _join_capture(by_id, side, plan_sha256, raw):
    """Attach outputs by ID and typed input. A missing row stays missing."""
    from roam.graph.fingerprint import case_value

    try:
        # Split only on LF. Unicode line separators can occur inside JSON strings.
        lines = raw.decode("utf-8-sig").removesuffix("\n").split("\n", len(by_id) + 2)
    except UnicodeError as exc:
        raise ValueError(f"Supply UTF-8 JSONL for {side}") from exc
    if not 2 <= len(lines) <= len(by_id) + 2:
        raise ValueError(f"Supply a header, at most one row per planned case and a footer for {side}")

    for number, line in enumerate(lines, 1):
        where = f"{side} JSONL line {number}"
        try:
            record = _case_json(line)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"{where} needs a valid JSON record with distinct fields and exact numbers") from exc
        if number == 1:
            if record != {"side": side, "plan_sha256": plan_sha256}:
                raise ValueError(f"{where} must match the side and SHA-256 of the supplied plan bytes")
        elif number == len(lines):
            if record != {"exit_code": 0, "rows": number - 2} or any(type(n) is not int for n in record.values()):
                raise ValueError(f"{where} needs exit_code 0 and the captured row count")
        else:
            if not isinstance(record, dict) or set(record) != {"id", "inputs", "output"}:
                raise ValueError(f"{where} needs exactly id, inputs and output")
            key = record["id"]
            if not isinstance(key, str) or key not in by_id or side in by_id[key]:
                raise ValueError(f"{where} needs a distinct planned case ID")
            case = by_id[key]
            if case_value(record["inputs"]) != case_value(case["inputs"]):
                raise ValueError(f"{where} must match the typed inputs for its planned case")
            case[side] = record["output"]
    return len(lines) - 2


def join_runner_results(plan, plan_sha256, captures):
    """Join two caller-supplied JSONL captures against a validated, input-only plan."""
    import hashlib

    from roam.graph.fingerprint import case_value

    if plan["reference_kind"] == "unavailable" or any(set(row) != {"id", "inputs"} for row in plan["cases"]):
        raise ValueError("Use --runner-results with a named reference and only id and inputs in each planned case")
    by_id = {row["id"]: row.copy() for row in plan["cases"]}
    receipt = {"plan_sha256": plan_sha256}
    for side in ("reference", "observed"):
        raw = captures[side]
        count = _join_capture(by_id, side, plan_sha256, raw)
        receipt[side] = {"sha256": hashlib.sha256(raw).hexdigest(), "rows": count, "exit_code": 0}
    joined = {**plan, "cases": list(by_id.values())}
    if len(case_value(joined).encode()) > MAX_CASE_BYTES:
        raise ValueError("Reduce the joined case document to 1 MiB")
    return joined, receipt


def read_case_pairs(raw, *, counts_only=False):
    """Validate a bounded, single-observation-per-input data set. Never execute supplied code."""
    from roam.graph.fingerprint import case_value

    doc = _case_json(raw)
    fields = {"target", "sha256", "reference_kind", "reference", "task", "cases"}
    optional = {"membership", "dependencies", "probe", "checks", "state_key", "alternatives", "followups", "case_costs"}
    if not isinstance(doc, dict) or set(doc) - optional != fields:
        raise ValueError("Supply target, sha256, task, reference_kind, reference and cases")
    if not all(isinstance(doc[k], str) and doc[k].strip() for k in fields - {"cases"}):
        raise ValueError("Each metadata field needs a nonempty string")
    if doc["reference_kind"] not in {"source_model", "runtime", "agreed", "unavailable"}:
        raise ValueError("Use reference_kind source_model, runtime, agreed or unavailable")
    dependencies = doc.get("dependencies", {})
    if (
        not isinstance(dependencies, dict)
        or len(dependencies) > 64
        or not all(
            name and isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)
            for name, digest in dependencies.items()
        )
    ):
        raise ValueError("Use at most 64 indexed dependency paths and their lowercase SHA-256 values")
    # Direct aggregates can check uniqueness over a larger population. Keep
    # pairwise searches and any future analysis options on the smaller bound.
    direct = set(doc) <= fields | {"dependencies", "checks", "membership"}
    limit = 4096 if counts_only and direct else 256
    if not isinstance(doc["cases"], list) or not 1 <= len(doc["cases"]) <= limit:
        raise ValueError(f"Supply 1 to {limit} cases")
    if "membership" in doc and not isinstance(doc["membership"], dict):
        raise ValueError("Supply the membership definition as an object")
    ids, inputs = set(), set()
    for row in doc["cases"]:
        if not isinstance(row, dict) or set(row) - {"id", "inputs", "reference", "observed"}:
            raise ValueError("Use id, inputs, reference and observed in each case")
        key = row.get("id")
        if not isinstance(key, str) or not re.fullmatch(r"[\w.-]{1,100}", key) or key in ids:
            raise ValueError("Use distinct case IDs of up to 100 letters, digits, dots, underscores or hyphens")
        if not isinstance(row.get("inputs"), dict) or case_value(row["inputs"]) in inputs:
            raise ValueError("Give each case a distinct inputs object, including any relevant state")
        ids.add(key)
        inputs.add(case_value(row["inputs"]))
    if "case_costs" in doc:
        if "alternatives" not in doc:
            raise ValueError("Supply alternatives with case_costs")
        _check_case_costs(doc["case_costs"], ids)
    if doc["reference_kind"] == "unavailable" and (
        not {"probe", "state_key", "alternatives", "followups"}.intersection(doc)
        or any("reference" in row for row in doc["cases"])
    ):
        raise ValueError(
            "An unavailable reference requires a probe, state_key, alternatives or followups and no reference outputs"
        )
    case_value(doc).encode()  # Reject unpaired Unicode surrogates before emitting an envelope.
    return doc


def _check_case_costs(costs, ids):
    # Even a 256-row sum stays exact for clients using IEEE-754 doubles.
    if (
        not isinstance(costs, dict)
        or costs.keys() != ids
        or any(type(c) is not int or not 0 <= c < 2**45 for c in costs.values())
    ):
        raise ValueError("Give each case ID exactly one integer cost from 0 to 35184372088831")


def _separation_batches(choices, costs=None):
    """Best batch per union of pair masks, optionally projected to a fixed subset.

    Every unprojected union corresponds to a partition of the candidates by
    prediction vector. Projection commutes with union, so either pass has at
    most Bell(8) = 4,140 states, even for 256 distinct inputs.
    """
    best = {0: (0, 0, ())}
    for mask, rank in sorted(choices.items(), key=lambda item: item[1]):
        price = costs[rank[-1]] if costs is not None else 0
        for covered, (total, count, chosen) in list(best.items()):
            merged = covered | mask
            if merged == covered:
                continue
            trial = (total + price, count + 1, (*chosen, rank))
            prior = best.get(merged)
            if prior is None or trial < prior:
                best[merged] = trial
    return {mask: batch for mask, (_, _, batch) in best.items()}


def _resilient_batch(pairs, selected, masks, choices, costs=None):
    """Augment a fixed minimum with a second distinct input wherever possible."""
    once = twice = 0
    for key in selected:
        twice |= once & masks[key]
        once |= masks[key]

    # Keep a second case even when its partition duplicates a chosen case.
    # Only after excluding selected IDs can we collapse equal projected masks.
    needed = once & ~twice
    available = 0
    extras = {}
    for key, mask in masks.items():
        extra = mask & needed
        if not extra or key in selected:
            continue
        available |= extra
        rank = (*choices[mask][:-1], key)
        price = costs[key] if costs is not None else 0
        if extra not in extras or (price, rank) < extras[extra]:
            extras[extra] = (price, rank)
    selected_extras = _separation_batches({k: r for k, (_, r) in extras.items()}, costs)[available]
    additional = [rank[-1] for rank in selected_extras]
    singles = [
        {"pair": list(pair), "id": next(key for key in selected if masks[key] & (1 << i))}
        for i, pair in enumerate(pairs)
        if (needed & ~available) & (1 << i)
    ]
    result = {
        "selected_ids": [*selected, *additional],
        "additional_ids": additional,
        "protected_pairs": (twice | available).bit_count(),
        "single_witness_pairs": singles,
        "survives_one_removal": not singles if once else None,
    }
    if costs is None:
        result["minimum_additional"] = len(additional)
        goal = "Fewest extra unanswered inputs with the original minimum fixed. Replacing that batch could use fewer total checks."
    else:
        result["total_cost"] = sum(costs[key] for key in result["selected_ids"])
        goal = "Lowest additional cost with the cheapest batch fixed. Replacing that batch could cost less overall."
    result["definition"] = (
        goal + " Each protected prediction pair remains distinct after removing any one selected input. "
        "Single-witness pairs need new inputs. This covers missing checks only. "
        "An incorrect answer can still reject the right candidate."
    )
    return result


def _least_cost_plan(pairs, masks, choices, target, required, costs):
    # Collapsing equal partitions by their original ID can discard cheap
    # witnesses. Price each representative first, including reserve choices.
    cheapest = {}
    for key, mask in masks.items():
        if mask and (mask not in cheapest or (costs[key], key) < cheapest[mask]):
            cheapest[mask] = (costs[key], key)
    ranks = {mask: (*choices[mask][:-1], key) for mask, (_, key) in cheapest.items()}
    batches = _separation_batches(ranks, costs)
    selected = [r[-1] for r in batches[target]]
    challenge = challenge_cost = None
    if required is not None:
        viable = (batch for mask, batch in batches.items() if mask & required == required)
        best = min(viable, key=lambda b: (sum(costs[r[-1]] for r in b), len(b), b))
        challenge = [r[-1] for r in best]
        challenge_cost = sum(costs[k] for k in challenge)
    return {
        "selected_ids": selected,
        "total_cost": sum(costs[k] for k in selected),
        "challenge_ids": challenge,
        "challenge_cost": challenge_cost,
        "resilient": _resilient_batch(pairs, selected, masks, choices, costs),
        "definition": (
            "Minimize summed case_costs for the same separable pairs, then the number of checks. "
            "Supplied costs are independent estimates. Shared setup and parallelism can change actual elapsed time."
        ),
    }


def translation_plan(alternatives, rows, *, case_costs=None):
    """Choose a minimum batch of unanswered cases separating the remaining predictions."""
    from collections import Counter

    from roam.graph.fingerprint import case_value

    if not isinstance(alternatives, dict) or not 1 <= len(alternatives) <= 7:
        raise ValueError("Supply one to seven named alternatives")
    if any("observed" not in row for row in rows):
        raise ValueError("Supply observed results for every case when planning translations")
    observed = {r["id"]: r["observed"] for r in rows}
    if case_costs is not None:
        _check_case_costs(case_costs, observed.keys())
    for name, values in alternatives.items():
        if name in {"observed", "reference"} or not re.fullmatch(r"[\w.-]{1,100}", name):
            raise ValueError("Use simple alternative names distinct from observed and reference")
        if not isinstance(values, dict) or values.keys() != observed.keys():
            raise ValueError("Supply exactly one prediction per case ID for each alternative")

    predictions = {
        name: {key: case_value(value) for key, value in values.items()}
        for name, values in {"observed": observed, **alternatives}.items()
    }
    known = {r["id"]: case_value(r["reference"]) for r in rows if "reference" in r}
    rejected = {}
    for name in sorted(predictions):
        for key in sorted(known):
            if predictions[name][key] != known[key]:
                rejected[name] = key
                break

    remaining = sorted(predictions.keys() - rejected.keys())
    pending = sorted(observed.keys() - known.keys())
    pairs = list(itertools.combinations(remaining, 2))
    signatures = {}
    for name in remaining:
        signature = tuple(predictions[name][key] for key in pending)
        signatures.setdefault(signature, []).append(name)

    # One bit per pair of predictions. Equal partitions have identical utility.
    # Break minimum-batch ties by smallest worst-case group, then by how few
    # candidates would survive a match to the observed result, then by ID.
    observed_pairs = sum(1 << i for i, pair in enumerate(pairs) if "observed" in pair)
    choices = {}
    masks = {}
    target = 0
    for key in pending:
        mask = sum(1 << i for i, (a, b) in enumerate(pairs) if predictions[a][key] != predictions[b][key])
        masks[key] = mask
        if mask and mask not in choices:
            groups = Counter(predictions[name][key] for name in remaining)
            choices[mask] = (max(groups.values()), -(mask & observed_pairs).bit_count(), key)
            target |= mask

    best = _separation_batches(choices)
    selected = [rank[-1] for rank in best[target]]
    challenge = tied_to_observed = required = None
    if "observed" in remaining:
        # A match to the current implementation can eliminate several rivals
        # without distinguishing those rivals from each other.
        required = target & observed_pairs
        viable = (batch for mask, batch in best.items() if mask & required == required)
        challenge = [rank[-1] for rank in min(viable, key=lambda batch: (len(batch), batch))]
        tied_to_observed = observed_pairs.bit_count() - required.bit_count()
    if not remaining:
        status = "none_remaining"
    elif len(remaining) == 1:
        status = "one_remaining"
    else:
        status = "needs_reference" if selected else "needs_inputs"
    result = {
        "status": status,
        "candidates": len(predictions),
        "answered": len(known),
        "unanswered": len(pending),
        "remaining": remaining,
        "rejected": rejected,
        "separable_pairs": target.bit_count(),
        "tied_pairs": len(pairs) - target.bit_count(),
        "unresolved": [names for names in signatures.values() if len(names) > 1],
        "minimum": len(selected),
        "selected_ids": selected,
        "resilient": _resilient_batch(pairs, selected, masks, choices),
        "challenge_minimum": len(challenge) if challenge is not None else None,
        "challenge_ids": challenge,
        "tied_to_observed": tied_to_observed,
        "definition": (
            "Fewest unanswered IDs separating all distinguishable remaining predictions on supplied inputs. "
            "Challenge IDs target only alternatives distinguishable from observed if independent answers match it. "
            "Each rejection names one conflicting reference ID. Rerun after each independent answer."
        ),
    }
    if case_costs is not None:
        result["least_cost"] = _least_cost_plan(pairs, masks, choices, target, required, case_costs)
    return result


def _probe_inputs(spec, inputs, rows):
    """Expand one small, explicitly declared family, leaving all other fields fixed."""
    from roam.catalog.tasks import CASE_PROBES

    kind, fields = spec.get("kind"), spec.get("fields")
    if not isinstance(kind, str) or kind not in CASE_PROBES:
        raise ValueError("Choose reorder, padding, transfer, round_trip or continuation for probe.kind")
    required = {"kind", "seed", "fields"}
    if kind == "round_trip":
        required.add("cycle")
    if kind == "continuation":
        required.update(("peer", "steps"))
    if set(spec) != required:
        raise ValueError("Supply kind, seed and fields. Add cycle for round_trip or peer and steps for continuation")
    if (
        not isinstance(fields, list)
        or not 1 <= len(fields) <= (8 if kind == "reorder" else 1)
        or any(not isinstance(f, str) or f not in inputs for f in fields)
        or len(set(fields)) != len(fields)
    ):
        raise ValueError("Name one seed field or up to eight distinct aligned fields for reorder")
    field = fields[0]
    value = inputs[field]
    if kind == "reorder":
        if (
            not isinstance(value, list)
            or not 2 <= len(value) <= 4
            or any(not isinstance(inputs[f], list) or len(inputs[f]) != len(value) for f in fields)
        ):
            raise ValueError("Reorder requires aligned arrays of two to four entries")
        for order in itertools.permutations(range(len(value))):
            yield {**inputs, **{f: [inputs[f][i] for i in order] for f in fields}}
    elif kind == "padding":
        if not isinstance(value, str) or not value or value.strip(" ") != value:
            raise ValueError("Start padding with a nonempty string without surrounding ASCII spaces")
        for left, right in ((" ", ""), ("", " "), (" ", " ")):
            yield {**inputs, field: left + value + right}
    elif kind == "transfer":
        if not isinstance(value, list) or len(value) != 2 or not all(type(v) is int for v in value):
            raise ValueError("Transfer requires two integers in the same unit")
        for delta in (-1, 1):
            yield {**inputs, field: [value[0] + delta, value[1] - delta]}
    elif kind == "continuation":
        from roam.graph.fingerprint import case_value

        peer = next((r["inputs"] for r in rows if r["id"] == spec["peer"]), None)
        if not isinstance(value, list) or not peer or not isinstance(peer.get(field), list):
            raise ValueError("Name two histories with an action array in the same field")
        if case_value({**peer, field: value}) != case_value(inputs):
            raise ValueError("Hold every other input fixed across the two histories")
        steps = spec["steps"]
        if (
            not isinstance(steps, list)
            or not 1 <= len(steps) <= 8
            or not all(isinstance(step, str) and step.strip() and len(step) <= 100 for step in steps)
        ):
            raise ValueError("Supply one to eight nonempty continuation action names of up to 100 characters")
        yield peer
        for end in range(1, len(steps) + 1):
            for start in (inputs, peer):
                yield {**start, field: start[field] + steps[:end]}
    else:
        cycle = spec["cycle"]
        if (
            not isinstance(value, list)
            or not isinstance(cycle, list)
            or not 2 <= len(cycle) <= 8
            or not all(isinstance(step, str) and step.strip() for step in cycle)
        ):
            raise ValueError("Round trip requires an action array and a cycle of two to eight action names")
        yield {**inputs, field: value + cycle}


def case_probe(spec, rows, *, proposal_cap=None):
    """Measure each side independently. A change can be intentional on either side."""
    from roam.catalog.tasks import CASE_PROBES
    from roam.graph.fingerprint import case_value, probe_fingerprints

    if not isinstance(spec, dict):
        raise ValueError("Supply a probe object")
    ids = {r["id"] for r in rows}
    seed = next((r for r in rows if r["id"] == spec.get("seed")), None)
    if seed is None:
        raise ValueError("Identify the seed by its exact case ID")
    inputs = seed["inputs"]
    by_input = {case_value(r["inputs"]): r for r in rows}
    # Bound expansion even when one input takes up most of the document.
    planned = {}
    size = 0
    variants = _probe_inputs(spec, inputs, rows)
    continuation = spec.get("kind") == "continuation"
    for variant in itertools.chain([inputs], variants):
        key = case_value(variant)
        if key in planned:
            if continuation:
                raise ValueError("Choose distinct histories that do not overlap during the continuation")
            continue
        size += len(key.encode())
        if size > 262144:
            raise ValueError("Reduce the probe family to at most 256 KiB of input values")
        planned[key] = variant
    if len(planned) == 1:
        raise ValueError("Choose a seed with at least two distinct arrangements")
    proposals, family, matched_ids = [], [], []
    for key, variant in planned.items():
        row = by_input.get(key)
        if row is None:
            number = len(proposals) + 1
            while f"probe-{number}" in ids:
                number += 1
            row = {"id": f"probe-{number}", "inputs": variant}
            ids.add(row["id"])
            proposals.append(row)
        else:
            matched_ids.append(row["id"])
        family.append(row)

    sides = ("reference", "observed")
    stats = {side: {"checked": 0, "changed": 0, "witness": None} for side in sides}
    patterns = dict.fromkeys(("neither", "both", "observed_only", "reference_only", "unknown"), 0)
    encoded = [{s: case_value(r[s]) for s in sides if s in r} for r in family]
    timeline = []
    pairs = (
        ((i, i + 1) for i in range(0, len(family), 2))
        if continuation
        else itertools.combinations(range(len(family)), 2)
    )
    for i, j in pairs:
        changed = []
        complete = True
        step = {"ids": [family[i]["id"], family[j]["id"]]}
        for side in sides:
            if side not in encoded[i] or side not in encoded[j]:
                step[side] = "unknown"
                complete = False
                continue
            stat = stats[side]
            stat["checked"] += 1
            step[side] = "equal"
            if encoded[i][side] != encoded[j][side]:
                step[side] = "different"
                stat["changed"] += 1
                changed.append(side)
                if stat["witness"] is None:
                    stat["witness"] = [family[i]["id"], family[j]["id"]]
        if continuation:
            timeline.append({"step": i // 2, **step})
        if not complete:
            patterns["unknown"] += 1
        elif len(changed) == 1:
            patterns[changed[0] + "_only"] += 1
        else:
            patterns["both" if changed else "neither"] += 1

    report = {
        "review": CASE_PROBES[spec["kind"]],
        "inputs": len(family),
        "pairs": sum(patterns.values()),
        "matched_ids": matched_ids,
        "missing_ids": {side: [r["id"] for r in family if r["id"] in matched_ids and side not in r] for side in sides},
        "pending": len(proposals),
        "patterns": patterns,
        "fingerprints": probe_fingerprints(spec, family),
        **stats,
    }
    if continuation:
        report["timeline"] = timeline
    if proposal_cap is not None:
        report["proposals"] = proposals[:proposal_cap]
        report["proposals_omitted"] = max(0, len(proposals) - proposal_cap)
    return report


def _history_pairs(groups, checks):
    """Compare equivalence within each key, without enumerating all row pairs."""
    from collections import Counter

    from roam.graph.fingerprint import case_value

    def pairs(n):
        return n * (n - 1) // 2

    def equal(values):
        return sum(pairs(n) for n in Counter(values).values())

    def witness(rows):
        # A repeated first projection with two different second projections.
        first = {}
        for key, left, right in rows:
            value, example = first.setdefault(left, (right, key))
            if value != right:
                return [example, key]
        return None

    sides = ("reference", "observed")
    stats = {side: {"compared": 0, "different": 0, "hidden": 0} for side in sides}
    total = compared = collapsed = split = both_equal = both_different = 0
    value_rows = mismatches = 0
    collapsed_witness = split_witness = None
    for group in groups:
        total += pairs(len(group))
        projected = {}
        for side in sides:
            values = {r["id"]: case_value([r[side][field] for field in checks]) for r in group if side in r}
            projected[side] = values
            same = equal(values.values())
            stats[side]["compared"] += pairs(len(values))
            stats[side]["different"] += pairs(len(values)) - same
            stats[side]["hidden"] += same - equal(case_value(r[side]) for r in group if side in r)

        # Missing answers can inform one side, never a cross-side comparison.
        ref, obs = projected["reference"], projected["observed"]
        common = [(k, v, obs[k]) for k, v in ref.items() if k in obs]
        value_rows += len(common)
        mismatches += sum(a != b for _, a, b in common)
        n = pairs(len(common))
        compared += n
        same_ref = equal(a for _, a, _ in common)
        same_obs = equal(b for _, _, b in common)
        same_both = equal((a, b) for _, a, b in common)
        collapsed += same_obs - same_both
        split += same_ref - same_both
        both_equal += same_both
        both_different += n - same_obs - same_ref + same_both
        if same_obs > same_both and collapsed_witness is None:
            collapsed_witness = witness((k, b, a) for k, a, b in common)
        if same_ref > same_both and split_witness is None:
            split_witness = witness(common)
    return {
        "total": total,
        "compared": compared,
        "missing": total - compared,
        "collapsed": collapsed,
        "split": split,
        "both_equal": both_equal,
        "both_different": both_different,
        "value_rows": value_rows,
        "value_mismatches": mismatches if value_rows else None,
        "collapsed_witness": collapsed_witness,
        "split_witness": split_witness,
        **stats,
        "definition": (
            "Within each state key, compare unordered pairs on checks. Collapsed means distinct reference "
            "results became equal. Split means equal results became distinct. Hidden counts full differences "
            "outside checks on each side. Value mismatches compare individual rows, including singleton keys."
        ),
    }


def state_groups(key, rows, checks=None):
    """Bound the error of any deterministic prediction using just the named input fields."""
    from collections import Counter, defaultdict

    from roam.graph.fingerprint import case_value

    if (
        not isinstance(key, list)
        or not 1 <= len(key) <= 16
        or not all(isinstance(k, str) and k.strip() and len(k) <= 100 for k in key)
        or len(set(key)) != len(key)
        or any(k not in row["inputs"] for k in key for row in rows)
    ):
        raise ValueError("Name one to sixteen distinct state_key input fields present on every case")
    groups = defaultdict(list)
    for row in sorted(rows, key=lambda row: row["id"]):
        groups[case_value([row["inputs"][k] for k in key])].append(row)
    report = {
        "groups": len(groups),
        "definition": "Fewest exact mismatches with one fixed output per key on supplied results. Missing results excluded.",
    }
    if checks is not None:
        report["history_pairs"] = _history_pairs(groups.values(), checks)
    for side in ("reference", "observed"):
        checked = repeated = conflicts = errors = 0
        witness = None
        for group in groups.values():
            values = [(r["id"], case_value(r[side])) for r in group if side in r]
            checked += len(values)
            if len(values) < 2:
                continue
            repeated += 1
            counts = Counter(v for _, v in values)
            if len(counts) > 1:
                conflicts += 1
                # Even the most frequent result misses every other class.
                errors += len(values) - max(counts.values())
                if witness is None:
                    first, value = values[0]
                    witness = [first, next(k for k, v in values if v != value)]
        report[side] = {
            "checked": checked,
            "repeated_groups": repeated,
            "conflicting_groups": conflicts,
            "minimum_mismatches": errors if checked else None,
            "witness": witness,
        }
    return report


def _cover_fields(misses):
    """Cover every requirement by a minimum set of names, breaking ties lexically."""
    # One bit per distinct choice set. At most 15 unchecked fields or 12 actions.
    masks = {}
    for bit, fields in enumerate(sorted(set(misses))):
        for name in fields:
            masks[name] = masks.get(name, 0) | (1 << bit)
    target = (1 << len(set(misses))) - 1
    for size in range(len(masks) + 1):
        first, count = None, 0
        for choice in itertools.combinations(sorted(masks), size):
            covered = 0
            for name in choice:
                covered |= masks[name]
            if covered == target:
                if first is None:
                    first = list(choice)
                count += 1
        if count:
            return first, count
    raise ValueError("No field set covers the measured changes")


def _followup_grid(spec, rows, checks, alternatives, target, task):
    """Validate a crossed design before classifying a single outcome."""
    import hashlib

    from roam.graph.fingerprint import case_value

    required = {"history", "action"}
    if not isinstance(spec, dict) or set(spec) - {"repeat", "plan_sha256", "consider"} != required or not checks:
        raise ValueError(
            "Supply checks and followups with history, action and optional repeat, consider and plan_sha256"
        )
    names = spec.get("consider", [])
    if (
        not isinstance(names, list)
        or len(names) > 6
        or len(names) + len(checks) > 16
        or not all(isinstance(k, str) and re.fullmatch(r"[\w.-]{1,100}", k) for k in names)
        or len(set(names)) != len(names)
        or set(names).intersection(checks)
        or any(not set(names).issubset(r[s]) for r in rows for s in ("reference", "observed") if s in r)
    ):
        raise ValueError("Use up to six additional result fields in consider, up to 16 including checks")
    axes = [spec[k] for k in ("history", "action", "repeat") if k in spec]
    if not all(isinstance(k, str) and k.strip() for k in axes) or len(set(axes)) != len(axes):
        raise ValueError("Choose distinct input fields for the followups axes")
    ordered = sorted(rows, key=lambda row: row["id"])
    context = None
    cells, histories, actions, trials = {}, set(), set(), set()
    for row in ordered:
        values = row["inputs"]
        if not all(key in values for key in axes):
            raise ValueError("Include every followups axis in each input")
        fixed = case_value({k: v for k, v in values.items() if k not in axes})
        if context is not None and context != fixed:
            raise ValueError("Hold other inputs fixed across the followups matrix")
        context = fixed
        history, action = case_value(values[axes[0]]), values[axes[1]]
        if not isinstance(action, str) or not re.fullmatch(r"[\w.-]{1,100}", action):
            raise ValueError("Use simple action names of up to 100 characters")
        trial = case_value(values[axes[2]]) if len(axes) == 3 else None
        histories.add(history)
        actions.add(action)
        trials.add(trial)
        cells.setdefault((action, history), []).append(row)
    if not 2 <= len(histories) <= 16 or len(actions) > 12:
        raise ValueError("Supply 2–16 histories and 1–12 actions per followups matrix")
    # read_case_pairs already enforces distinct inputs. With the context fixed,
    # cardinality equality proves every combination is supplied exactly once.
    if len(rows) != len(histories) * len(actions) * len(trials):
        raise ValueError("Declare each history, action and repeat combination. Omit unknown results, keep the input")
    design = [
        target,
        task,
        axes,
        sorted(checks),
        sorted(names),
        [[r["id"], r["inputs"]] for r in ordered],
        alternatives or {},
    ]
    digest = hashlib.sha256(case_value(design).encode()).hexdigest()
    if "plan_sha256" in spec and spec["plan_sha256"] != digest:
        raise ValueError("The followups design changed. Review the inputs, IDs, axes and checks before repinning")
    return sorted(histories), sorted(actions), len(trials), cells, digest


def _followup_fields(names, cells, actions, pairs, stable, covers, alternatives):
    """Cover new evidence reachable by widening the approved observation fields."""
    from collections import defaultdict

    from roam.graph.fingerprint import case_value

    # Only called with complete primary results. Exclude an optional field
    # globally if even one history/action gives different repeated answers.
    streams = {side: {r["id"]: r[side] for runs in cells.values() for r in runs} for side in stable}
    streams.update(alternatives or {})
    options = {}
    unstable = []
    for candidate in sorted(names):
        values = {
            label: {cell: {case_value(stream[r["id"]][candidate]) for r in runs} for cell, runs in cells.items()}
            for label, stream in streams.items()
        }
        if any(len(v) != 1 for stream in values.values() for v in stream.values()):
            unstable.append(candidate)
            continue
        extra = defaultdict(set)
        for side in stable:
            for a, b in pairs:
                for action in actions:
                    if values[side][action, a] != values[side][action, b]:
                        extra[side, a, b].add(action)
        for cell in cells:
            if (
                stable["reference"][cell] == stable["observed"][cell]
                and values["reference"][cell] != values["observed"][cell]
            ):
                extra["direct", cell].add(cell[0])
            for name in alternatives or {}:
                if values[name][cell] != values["observed"][cell]:
                    extra["alternative", name].add(cell[0])
        options[candidate] = extra

    # Compare like with like. Every retained field set must expose all
    # distinctions, direct mismatches and controls reachable with all stable
    # fields. At most 64 field subsets, each with at most 4096 action subsets.
    required = set(covers).union(*options.values())
    frontier = []
    ways = 0
    for size in range(len(options) + 1):
        best = None
        for added in itertools.combinations(options, size):
            choices = {k: set(v) for k, v in covers.items()}
            for name in added:
                for key, actions_for_key in options[name].items():
                    choices.setdefault(key, set()).update(actions_for_key)
            if choices.keys() != required:
                continue
            if not frontier:
                ways += 1
            replay, _ = _cover_fields([tuple(sorted(v)) for v in choices.values()])
            trial = (len(replay), added, replay)
            if best is None or trial < best:
                best = trial
        if best and (not frontier or best[0] < len(frontier[-1]["actions"])):
            frontier.append({"add": list(best[1]), "actions": best[2]})
            if best[0] <= 1:
                break
    return {"add": frontier[0]["add"], "minimum_sets": ways, "tradeoffs": frontier, "unstable": unstable}


def followup_plan(document, rows, alternatives):
    """Plan a minimum replay of measured distinctions and choose the next evidence to obtain."""
    from collections import defaultdict

    from roam.graph.fingerprint import case_value

    spec, checks = document["followups"], document.get("checks")
    histories, actions, repeats, cells, digest = _followup_grid(
        spec, rows, checks, alternatives, document["target"], document["task"]
    )
    sides = ("reference", "observed")
    pairs = list(itertools.combinations(histories, 2))
    counts = {
        "histories": len(histories),
        "actions": len(actions),
        "repeats": repeats,
        "rows": len(rows),
        "pairs": len(pairs),
        "planned_pairs": len(pairs) * len(actions),
        "paired": 0,
        "collapsed": 0,
        "split": 0,
        "mismatched_cells": 0,
    }
    stable, pending, conflicts = {}, {}, []
    for side in sides:
        counts[side] = dict(missing=0, conflicts=0, distinct=0, tied=0, unknown=0)
        stable[side] = {}
        for cell, runs in sorted(cells.items()):
            values, missing = {}, []
            for row in runs:
                if side in row:
                    value = tuple(case_value(row[side][field]) for field in checks)
                    values.setdefault(value, row["id"])
                else:
                    missing.append(row["id"])
            counts[side]["missing"] += len(missing)
            if len(values) > 1:
                counts[side]["conflicts"] += 1
                conflicts.append({"kind": "resolve_conflict", "side": side, "ids": list(values.values())[:2]})
            elif missing:
                pending[side, cell] = missing
            else:
                stable[side][cell] = next(iter(values))

    # Pin all differing actions. Every collapse or split necessarily has
    # at least one mismatching cell, so this preserves their direction too.
    covers = defaultdict(list)
    ref, obs = (stable[s] for s in sides)
    counts["stable_cells"] = len(ref.keys() & obs.keys())
    direct = changed = tied = None
    for action in actions:
        for h in histories:
            cell = action, h
            if cell in ref and cell in obs and ref[cell] != obs[cell]:
                counts["mismatched_cells"] += 1
                direct = direct or [cells[cell][0]["id"]]
                covers["value", action] = [action]

    for a, b in pairs:
        seen = dict.fromkeys(sides, 0)
        for action in actions:
            x, y = (action, a), (action, b)
            differs = {}
            for side in sides:
                answers = stable[side]
                if x in answers and y in answers:
                    seen[side] += 1
                    differs[side] = answers[x] != answers[y]
                    if differs[side]:
                        covers[side, a, b].append(action)
            if len(differs) == 2:
                counts["paired"] += 1
                if differs["reference"] != differs["observed"]:
                    kind = "collapsed" if differs["reference"] else "split"
                    counts[kind] += 1
                    changed = changed or [cells[x][0]["id"], cells[y][0]["id"]]
        for side in sides:
            if (side, a, b) in covers:
                counts[side]["distinct"] += 1
            elif seen[side] == len(actions):
                counts[side]["tied"] += 1
                tied = tied or [cells[actions[0], h][0]["id"] for h in (a, b)]
            else:
                counts[side]["unknown"] += 1

    # Retain every action with a direct disagreement, even one that
    # changes all histories identically. A known alternative can also
    # expose an otherwise redundant action on a currently passing build.
    unchallenged = []
    for name, predictions in sorted((alternatives or {}).items()):
        detects = set()
        for cell, runs in cells.items():
            projected = {tuple(case_value(predictions[row["id"]][f]) for f in checks) for row in runs}
            if len(projected) != 1:
                raise ValueError("Keep alternative predictions consistent across repeats on selected fields")
            if cell in obs and next(iter(projected)) != obs[cell]:
                detects.add(cell[0])
        if detects:
            covers["alternative", name] = sorted(detects)
        else:
            unchallenged.append(name)
    counts["unchallenged"] = len(unchallenged)
    counts["challenged"] = len(alternatives or {}) - len(unchallenged)
    fields = None
    if spec.get("consider") and not pending and not conflicts:
        fields = _followup_fields(spec["consider"], cells, actions, pairs, stable, covers, alternatives)
        counts["extra_fields"] = len(fields["add"])
        counts["unstable_fields"] = len(fields["unstable"])
        counts["fewest_actions_with_extra_fields"] = len(fields["tradeoffs"][-1]["actions"])
    selected, ways = _cover_fields([tuple(names) for names in covers.values()])
    ids = [row["id"] for action in selected for h in histories for row in cells[action, h]]
    counts.update(minimum_actions=len(selected), minimum_sets=ways, replay_rows=len(ids))
    status = "compared"
    if conflicts:
        status, step = "conflict", conflicts[0]
    elif pending:
        status = "needs_results"

        # Conditional gain if all missing repeats agree. A missing result
        # can unlock a comparison, never a guaranteed difference.
        def rank(item):
            (side, cell), missing = item
            action, h = cell
            other = obs if side == "reference" else ref
            peers = [(action, k) for k in histories if k != h and (action, k) in stable[side]]
            joint = sum(p in other for p in peers) if cell in other else 0
            return (-joint, -len(peers), len(missing), side != "observed", action, h)

        (side, cell), missing = choice = min(pending.items(), key=rank)
        joint, peers = rank(choice)[:2]
        kind = "obtain_reference" if side == "reference" and document["reference_kind"] == "unavailable" else "capture"
        step = {"kind": kind, "side": side, "ids": missing, "paired_gain": -joint, "side_gain": -peers}
    elif changed or direct:
        step = {"kind": "inspect", "ids": changed or direct}
    elif fields and fields["add"]:
        step = {"kind": "observe", "ids": []}
    elif tied or unchallenged:
        step = {"kind": "extend", "ids": tied or []}
    else:
        step = {"kind": "replay", "ids": ids}

    if status == "compared" and (unchallenged or step["kind"] in {"extend", "observe"}):
        status = "needs_controls"
    return {
        "status": status,
        "plan_sha256": digest,
        "counts": counts,
        "next": step,
        "unchallenged": unchallenged,
        "field_review": fields,
        "selected_actions": selected,
        "selected_ids": ids,
        "definition": (
            "Fewest actions preserving measured distinctions per side, every differing action and each "
            "detectable alternative on selected fields. Only complete, agreeing repeats count. "
            "Replay all rows to verify a revision. Capture gains assume consistent answers."
        ),
    }


def field_checks(checks, rows, probe, alternatives=None, *, allow_empty=False):
    """Audit an explicit projection of outputs without dropping the full comparison."""
    from roam.graph.fingerprint import case_value

    if not isinstance(checks, list) or not 1 <= len(checks) <= 16 or not all(isinstance(s, str) for s in checks):
        raise ValueError("Supply checks as one to sixteen distinct top-level output field names")
    watched = set(checks)
    if len(watched) != len(checks):
        raise ValueError("Choose distinct checks")
    fields, values = None, {}
    for row in rows:
        for side in ("reference", "observed"):
            if side not in row:
                continue
            obj = row[side]
            if (
                not isinstance(obj, dict)
                or not 1 <= len(obj) <= 16
                or not all(re.fullmatch(r"[\w.-]{1,100}", name) for name in obj)
            ):
                raise ValueError("Checks require result objects with 1–16 simple named fields")
            if fields is None:
                fields = sorted(obj)
            if fields != sorted(obj) or not watched.issubset(obj):
                raise ValueError(
                    "Keep the same fields including every check in each result. Omit an unavailable result"
                )
            values[row["id"], side] = {k: case_value(v) for k, v in obj.items()}
    if not fields and allow_empty and all(re.fullmatch(r"[\w.-]{1,100}", name) for name in checks):
        fields = sorted(checks)
    if not fields:
        raise ValueError("Supply at least one result object to evaluate checks")
    for predictions in (alternatives or {}).values():
        if any(not isinstance(value, dict) or sorted(value) != fields for value in predictions.values()):
            raise ValueError("Keep the same result fields in all alternative predictions when using checks")
    misses = []

    def summarize(pairs):
        summary = {"checked": 0, "different": 0, "hidden": 0, "witness": None, "changes": dict.fromkeys(fields, 0)}
        for left, right in pairs:
            if left not in values or right not in values:
                continue
            summary["checked"] += 1
            changed = tuple(k for k in fields if values[left][k] != values[right][k])
            if not changed:
                continue
            summary["different"] += 1
            for k in changed:
                summary["changes"][k] += 1
            if watched.isdisjoint(changed):
                misses.append(changed)
                summary["hidden"] += 1
                if summary["witness"] is None:
                    ids = [left[0]] if left[0] == right[0] else [left[0], right[0]]
                    summary["witness"] = {"ids": ids, "fields": list(changed)}
        return summary

    ids = sorted(row["id"] for row in rows)
    report = {"direct": summarize(((key, "reference"), (key, "observed")) for key in ids)}
    if probe:
        if "timeline" in probe:
            pairs = [s["ids"] for s in probe["timeline"]]
        else:
            pairs = list(itertools.combinations(probe["matched_ids"], 2))
        for side in ("reference", "observed"):
            report[side] = summarize(((a, side), (b, side)) for a, b in pairs)
    checked = sum(item["checked"] for item in report.values())
    extra, count = _cover_fields(misses) if checked else (None, 0)
    report.update(
        hidden=len(misses),
        minimum_extra=extra,
        minimum_sets=count,
        definition="Equal on checked fields but different on full output. Minimum applies only to supplied, comparable results.",
    )
    return report


def _membership_spec(spec, size):
    if not isinstance(spec, dict) or set(spec) - {"key", "group_by", "population", "rule", "decision", "evidence"}:
        raise ValueError("Supply membership key, population, optional group_by and rule")
    key = spec.get("key")
    group = spec.get("group_by", [])
    for names in (key, group):
        if (
            not isinstance(names, list)
            or len(names) > 16
            or not all(isinstance(s, str) and s.strip() for s in names)
            or len(set(names)) != len(names)
        ):
            raise ValueError("Use up to 16 distinct input names in membership key and group_by")
    if not key or not set(group) <= set(key):
        raise ValueError("Supply a nonempty membership key and group by a subset of that key")
    if type(spec.get("population")) is not int or not size <= spec["population"] <= 2**53 - 1:
        raise ValueError("Declare the full membership population, at least the supplied row count")
    if spec.get("rule", "equal") not in ("equal", "covers"):
        raise ValueError("Use membership rule equal or covers")
    return key, group


def _decision_pairs(rows, policy):
    """Project typed outcomes onto their decision, retaining same-decision disagreements."""
    decision = policy.get("decision")
    fields = policy.get("evidence")
    if (
        policy.get("rule", "equal") != "equal"
        or not isinstance(decision, str)
        or not decision.strip()
        or not isinstance(fields, list)
        or not 1 <= len(fields) <= 15
        or not all(isinstance(s, str) and s.strip() for s in fields)
        or len(set(fields)) != len(fields)
        or decision in fields
    ):
        raise ValueError("Use rule equal, one Boolean decision field and 1 to 15 distinct evidence fields")
    allowed = {decision, *fields}
    projected, mismatches = [], set()
    for row in rows:
        pair = {"id": row["id"], "inputs": row["inputs"]}
        for side in ("reference", "observed"):
            if side not in row:
                continue
            obj = row[side]
            if not isinstance(obj, dict) or set(obj) - allowed:
                raise ValueError("Use objects with only the declared decision and evidence fields")
            for name, value in obj.items():
                if name == decision:
                    if type(value) is not bool:
                        raise ValueError("Use Boolean decisions")
                elif type(value) not in (str, bool, int) or isinstance(value, str) and not value.strip():
                    raise ValueError("Use nonblank strings, integers or Booleans for decision evidence")
            if obj.keys() == allowed:
                pair[side] = obj[decision]
        if "reference" in pair and "observed" in pair and pair["reference"] == pair["observed"]:
            # Python equates 1 with True. The wire contract distinguishes them.
            if any(
                type(row["reference"][k]) is not type(row["observed"][k]) or row["reference"][k] != row["observed"][k]
                for k in fields
            ):
                mismatches.add(row["id"])
        projected.append(pair)
    return projected, mismatches


def _key_projections(rows, key, counts_only):
    """Try each field alone and omitted. Column order identifies anonymous aggregate results."""
    # A two-bit mask per side records whether a bucket contains both truth values.
    items = [
        (
            tuple(row["inputs"][k] for k in key),
            (1 << row["reference"] if "reference" in row else 0) | (4 << row["observed"] if "observed" in row else 0),
        )
        for row in rows
    ]

    def measure(position, alone):
        buckets = {}
        for identity, mask in items:
            value = identity[position] if alone else identity[:position] + identity[position + 1 :]
            buckets[value] = buckets.get(value, 0) | mask
        return {
            "distinct": len(buckets),
            "conflated": len(items) - len(buckets),
            "mixed_reference": sum(mask & 3 == 3 for mask in buckets.values()),
            "mixed_observed": sum(mask & 12 == 12 for mask in buckets.values()),
        }

    result = []
    for i, name in enumerate(key):
        row = {"alone": measure(i, True), "without": measure(i, False)}
        if not counts_only:
            row["field"] = name
        result.append(row)
    return result


def membership_report(rows, spec=None, *, counts_only=False):
    """Count who changed sides before display limits. Never pair two individuals as a causal swap."""
    from collections import Counter

    if spec is None:
        # Without a declaration the whole distinct input is the identity.
        # Only infer membership from actual booleans. Null and 0 have different meanings.
        values = [r[k] for r in rows for k in ("reference", "observed") if k in r]
        if not values or any(type(v) is not bool for v in values):
            return None
        key, group = [], []
    else:
        key, group = _membership_spec(spec, len(rows))
    policy = spec or {}
    detailed = "decision" in policy or "evidence" in policy
    if detailed:
        rows, evidence_mismatches = _decision_pairs(rows, policy)
    unassigned = policy.get("population", len(rows)) - len(rows)
    missing = unassigned
    covers = policy.get("rule", "equal") == "covers"
    total = Counter()
    seen = set()
    scope_counts = {}
    witnesses = {}
    for row in rows:
        inputs = row["inputs"]
        if key:
            identity = tuple(inputs.get(k) for k in key)
            if any(type(x) not in (int, str) or (isinstance(x, str) and not x.strip()) for x in identity):
                raise ValueError("Use nonempty strings or integers for every membership key component")
            if identity in seen:
                raise ValueError("Supply one observation per distinct membership key")
            seen.add(identity)
        bucket = scope_counts.setdefault(tuple(inputs[k] for k in group), Counter())
        if any(k in row and type(row[k]) is not bool for k in ("reference", "observed")):
            raise ValueError("Use Boolean membership observations, omitting unavailable sides")
        if "reference" not in row or "observed" not in row:
            missing += 1
            bucket["unknown"] += 1
            continue
        left, right = row["reference"], row["observed"]
        if left == right:
            name = "both_true" if left else "both_false"
        else:
            name = "reference_only" if left else "observed_only"
            if not counts_only:
                witnesses[name] = min(row["id"], witnesses.get(name, row["id"]))
        total[name] += 1
        bucket[name] += 1
        if detailed and row["id"] in evidence_mismatches:
            bucket["evidence"] += 1

    lost, added = total["reference_only"], total["observed_only"]
    within = sum(2 * min(c["reference_only"], c["observed_only"]) for c in scope_counts.values())
    result = {
        "population": policy.get("population", len(rows)),
        "compared": sum(total.values()),
        "unknown": missing,
        "reference_true": total["both_true"] + lost,
        "observed_true": total["both_true"] + added,
        "both_true": total["both_true"],
        "both_false": total["both_false"],
        "reference_only": lost,
        "observed_only": added,
        "different_members": lost + added,
        "violations": lost + (0 if covers else added),
        # Evidence-only failures and allowed extra members need different replay decisions.
        "groups_with_violations": sum(
            bool(c["reference_only"] or c["evidence"] or (not covers and c["observed_only"]))
            for c in scope_counts.values()
        ),
        "groups_with_unknown": sum(bool(c["unknown"]) for c in scope_counts.values()),
        "unassigned_population": unassigned,
        "group_count": len(scope_counts),
        "groups_with_differences": sum(bool(c["reference_only"] or c["observed_only"]) for c in scope_counts.values()),
        "cancelled_within_groups": within,
        "cancelled_across_groups": 2 * min(lost, added) - within,
    }
    if len(key) > 1:
        result["key_projections"] = _key_projections(rows, key, counts_only)
    if detailed:
        result["same_decision_different_evidence"] = len(evidence_mismatches)
        result["violations"] += len(evidence_mismatches)
        if evidence_mismatches and not counts_only:
            witnesses["evidence"] = min(evidence_mismatches)
    if not counts_only:
        result.update(
            witnesses=witnesses,
            rule=policy.get("rule", "equal"),
            definition="Boolean observations on complete pairs. Opposite differences cancel in the net count. "
            "Covers requires every reference member to be observed. Witnesses are case IDs.",
        )
    return result


def membership_test(document, rows, *, require_receipt=False):
    """Freeze the reviewed contract. A new run can have new code and observations."""
    import hashlib

    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    header = {k: v for k, v in document.items() if k not in ("sha256", "dependencies")}
    inputs = sorted(json.dumps(row["inputs"], sort_keys=True) for row in rows)
    expected = sorted(json.dumps([row["inputs"], row["reference"]], sort_keys=True) for row in rows)
    return (
        _MEMBERSHIP_TEST.replace("__SCOPE_SHA256__", digest([header, sorted(document.get("dependencies", {}))]))
        .replace("__INPUTS_SHA256__", digest(inputs))
        .replace("__REFERENCE_SHA256__", digest(expected))
        .replace("__POPULATION__", str(len(rows)))
        .replace("__REQUIRE_RECEIPT__", str(require_receipt))
    )


_MEMBERSHIP_TEST = r'''"""Check a paired JSON file. For handover use --expected-sha256 HEX FILE.
Use ROAM_CASES and ROAM_CASES_SHA256 for pytest. Get the expected file digest
from the current job through a separate trusted channel. Review the checker
before running it. A match proves byte identity only, not execution.
"""
import hashlib
import json
import math
import os
import re
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path


_REQUIRE_RECEIPT = __REQUIRE_RECEIPT__
_INVALID = (OSError, ValueError, TypeError, KeyError, IndexError, RecursionError, InvalidOperation)


class _Unknown(ValueError):
    """Only fixed, non-sensitive reasons may be shown to recipients."""


def _receipt(expected):
    env = os.environ.get("ROAM_CASES_SHA256")
    for value in (env, expected):
        if value is not None and (not isinstance(value, str) or not re.fullmatch("[a-fA-F0-9]{64}", value)):
            raise _Unknown("invalid receipt")
    if env is not None and expected is not None and env.lower() != expected.lower():
        raise _Unknown("conflicting receipts")
    value = expected or env
    if value is None and _REQUIRE_RECEIPT:
        raise _Unknown("receipt required")
    return value.lower() if value else None


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise _Unknown("duplicate JSON field")
    return result


def _number(text):
    value = float(text)
    if not math.isfinite(value) or Decimal(str(value)) != Decimal(text):
        raise _Unknown("invalid number")
    return value


def _check(path, expected_sha256=None):
    receipt = _receipt(expected_sha256)
    with Path(path).open("rb") as stream:
        raw = stream.read(1048577)
    if len(raw) > 1048576:
        raise _Unknown("oversized capture")
    if receipt is not None and hashlib.sha256(raw).hexdigest() != receipt:
        raise _Unknown("receipt mismatch")
    doc = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique, parse_float=_number, parse_constant=_number)
    if not isinstance(doc, dict):
        raise _Unknown("invalid capture")
    rows = doc.pop("cases", None)
    dependencies = doc.pop("dependencies", {})
    if not isinstance(dependencies, dict) or not all(
        isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)
        for value in (doc.pop("sha256", None), *dependencies.values())
    ):
        raise _Unknown("invalid source binding")
    if not isinstance(rows, list) or len(rows) != __POPULATION__:
        raise _Unknown("changed population")
    if _digest([doc, sorted(dependencies)]) != "__SCOPE_SHA256__":
        raise _Unknown("changed scope or dependencies")
    identifiers = set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"id", "inputs", "reference", "observed"}:
            raise _Unknown("incomplete or unexpected case fields")
        key = row["id"]
        if not isinstance(key, str) or not re.fullmatch(r"[\w.-]{1,100}", key) or key in identifiers:
            raise _Unknown("invalid or duplicate case ID")
        identifiers.add(key)
    inputs = sorted(json.dumps(row["inputs"], sort_keys=True) for row in rows)
    if _digest(inputs) != "__INPUTS_SHA256__":
        raise _Unknown("changed inputs")
    expected = sorted(json.dumps([row["inputs"], row["reference"]], sort_keys=True) for row in rows)
    if _digest(expected) != "__REFERENCE_SHA256__":
        raise _Unknown("changed reference")

    spec = doc["membership"]
    failures = 0
    first = ""
    for index, row in enumerate(rows, 1):
        ref, obs = row["reference"], row["observed"]
        reason = ""
        if "decision" in spec:
            name = spec["decision"]
            if not isinstance(obs, dict) or obs.keys() != ref.keys() or type(obs[name]) is not bool:
                raise _Unknown("incomplete decision or evidence")
            if ref[name] != obs[name]:
                reason = "decision"
            for pos, field in enumerate(spec["evidence"], 1):
                value = obs[field]
                if type(value) not in (str, bool, int) or isinstance(value, str) and not value.strip():
                    raise _Unknown("invalid evidence")
                if not reason and (type(ref[field]) is not type(value) or ref[field] != value):
                    reason = f"evidence {pos}"
            json.dumps(obs, ensure_ascii=False).encode()
        else:
            if type(obs) is not bool:
                raise _Unknown("missing or non-Boolean observation")
            if ref != obs and (ref or spec.get("rule") != "covers"):
                reason = "decision"
        if reason:
            failures += 1
            first = first or f"row {index}, {reason}"
    marker = "RECEIPT_MATCH" if receipt else "UNVERIFIED capture"
    return failures, first, marker


def evaluate(path, expected_sha256=None):
    return _check(path, expected_sha256)[0]


def test_membership():
    try:
        failures, first, marker = _check(os.environ["ROAM_CASES"])
    except _Unknown as exc:
        raise AssertionError(f"UNKNOWN {exc}") from None
    except _INVALID:
        raise AssertionError("UNKNOWN unreadable or invalid evidence") from None
    if failures:
        raise AssertionError(f"{failures} membership violations ({first}) {marker}")


if __name__ == "__main__":
    try:
        if len(sys.argv) == 2 and not sys.argv[1].startswith("-"):
            result = _check(sys.argv[1])
        elif len(sys.argv) == 4 and sys.argv[1] == "--expected-sha256":
            result = _check(sys.argv[3], sys.argv[2])
        else:
            raise _Unknown("use [--expected-sha256 HEX] FILE")
    except _Unknown as exc:
        print(f"UNKNOWN {exc}")
        sys.exit(3)
    except _INVALID:
        print("UNKNOWN unreadable or invalid evidence")
        sys.exit(3)
    count, detail, marker = result
    if count:
        print(f"RED {count} findings ({detail}) {marker}")
    else:
        print("GREEN RECEIPT_MATCH" if marker == "RECEIPT_MATCH" else "MATCH UNVERIFIED capture")
    sys.exit(1 if count else 0)
'''


def sequence_report(groups, *, counts_only=False):
    """Explain ordered JSON array differences without weakening the exact comparison.

    Count complete array pairs only. Counter keys use the same wire equality as
    compare_case_pairs, including nested objects, false versus 0 and 1 versus 1.0.
    """
    from collections import Counter

    from roam.graph.fingerprint import case_value

    counts = dict.fromkeys(
        (
            "compared",
            "equal",
            "order_only",
            "multiplicity_only",
            "different_values",
            "type_mismatch",
            "same_length_differences",
            "missing_occurrences",
            "extra_occurrences",
        ),
        0,
    )
    witnesses = {}
    counts["equal"] = sum(isinstance(r["reference"], list) for r in groups["equal"])
    counts["compared"] = counts["equal"]
    for row in groups["different"]:
        left, right = row["reference"], row["observed"]
        if not isinstance(left, list) or not isinstance(right, list):
            if isinstance(left, list) or isinstance(right, list):
                counts["type_mismatch"] += 1
            continue
        counts["compared"] += 1
        counts["same_length_differences"] += int(len(left) == len(right))
        a = Counter(map(case_value, left))
        b = Counter(map(case_value, right))
        if a == b:
            kind = "order_only"
            missing = extra = 0
        else:
            kind = "multiplicity_only" if a.keys() == b.keys() else "different_values"
            missing = (a - b).total()
            extra = (b - a).total()
        counts[kind] += 1
        counts["missing_occurrences"] += missing
        counts["extra_occurrences"] += extra
        if not counts_only and kind not in witnesses:
            # Groups arrive in case ID order. A strict prefix first differs at its end.
            first = next(
                (i for i, (x, y) in enumerate(zip(left, right)) if case_value(x) != case_value(y)),
                min(len(left), len(right)),
            )
            witnesses[kind] = dict(
                id=row["id"],
                first_difference=first,
                reference_length=len(left),
                observed_length=len(right),
                missing_occurrences=missing,
                extra_occurrences=extra,
            )
    if not counts["compared"] and not counts["type_mismatch"]:
        return None
    if counts_only:
        return {"counts": counts}
    return {
        "counts": counts,
        "witnesses": witnesses,
        "definition": (
            "Complete top-level array pairs, using typed JSON elements. Order only preserves all counts. "
            "Multiplicity only preserves distinct values but changes counts, possibly also order. "
            "Different values changes the distinct set. Occurrences count deficits and surpluses per pair. "
            "A type mismatch has one array and one other value and is counted separately. Positions start at zero."
        ),
    }


def compare_case_pairs(rows, *, find_contrast=True):
    """Find a difference and the agreeing control with the fewest changed top-level fields."""
    from roam.graph.fingerprint import case_value

    groups = {"different": [], "missing": [], "equal": []}
    encoded = {}
    for r in sorted(rows, key=lambda row: row["id"]):
        if "observed" not in r or "reference" not in r:
            state = "missing"
        else:
            state = "equal" if case_value(r["observed"]) == case_value(r["reference"]) else "different"
        groups[state].append({**r, "comparison": state, "expected_answer": None})
        if find_contrast:
            encoded[r["id"]] = {k: case_value(v) for k, v in r["inputs"].items()}

    # Aggregate reports never emit the nearest control. Avoid the quadratic
    # difference-by-control search even when the cases include field checks.
    if not find_contrast:
        return groups, None

    def distances():
        for diff in groups["different"]:
            for control in groups["equal"]:
                left, right = encoded[diff["id"]], encoded[control["id"]]
                changed = sorted(k for k in left.keys() | right.keys() if left.get(k) != right.get(k))
                yield len(changed), diff["id"], control["id"], changed

    pair = min(distances(), default=None)
    contrast = None
    if pair:
        _, difference, control, changed = pair
        contrast = {"difference": difference, "control": control, "changed_inputs": changed}
    return groups, contrast


class StrictEq(ast.Eq):
    """JavaScript equality without coercion."""


class StrictNotEq(ast.NotEq):
    """JavaScript inequality without coercion."""


class JsConditional(ast.IfExp):
    """Only take a ternary branch when the condition resolves to a boolean."""


def walk(node):
    yield node
    for child in node.named_children:
        yield from walk(child)


def expression(node):
    """Translate the small JS expression subset into Python AST, without eval."""
    if node is None:
        return ast.Name(id="__unknown")
    text = node.text.decode()
    if node.type == "undefined":
        return ast.Name(id="undefined")
    if node.type in ("identifier", "property_identifier"):
        return ast.Name(id=text)
    if node.type in ("true", "false", "null"):
        return ast.Constant(value={"true": True, "false": False, "null": None}[node.type])
    if node.type in ("string", "number"):
        try:
            return ast.Constant(value=ast.literal_eval(text))
        except (ValueError, SyntaxError):
            return ast.Name(id="__unknown")
    if node.type == "member_expression":
        return ast.Attribute(
            value=expression(node.child_by_field_name("object")),
            attr=node.child_by_field_name("property").text.decode(),
        )
    if node.type == "parenthesized_expression":
        return expression(node.named_children[0])
    if node.type == "ternary_expression":
        return JsConditional(
            test=expression(node.child_by_field_name("condition")),
            body=expression(node.child_by_field_name("consequence")),
            orelse=expression(node.child_by_field_name("alternative")),
        )
    if node.type == "unary_expression":
        op = node.child_by_field_name("operator")
        unary_ops = {b"!": ast.Not, b"-": ast.USub, b"+": ast.UAdd}
        if op and op.text in unary_ops:
            return ast.UnaryOp(op=unary_ops[op.text](), operand=expression(node.child_by_field_name("argument")))
    if node.type == "binary_expression":
        left = expression(node.child_by_field_name("left"))
        right = expression(node.child_by_field_name("right"))
        op = node.child_by_field_name("operator").text.decode()
        if op in ("&&", "||"):
            return ast.BoolOp(op=ast.And() if op == "&&" else ast.Or(), values=[left, right])
        operators = {
            "===": StrictEq,
            "!==": StrictNotEq,
            "<": ast.Lt,
            ">": ast.Gt,
            "<=": ast.LtE,
            ">=": ast.GtE,
        }
        if op in operators:
            return ast.Compare(left=left, ops=[operators[op]()], comparators=[right])
    return ast.Name(id="__unknown")


def evaluate(node, values):
    if isinstance(node, JsConditional):
        condition = evaluate(node.test, values)
        if not isinstance(condition, bool):
            return UNKNOWN
        return evaluate(node.body if condition else node.orelse, values)
    if isinstance(node, ast.Constant):
        value = node.value
        if value is None or isinstance(value, (str, bool, int)):
            return value
        if isinstance(value, float) and math.isfinite(value):
            return value
        return UNKNOWN
    if isinstance(node, ast.Name):
        if node.id == "undefined":
            return {"kind": "undefined"}
        return values.get(node.id, UNKNOWN)
    if isinstance(node, ast.Attribute):
        # Enum members are symbolic identities; no object access is performed.
        if isinstance(node.value, ast.Name) and node.value.id not in values and node.value.id[:1].isupper():
            return f"{node.value.id}.{node.attr}"
        return UNKNOWN
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = evaluate(node.operand, values)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return -value if isinstance(node.op, ast.USub) else value
        return UNKNOWN
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        value = evaluate(node.operand, values)
        return not value if not isinstance(value, dict) else UNKNOWN
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "bool"
        and node.func.id not in values
        and len(node.args) == 1
    ):
        value = evaluate(node.args[0], values)
        return bool(value) if not isinstance(value, dict) else UNKNOWN
    if isinstance(node, ast.BoolOp):
        for value_node in node.values:
            value = evaluate(value_node, values)
            if isinstance(value, dict):
                return UNKNOWN
            if isinstance(node.op, ast.And) and not value:
                return value
            if isinstance(node.op, ast.Or) and value:
                return value
        return value
    if isinstance(node, ast.Compare):
        left = evaluate(node.left, values)
        for op, rhs in zip(node.ops, node.comparators):
            right = evaluate(rhs, values)
            unresolved = [v for v in (left, right) if isinstance(v, dict) and v.get("kind") != "undefined"]
            if unresolved:
                return UNKNOWN
            try:
                strict_equal = left == right and (
                    type(left) is type(right)
                    or (
                        isinstance(left, (int, float))
                        and not isinstance(left, bool)
                        and isinstance(right, (int, float))
                        and not isinstance(right, bool)
                    )
                )
                if (
                    isinstance(op, (ast.Is, ast.IsNot))
                    and type(left) is type(right)
                    and left is not None
                    and not isinstance(left, bool)
                ):
                    return UNKNOWN
                if isinstance(op, (ast.Eq, ast.Is)):
                    result = (
                        strict_equal
                        if isinstance(op, StrictEq)
                        else (type(left) is type(right) and left == right)
                        if isinstance(op, ast.Is)
                        else left == right
                    )
                elif isinstance(op, (ast.NotEq, ast.IsNot)):
                    result = not (
                        strict_equal
                        if isinstance(op, StrictNotEq)
                        else (type(left) is type(right) and left == right)
                        if isinstance(op, ast.IsNot)
                        else left == right
                    )
                elif isinstance(op, ast.Lt):
                    result = left < right
                elif isinstance(op, ast.Gt):
                    result = left > right
                elif isinstance(op, ast.LtE):
                    result = left <= right
                elif isinstance(op, ast.GtE):
                    result = left >= right
                elif isinstance(op, ast.In):
                    result = left in right
                elif isinstance(op, ast.NotIn):
                    result = left not in right
                else:
                    return UNKNOWN
            except (TypeError, ValueError):
                return UNKNOWN
            if not result:
                return False
            left = right
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        vals = [evaluate(v, values) for v in node.elts]
        return vals if all(not isinstance(v, dict) for v in vals) else UNKNOWN
    return UNKNOWN


@dataclass
class Model:
    parameters: list
    defaults: dict
    domains: dict
    body: list
    calls: list
    annotations: dict[str, str] = field(default_factory=dict)
    mapping_examples: list = field(default_factory=list)


def _mapping_examples(function, parameters):
    """Propose linked keys and rows for a guarded lookup, without running a loop."""
    body = function.body[1:] if ast.get_docstring(function) is not None else function.body
    if not body or not isinstance(body[0], ast.For):
        return []
    loop = body[0]
    iterable = loop.iter
    if isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Name):
        if iterable.func.id != "sorted" or len(iterable.args) != 1 or iterable.keywords:
            return []
        iterable = iterable.args[0]
    if not isinstance(iterable, ast.Name) or not isinstance(loop.target, ast.Name):
        return []
    match loop.body:
        case [
            ast.Assign(
                targets=[ast.Name(id=item)],
                value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id=entries), attr="get"),
                    args=[ast.Name(id=key)],
                    keywords=[],
                ),
            ),
            ast.If(
                test=ast.Compare(left=ast.Name(id=guard), ops=[ast.Is()], comparators=[ast.Constant(value=None)]),
                body=[ast.Return() | ast.Continue() | ast.Raise()],
                orelse=[],
            ),
            ast.If(
                test=ast.Compare(
                    left=ast.Subscript(value=ast.Name(id=receiver), slice=ast.Constant(value=0)),
                    ops=[ast.Eq()],
                    comparators=[ast.Constant(value=literal)],
                )
            ),
            *_,
        ]:
            keys = iterable.id
            if not (
                item == guard == receiver
                and key == loop.target.id
                and isinstance(literal, str)
                and len({entries, keys, item, key}) == 4
                and {entries, keys} <= set(parameters)
                and item not in parameters
                and key not in parameters
            ):
                return []
            # One key is shared by the two arguments. A Cartesian product
            # would silently turn the matching example into a missing-key case.
            other = "other" if literal != "other" else "different"
            return [
                ("empty", {keys: [], entries: {}}),
                ("missing", {keys: ["key"], entries: {}}),
                ("match", {keys: ["key"], entries: {"key": [literal]}}),
                ("other", {keys: ["key"], entries: {"key": [other]}}),
            ]
    return []


def python_model(source, line):
    tree = ast.parse(source)
    function = min(
        (
            n
            for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and min([n.lineno] + [d.lineno for d in n.decorator_list]) <= line <= n.body[0].lineno
        ),
        key=lambda n: (n.end_lineno or n.lineno) - n.lineno,
        default=None,
    )
    if function is None:
        raise ValueError("Indexed function could not be located in current source")
    args = function.args
    params = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs if a.arg not in ("self", "cls")]
    if args.vararg:
        params.append("*" + args.vararg.arg)
    if args.kwarg:
        params.append("**" + args.kwarg.arg)
    defaults = {
        a.arg: evaluate(v, {})
        for a, v in zip(
            args.posonlyargs + args.args,
            [None] * (len(args.posonlyargs + args.args) - len(args.defaults)) + args.defaults,
        )
        if v is not None
    }
    defaults.update({a.arg: evaluate(v, {}) for a, v in zip(args.kwonlyargs, args.kw_defaults) if v is not None})
    enums = {
        n.name: [
            f"{n.name}.{s.targets[0].id}"
            for s in n.body
            if isinstance(s, ast.Assign) and isinstance(s.targets[0], ast.Name)
        ]
        for n in tree.body
        if isinstance(n, ast.ClassDef)
        and any(isinstance(b, ast.Name) and b.id in ("Enum", "IntEnum", "StrEnum") for b in n.bases)
    }
    domains, annotations = {}, {}
    for arg in args.posonlyargs + args.args + args.kwonlyargs:
        annotation = ast.unparse(arg.annotation) if arg.annotation else ""
        if isinstance(arg.annotation, ast.Constant) and isinstance(arg.annotation.value, str):
            annotation = arg.annotation.value
        annotations[arg.arg] = annotation
        if annotation == "bool":
            domains[arg.arg] = [False, True]
        elif annotation in enums:
            domains[arg.arg] = enums[annotation]
        elif annotation.startswith("Literal[") and isinstance(arg.annotation, ast.Subscript):
            elts = arg.annotation.slice.elts if isinstance(arg.annotation.slice, ast.Tuple) else [arg.annotation.slice]
            domains[arg.arg] = [evaluate(v, {}) for v in elts]

    def statements(nodes):
        out = []
        for n in nodes:
            if isinstance(n, ast.If):
                out.append(("if", n.lineno, n.test, statements(n.body), statements(n.orelse)))
            elif isinstance(n, ast.Match):
                fallback = []
                for case in reversed(n.cases):
                    pattern = case.pattern
                    if isinstance(pattern, ast.MatchAs) and pattern.pattern is None:
                        if pattern.name is None and case.guard is None:
                            fallback = statements(case.body)
                        else:
                            fallback = [("unknown", pattern.lineno, ast.Name(id="__unknown"))]
                        continue
                    if isinstance(pattern, ast.MatchValue):
                        rhs = pattern.value
                    elif isinstance(pattern, ast.MatchSingleton):
                        rhs = ast.Constant(value=pattern.value)
                    else:
                        fallback = [("unknown", pattern.lineno, ast.Name(id="__unknown"))]
                        continue
                    condition = ast.Compare(left=n.subject, ops=[ast.Eq()], comparators=[rhs])
                    if case.guard:
                        condition = ast.BoolOp(op=ast.And(), values=[condition, case.guard])
                    fallback = [("if", pattern.lineno, condition, statements(case.body), fallback)]
                out.extend(fallback)
            elif isinstance(n, ast.Return):
                out.append(("return", n.lineno, n.value or ast.Constant(value=None)))
            elif isinstance(n, ast.Raise):
                out.append(("raise", n.lineno, ast.Constant(value=ast.unparse(n.exc) if n.exc else "reraise")))
            elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant):
                continue
            elif isinstance(n, ast.Pass):
                continue
            else:
                out.append(("unknown", n.lineno, ast.Name(id="__unknown")))
        return out

    def scope_nodes(node):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                yield from scope_nodes(child)

    calls = []
    for n in (node for statement in function.body for node in scope_nodes(statement)):
        if isinstance(n, ast.Call):
            name = (
                n.func.id if isinstance(n.func, ast.Name) else n.func.attr if isinstance(n.func, ast.Attribute) else ""
            )
            calls.append(
                (
                    name,
                    n.lineno,
                    [evaluate(a, {}) for a in n.args],
                    {k.arg: evaluate(k.value, {}) for k in n.keywords if k.arg},
                    ast.unparse(n.func),
                )
            )
    return Model(
        params, defaults, domains, statements(function.body), calls, annotations, _mapping_examples(function, params)
    )


def _js_test_helper_calls(nodes, source, line, target):
    """Recover sibling test calls collapsed into a single module-to-helper edge."""
    from roam.languages.javascript_lang import JavaScriptExtractor

    extractor = JavaScriptExtractor()
    extractor._binding_cache = {}
    name, declaration_line = target

    def in_test(call):
        # A test may belong to any number of suites. Stop at unrelated
        # callbacks, class bodies, and named functions with their own owner.
        found_test = False
        node = call.parent
        while node is not None:
            if node.type in extractor._CLASS_NODES:
                return False
            if node.type in extractor._FUNCTION_NODES:
                args = node.parent
                if args.type != "arguments" or args.parent.type != "call_expression":
                    return False
                allowed = {"describe", "suite"} if found_test else {"it", "test"}
                callee = args.parent.child_by_field_name("function")
                params = [c for c in args.named_children if c.type != "comment"]
                if (
                    not callee
                    or callee.type != "identifier"
                    or callee.text.decode() not in allowed
                    or len(params) < 2
                    or params[1] != node
                    or extractor._lexical_binding(args.parent, callee.text.decode(), source)
                ):
                    return False
                found_test = True
            node = node.parent
        return found_test

    matches = []
    for node in nodes:
        if node.type != "call_expression":
            continue
        callee = node.child_by_field_name("function")
        if not callee or callee.type != "identifier" or callee.text.decode() != name:
            continue
        binding = extractor._lexical_binding(node, name, source)
        if (
            binding
            and binding.indexed_owner
            and binding.declaration.type == "function_declaration"
            and binding.declaration.start_point.row + 1 == declaration_line
            and in_test(node)
        ):
            matches.append(node)
    if any(n.start_point.row + 1 == line for n in matches):
        return matches
    return None


def js_model(source, line, language, *, module_target=None):
    from roam.commands.changed_files import parse_source_with_grammar

    tree, parsed, _ = parse_source_with_grammar(source.encode(), language)
    if tree is None or tree.root_node.has_error:
        raise ValueError("Current source contains parse errors")
    nodes = list(walk(tree.root_node))
    functions = [
        n
        for n in nodes
        if n.type in ("function_declaration", "arrow_function", "method_definition", "function_expression")
        and n.start_point.row + 1 <= line <= n.end_point.row + 1
    ]
    if not functions:
        raise ValueError("Indexed function could not be located in current source")
    function = min(functions, key=lambda n: n.end_byte - n.start_byte)
    enums = {}
    for node in nodes:
        if node.type == "enum_declaration":
            name = node.child_by_field_name("name").text.decode()
            body = node.child_by_field_name("body")
            enums[name] = [f"{name}.{(c.child_by_field_name('name') or c).text.decode()}" for c in body.named_children]
    params, defaults, domains, annotations = [], {}, {}, {}
    parameters = function.child_by_field_name("parameters")
    if parameters is None:
        parameters = function.child_by_field_name("parameter")
    for param in parameters.named_children if parameters and parameters.type == "formal_parameters" else [parameters]:
        if param is None:
            continue
        pattern = param.child_by_field_name("pattern") or param.child_by_field_name("left") or param
        name = pattern.text.decode()
        if pattern.type != "identifier":
            params.append(name)
            continue
        params.append(name)
        value = param.child_by_field_name("value") or param.child_by_field_name("right")
        if value:
            defaults[name] = evaluate(expression(value), {})
        annotation = param.child_by_field_name("type")
        if annotation:
            text = annotation.text.decode().lstrip(": ").strip()
            annotations[name] = text
            if text == "boolean":
                domains[name] = [False, True]
            elif text in enums:
                domains[name] = enums[text]
            else:
                literals = [
                    evaluate(expression(n.named_children[0]), {})
                    for n in walk(annotation)
                    if n.type == "literal_type" and n.named_children
                ]
                if literals and not any(n.type == "predefined_type" for n in walk(annotation)):
                    domains[name] = literals

    def statements(node):
        if node is None:
            return []
        if node.type in ("statement_block", "else_clause"):
            return [s for c in node.named_children for s in statements(c)]
        line = node.start_point.row + 1
        if node.type == "if_statement":
            return [
                (
                    "if",
                    line,
                    expression(node.child_by_field_name("condition")),
                    statements(node.child_by_field_name("consequence")),
                    statements(node.child_by_field_name("alternative")),
                )
            ]
        if node.type == "switch_statement":
            value = expression(node.child_by_field_name("value"))
            body = node.child_by_field_name("body")
            fallback = []
            cases = []
            for case in body.named_children:
                test = case.child_by_field_name("value")
                statements_nodes = [c for c in case.named_children if c != test]
                result = [s for c in statements_nodes for s in statements(c)]
                if test is None:
                    fallback = result
                else:
                    cases.append((case.start_point.row + 1, expression(test), result))
            for case_line, test, result in reversed(cases):
                condition = ast.Compare(left=value, ops=[StrictEq()], comparators=[test])
                if not result or all(s[0] == "if" for s in result):
                    result = [("unknown", case_line, ast.Name(id="__unknown"))]
                fallback = [("if", case_line, condition, result, fallback)]
            return fallback
        if node.type in ("return_statement", "throw_statement"):
            kind = "return" if node.type == "return_statement" else "throw"
            expr = expression(node.named_children[0]) if node.named_children else ast.Constant(value=None)
            if kind == "throw":
                expr = ast.Constant(value=node.text.decode().rstrip(";"))
            return [(kind, line, expr)]
        return [("unknown", line, ast.Name(id="__unknown"))]

    def scope_nodes(node):
        yield node
        for child in node.named_children:
            if child.type not in ("function_declaration", "arrow_function", "method_definition", "function_expression"):
                yield from scope_nodes(child)

    call_nodes = _js_test_helper_calls(nodes, parsed, line, module_target) if module_target else None
    calls = []
    for node in call_nodes or scope_nodes(function.child_by_field_name("body")):
        if node.type == "call_expression":
            callee = node.child_by_field_name("function")
            args = node.child_by_field_name("arguments")
            if callee and args:
                calls.append(
                    (
                        callee.text.decode().split(".")[-1],
                        node.start_point.row + 1,
                        [evaluate(expression(a), {}) for a in args.named_children],
                        {},
                        callee.text.decode(),
                    )
                )
    body_node = function.child_by_field_name("body")
    body = (
        statements(body_node)
        if body_node.type == "statement_block"
        else [("return", body_node.start_point.row + 1, expression(body_node))]
    )
    return Model(params, defaults, domains, body, calls, annotations)


def _truthiness_examples(annotation, default):
    """Propose branch representatives without inferring a finite input type."""
    text = "".join(annotation.split())
    if text in ("Optional[str]", "typing.Optional[str]"):
        text = "str|None"
    parts = set(text.split("|"))
    nullable = bool(parts & {"None", "null"})
    types = parts - {"None", "null", "undefined"}
    if types in ({"str"}, {"string"}) or (not text and isinstance(default, str)):
        values = ["", default if isinstance(default, str) and default else "x"]
    elif types in ({"int"}, {"float"}, {"number"}) or (not text and type(default) in (int, float)):
        values = [0, 1]
    elif not text or types in ({"bool"}, {"boolean"}):
        values = [False, True]
    else:
        return []
    if nullable:
        values.append(None)
    if "undefined" in parts:
        values.append({"kind": "undefined"})
    return values


def dimensions(model):
    domains = {p: list(model.domains.get(p, [])) for p in model.parameters}
    bounded = set(model.domains)
    truth_tests = set()
    conditions = []

    def scan(body):
        for s in body:
            if s[0] == "if":
                conditions.append(s[2])
                scan(s[3])
                scan(s[4])
            elif s[0] == "return" and isinstance(s[2], (ast.BoolOp, ast.UnaryOp, ast.Compare, ast.Call)):
                conditions.append(s[2])

    scan(model.body)
    for cond in conditions:
        for node in ast.walk(cond):
            if isinstance(node, ast.Compare):
                terms = [node.left] + node.comparators
                for left, right in zip(terms, terms[1:]):
                    if isinstance(left, ast.Name) and left.id in domains:
                        value = evaluate(right, {})
                        if isinstance(right, (ast.List, ast.Tuple, ast.Set)) and isinstance(value, list):
                            domains[left.id].extend(value)
                        elif value != UNKNOWN:
                            domains[left.id].append(value)
                    elif isinstance(right, ast.Name) and right.id in domains:
                        value = evaluate(left, {})
                        if value != UNKNOWN:
                            domains[right.id].append(value)

        def boolean_names(expr):
            if isinstance(expr, ast.Name) and expr.id in domains:
                truth_tests.add(expr.id)
            elif isinstance(expr, ast.BoolOp):
                for value in expr.values:
                    boolean_names(value)
            elif isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
                boolean_names(expr.operand)
            elif (
                isinstance(expr, ast.Call)
                and isinstance(expr.func, ast.Name)
                and expr.func.id == "bool"
                and len(expr.args) == 1
            ):
                boolean_names(expr.args[0])

        boolean_names(cond)
    result = []
    for p, vals in domains.items():
        if p in truth_tests and p not in bounded:
            vals.extend(_truthiness_examples(model.annotations.get(p, ""), model.defaults.get(p)))
        if p in model.defaults and model.defaults[p] != UNKNOWN:
            vals.append(model.defaults[p])
        unique = []
        for v in vals:
            if not any(type(v) is type(u) and v == u for u in unique):
                unique.append(v)
        # Keep the two branch representatives for an untyped flag. The
        # exhaustive bit describes the declared input domain, not its branches.
        flag_examples = p in truth_tests and unique and all(type(v) is bool for v in unique)
        if p not in bounded and not flag_examples:
            unique.append(OTHER if unique else UNKNOWN)
        result.append(
            {"name": p, "values": unique, "source": "annotation_and_branch_partitions", "exhaustive": p in bounded}
        )
    return result


def outcome(body, values):
    branches = []

    def run(statements):
        for s in statements:
            if s[0] == "if":
                decision = evaluate(s[2], values)
                if isinstance(decision, dict):
                    return {"kind": "unknown", "line": s[1]}
                branches.append({"line": s[1], "taken": bool(decision)})
                result = run(s[3] if decision else s[4])
                if result:
                    return result
            else:
                return {"kind": s[0], "line": s[1], "value": evaluate(s[2], values)}
        return None

    result = run(body) or {"kind": "fallthrough", "value": None}
    result["branches"] = branches
    return result


def combinations(dims, cap, pairwise):
    sizes = [len(d["values"]) for d in dims]
    total = math.prod(sizes)
    if not pairwise or len(dims) < 2:
        return list(itertools.islice(itertools.product(*(range(s) for s in sizes)), cap)), total, None
    # Construct rows from uncovered pairs; never materialize the cross-product.
    pairs = {
        (i, a, j, b)
        for i in range(len(sizes))
        for j in range(i + 1, len(sizes))
        for a in range(sizes[i])
        for b in range(sizes[j])
    }
    rows = []
    while pairs and len(rows) < cap:
        i, a, j, b = min(pairs)
        row = {i: a, j: b}
        for k, size in enumerate(sizes):
            if k not in row:

                def score(v):
                    return sum(
                        (min(k, x), v if k < x else y, max(k, x), y if k < x else v) in pairs for x, y in row.items()
                    )

                row[k] = max(range(size), key=score)
        values = tuple(row[k] for k in range(len(sizes)))
        rows.append(values)
        pairs.difference_update(
            (i, values[i], j, values[j]) for i in range(len(sizes)) for j in range(i + 1, len(sizes))
        )
    return rows, total, not pairs


def bind_call(model, positional, keywords):
    values = dict(model.defaults)
    values.update(zip(model.parameters, positional))
    values.update(keywords)
    return {p: values.get(p, UNKNOWN) for p in model.parameters}
