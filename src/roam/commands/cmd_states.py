"""Review a finite transition model without importing or executing a target.

SARIF is deliberately NOT emitted. Observations identify declared states,
not static findings with source locations.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

import click

from roam.capability import roam_capability
from roam.output.formatter import json_envelope, to_json

_LIMIT = 1024 * 1024
_LABEL = re.compile(r"[A-Za-z0-9._-]{1,96}")


class ModelError(ValueError):
    """A validation message safe to display."""


def _require(condition, message):
    if not condition:
        raise ModelError(message)


def _unique(items):
    result = {}
    for key, value in items:
        _require(key not in result, "Remove duplicate JSON keys.")
        result[key] = value
    return result


def _identifier(value):
    return isinstance(value, str) and _LABEL.fullmatch(value) is not None


def _names(values, cap, field):
    _require(
        isinstance(values, list)
        and 1 <= len(values) <= cap
        and all(_identifier(v) for v in values)
        and len(set(values)) == len(values),
        f"Supply 1 to {cap} distinct {field} identifiers using letters, digits, dot, underscore or dash.",
    )
    return sorted(values)


def _fields(row, required, optional=()):
    _require(
        isinstance(row, dict) and set(required) <= row.keys() <= set(required) | set(optional),
        "Use the documented fields for " + ", ".join(sorted(required)) + ".",
    )


def _status(row):
    status = row.get("status", "unknown")
    _require(status in ("pass", "fail", "unknown"), "Choose pass, fail or unknown.")
    if "evidence" in row or status != "unknown":
        _require(_identifier(row.get("evidence")), "Supply a short evidence ID for each measured result.")
    return status


@dataclass
class Model:
    checks: list[str]
    states: dict[str, dict]
    readings: dict[str, dict]
    excluded: int
    start: str | None
    goal: str | None
    edges: list[dict]


def parse_model(doc):
    _fields(doc, ("schema", "axes", "checks", "observations"), ("exclude", "cutover"))
    _require(doc["schema"] == "roam-transition-v1", "Use schema roam-transition-v1.")
    raw = doc["axes"]
    _require(isinstance(raw, dict), "Supply axes as a JSON object.")
    names = _names(list(raw), 8, "axis")
    axes = {name: _names(raw[name], 32, "axis value") for name in names}
    checks = _names(doc["checks"], 16, "check")
    size = math.prod(len(v) for v in axes.values())
    _require(size <= 4096, "Reduce the unfiltered product to 4096 states.")

    exclude = doc.get("exclude", [])
    _require(isinstance(exclude, list) and len(exclude) <= 128, "Supply up to 128 exclusions.")
    for pattern in exclude:
        _require(
            isinstance(pattern, dict) and pattern and all(k in axes and v in axes[k] for k, v in pattern.items()),
            "Use nonempty exclusions matching declared axis values.",
        )
    ids, states, readings = {}, {}, {}
    for combo in itertools.product(*axes.values()):
        at = dict(zip(names, combo))
        if any(all(at[k] == v for k, v in pattern.items()) for pattern in exclude):
            continue
        key = f"s{len(states)}"
        ids[combo] = key
        states[key] = {"id": key, "at": at, "status": "unknown", "missing_checks": checks}
        _require(len(states) <= 128, "Narrow the model to 128 allowed states.")
    _require(states, "Allow at least one state.")

    def resolve(at):
        _require(
            isinstance(at, dict) and at.keys() == axes.keys() and all(_identifier(x) for x in at.values()),
            "Bind each declared axis exactly once.",
        )
        key = ids.get(tuple(at[k] for k in names))
        _require(key is not None, "Use an allowed combination of axis values.")
        return key

    observations = doc["observations"]
    _require(isinstance(observations, list), "Supply observations as a list.")
    for row in observations:
        _fields(row, ("at", "values"), ("status", "evidence"))
        key = resolve(row["at"])
        _require(key not in readings, "Use one observation per state. Add a history axis for repeated runs.")
        values = row["values"]
        _require(isinstance(values, dict) and values.keys() <= set(checks), "Use only declared check names.")
        _require(
            all(v is None or type(v) in (bool, int) or _identifier(v) for v in values.values()),
            "Use Boolean, integer or short identifier readings. Omit unknown readings or supply null.",
        )
        readings[key] = {k: (type(v), v) for k, v in values.items() if v is not None}
        missing = [k for k in checks if k not in readings[key]]
        status = _status(row)
        if readings[key]:
            _require(_identifier(row.get("evidence")), "Supply an evidence ID for observed values.")
        states[key].update(
            missing_checks=missing,
            evidence=row.get("evidence"),
            status="unknown" if status == "pass" and missing else status,
        )

    start = goal = None
    edges = []
    if "cutover" in doc:
        plan = doc["cutover"]
        _fields(plan, ("start", "goal", "transitions"))
        start, goal = resolve(plan["start"]), resolve(plan["goal"])
        _require(start != goal, "Choose distinct start and goal states.")
        steps = plan["transitions"]
        _require(isinstance(steps, list) and len(steps) <= 1024, "Supply up to 1024 directed transitions.")
        seen = set()
        for edge in steps:
            _fields(edge, ("from", "to", "phase", "status"), ("evidence",))
            a, b = resolve(edge["from"]), resolve(edge["to"])
            _require(a != b, "Use distinct transition endpoints. Include retained state in the axes.")
            phase = edge["phase"]
            _require(phase in ("forward", "rollback", "both"), "Use forward, rollback or both.")
            status = _status(edge)
            for role in ("forward", "rollback") if phase == "both" else (phase,):
                _require((role, a, b) not in seen, "Give each directed step one status per phase.")
                seen.add((role, a, b))
                edges.append({"from": a, "to": b, "phase": role, "status": status, "evidence": edge.get("evidence")})
    return Model(checks, states, readings, size - len(states), start, goal, edges)


def _minimum(masks, target):
    """Cover every demonstrably different pair, using a stable lexical tie break."""
    from roam.commands.case_table_analysis import _separation_batches

    choices = {}
    for name in sorted(masks):
        if mask := masks[name] & target:
            choices.setdefault(mask, (name,))
    if len(choices) <= 10:
        return [r[0] for r in _separation_batches(choices)[target]]
    # Avoid materializing the full lattice of 8,128-bit unions. At most 16
    # checks, so even exhaustive search visits at most 65,536 subsets.
    for n in range(1, len(choices) + 1):
        for group in itertools.combinations(choices, n):
            union = 0
            for mask in group:
                union |= mask
            if union == target:
                return [choices[m][0] for m in group]
    raise AssertionError("target must be the union of supplied masks")


def state_report(model, using=()):
    _require(set(using) <= set(model.checks), "Choose --using values from the declared checks.")
    masks = dict.fromkeys(model.checks, 0)
    pairs = list(itertools.combinations(model.states, 2))
    uncertain = tied = hidden = opposing = pass_unknown = 0
    chosen = set(using)
    witnesses = []
    for i, (a, b) in enumerate(pairs):
        left, right = model.readings.get(a, {}), model.readings.get(b, {})
        diff = [k for k in model.checks if k in left and k in right and left[k] != right[k]]
        if {model.states[a]["status"], model.states[b]["status"]} == {"pass", "fail"}:
            opposing |= 1 << i
        elif {model.states[a]["status"], model.states[b]["status"]} == {"pass", "unknown"}:
            pass_unknown |= 1 << i
        for k in diff:
            masks[k] |= 1 << i
        if not diff:
            if len(left) == len(right) == len(model.checks):
                tied += 1
                reason = "identical_readings"
            else:
                uncertain += 1
                reason = "missing_observations"
        elif chosen and chosen.isdisjoint(diff):
            hidden += 1
            reason = "missed_by_selection"
        else:
            continue
        if len(witnesses) < 10:
            witnesses.append({"pair": [a, b], "reason": reason, "distinguishing_checks": diff})
    target = used = 0
    for k, mask in masks.items():
        target |= mask
        if k in using:
            used |= mask
    selected = _minimum(masks, target)
    complete = sum(not state["missing_checks"] for state in model.states.values())
    unknown_outcomes = sum(state["status"] == "unknown" for state in model.states.values())
    partial = complete < len(model.states) or bool(unknown_outcomes)
    blind = opposing & ~target
    missed = (opposing & ~used).bit_count() if chosen else None
    outcome_checks = _minimum(masks, opposing) if opposing and not blind else None

    def first_pair(mask):
        return list(pairs[(mask & -mask).bit_length() - 1]) if mask else None

    boundary = opposing | pass_unknown
    missing_boundary = boundary & ~target
    boundary_checks = outcome_checks
    if pass_unknown:
        boundary_checks = None if missing_boundary else _minimum(masks, boundary)
    hidden_unknown = pass_unknown
    for name in outcome_checks or ():
        hidden_unknown &= ~masks[name]
    separation = "1 check separates" if len(selected) == 1 else f"{len(selected)} checks separate"
    verdict = (
        f"{complete}/{len(model.states)} states have all readings. "
        f"{separation} {target.bit_count()}/{len(pairs)} pairs. "
        f"{uncertain} unresolved, {tied} identical."
    )
    if unknown_outcomes:
        verdict += f" {unknown_outcomes} outcomes unknown."
    if opposing:
        verdict += f" {blind.bit_count()}/{opposing.bit_count()} pass/fail pairs remain indistinguishable."
    if outcome_checks and hidden_unknown:
        verdict += f" Pass/fail checks alone miss {hidden_unknown.bit_count()} pass/unknown pairs."
    if using:
        verdict += f" Selection misses {hidden} separable pairs."
        if opposing:
            verdict += f" Selection leaves {missed} pass/fail pairs indistinguishable."
    return {
        "summary": dict(
            verdict=verdict,
            status="incomplete" if partial else "compared",
            partial_success=partial,
            complete_states=complete,
            unknown_outcomes=unknown_outcomes,
            unseparated_opposing_pairs=blind.bit_count(),
            pairs=len(pairs),
            separated_pairs=target.bit_count(),
            unknown_pairs=uncertain,
            identical_pairs=tied,
            minimum_checks=len(selected),
        ),
        "selected_checks": selected,
        "pass_boundary": dict(
            pairs=boundary.bit_count(),
            unseparated=missing_boundary.bit_count(),
            minimum_checks=boundary_checks,
            unknown_pairs_hidden_by_outcome_checks=hidden_unknown.bit_count() if outcome_checks else None,
            first_hidden=first_pair(hidden_unknown) if outcome_checks else None,
            first_unseparated=first_pair(missing_boundary),
        ),
        "outcomes": dict(
            opposing_pairs=opposing.bit_count(),
            unseparated=blind.bit_count(),
            first_unseparated=first_pair(blind),
            missed_by_selection=missed,
            minimum_checks=outcome_checks,
        ),
        "selection": dict(
            using=sorted(set(using)),
            separated=used.bit_count(),
            missed=hidden,
            add_checks=_minimum(masks, target & ~used),
        )
        if using
        else None,
        "witnesses": witnesses,
        "omitted_witnesses": uncertain + tied + hidden - len(witnesses),
        "scope": "Minimum for the supplied readings on allowed states. Observed separation does not establish correctness or validate future runs.",
    }


def _display(result):
    print_line = click.echo
    print_line("VERDICT: " + result["summary"]["verdict"])
    if "selected_checks" in result:
        print_line("Minimum checks  " + (", ".join(result["selected_checks"]) or "(none)"))
        outcomes = result["outcomes"]
        if outcomes["first_unseparated"]:
            print_line("Opposing outcomes  " + " / ".join(outcomes["first_unseparated"]))
        if outcomes["minimum_checks"]:
            print_line("Pass/fail checks  " + ", ".join(outcomes["minimum_checks"]))
        boundary = result["pass_boundary"]
        if boundary["first_hidden"]:
            print_line("Pass and unknown look alike under pass/fail checks  " + " / ".join(boundary["first_hidden"]))
        if boundary["pairs"] != outcomes["opposing_pairs"]:
            if boundary["minimum_checks"]:
                print_line("Pass versus all others  " + ", ".join(boundary["minimum_checks"]))
            else:
                print_line("Unresolved pass comparison  " + " / ".join(boundary["first_unseparated"]))
        if result["selection"]:
            print_line("Add to selection  " + (", ".join(result["selection"]["add_checks"]) or "(none)"))
        for item in result["witnesses"]:
            print_line(" / ".join(item["pair"]) + "  " + item["reason"])
    if result.get("forward_path"):
        label = "Forward" if result["summary"]["status"] == "supported" else "Candidate only"
        print_line(label + "  " + " -> ".join(result["forward_path"]))
        if result["goal_return_path"]:
            print_line("From goal  " + " -> ".join(result["goal_return_path"]))
        for step in result["return_steps"]:
            print_line(f"Return  {step['from']} -> {step['to']}  {step['status']}")
    for example in result.get("failed_examples", []):
        print_line(f"Failed {example['phase']}  {example['from']} -> {example['to']}  {example['evidence']}")
    if result.get("shared_evidence"):
        print_line("Check reused evidence  " + ", ".join(result["shared_evidence"]))
    for gap in result.get("issues", []):
        print_line("Review  " + "  ".join(gap.values()))
    for state in result["states"]:
        at = ", ".join(f"{k}={v}" for k, v in state["at"].items())
        missing = ", ".join(state["missing_checks"])
        print_line(f"{state['id']}  {at}  {state['status']}" + (f"  missing {missing}" if missing else ""))
    print_line(result["scope"])


def emit_review(ctx, command, path, analyze):
    """Report only the current file. A repository index cannot establish input freshness."""
    opts = ctx.obj or {}
    digest = None
    try:
        source = Path(path)
        _require(source.is_file(), "Supply a readable JSON file.")
        with source.open("rb") as stream:
            data = stream.read(_LIMIT + 1)
        _require(len(data) <= _LIMIT, "Reduce the model to 1 MiB.")
        digest = hashlib.sha256(data).hexdigest()
        model = parse_model(json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique))
        report = analyze(model)
    except (OSError, ValueError, RecursionError, OverflowError) as exc:
        # Never echo an input fragment or path in an error.
        message = str(exc) if isinstance(exc, ModelError) else "Supply a readable UTF-8 JSON model."
        verdict = "Invalid transition model. " + message
        if opts.get("json"):
            click.echo(
                to_json(
                    json_envelope(
                        command,
                        summary=dict(status="invalid", partial_success=True, verdict=verdict),
                        input_sha256=digest,
                        persist_response=False,
                        allow_cache=False,
                        include_index_metadata=False,
                    )
                )
            )
        else:
            click.echo("VERDICT: " + verdict)
        ctx.exit(2)
    report["summary"].update(states=len(model.states), excluded_states=model.excluded)
    report.update(input_sha256=digest, states=list(model.states.values()), checks=model.checks)
    if opts.get("json"):
        click.echo(
            to_json(
                json_envelope(
                    command,
                    budget=opts.get("budget", 0),
                    persist_response=False,
                    allow_cache=False,
                    include_index_metadata=False,
                    **report,
                )
            )
        )
    else:
        _display(report)


@roam_capability(
    name="states",
    category="reports",
    summary="Find a minimum set of checks separating observed state pairs",
    displaces=("manual_state_enumeration",),
    ai_safe=True,
    requires_index=False,
    mcp_expose=True,
    mcp_preset=("full",),
    side_effect=False,
    stale_sensitive=False,
    inputs=("path",),
    outputs=("selected_checks", "witnesses", "states"),
)
@click.command("states")
@click.argument("path")
@click.option("--using", multiple=True, help="Audit a check already in use. Repeat to specify a set.")
@click.pass_context
def states_cmd(ctx, path, using):
    """Find which checks distinguish states in a roam-transition-v1 JSON file.

    Replace manual comparison of observed combinations with an exact minimum
    check set. See docs/concepts/detector-evidence.md for the input format.
    """
    emit_review(ctx, "states", path, lambda model: state_report(model, using))
