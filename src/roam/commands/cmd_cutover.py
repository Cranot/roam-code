"""Review forward and return paths in a finite, explicitly observed model.

SARIF is deliberately NOT emitted. A missing return is a property of the
supplied transition graph without a source location.
"""

from __future__ import annotations

from collections import defaultdict, deque

import click

from roam.capability import roam_capability
from roam.commands.cmd_states import ModelError, emit_review


def _tree(start, edges, allowed, statuses, backward=False):
    """Shortest paths, with original directed evidence on each tree edge."""
    if start not in allowed:
        return {}
    source, dest = ("to", "from") if backward else ("from", "to")
    adj = defaultdict(list)
    for edge in edges:
        if edge["status"] in statuses and edge[dest] in allowed:
            adj[edge[source]].append(edge)
    queue = deque([start])
    tree = {start: None}
    while queue:
        for edge in adj[queue.popleft()]:
            node = edge[dest]
            if node not in tree:
                tree[node] = edge
                queue.append(node)
    return tree


def cutover_report(model):
    """Select a supported path before considering any shorter uncertain path."""
    start, goal = model.start, model.goal
    if start is None:
        raise ModelError("Supply a cutover with start, goal and transitions.")
    edges = sorted(model.edges, key=lambda e: (e["from"], e["to"]))
    forward = [e for e in edges if e["phase"] == "forward"]
    rollback = [e for e in edges if e["phase"] == "rollback"]
    all_states = set(model.states)
    all_status = {"pass", "fail", "unknown"}
    possible = {"pass", "unknown"}
    topology = _tree(start, rollback, all_states, all_status, True)
    # A missing return is an open question. A declared return containing a
    # failed step is unavailable. Neither qualifies a rollout for support.
    no_return = all_states - topology.keys()
    issues = []
    path = []
    steps = []
    returns = []
    for status, accepted in (("supported", {"pass"}), ("unknown", possible), ("blocked", all_status)):
        allowed = {s for s, v in model.states.items() if v["status"] in accepted}
        back = _tree(start, rollback, allowed, accepted, True)
        viable = set(back)
        if status != "supported":
            viable.update(allowed & no_return)
        tree = _tree(start, forward, viable, accepted)
        if goal in tree:
            break
    if goal not in tree:
        status = "unknown"
        issues.append({"reason": "no_forward_path", "from": start, "to": goal})
    else:
        cursor = goal
        while cursor != start:
            step = tree[cursor]
            steps.append(step)
            cursor = step["from"]
        steps.reverse()
        path = [start] + [step["to"] for step in steps]
        # Share return suffixes and keep the output linear in the state count.
        visited = {start}
        for node in path:
            if node in no_return:
                issues.append({"reason": "no_return_path", "state": node})
                continue
            while node not in visited:
                visited.add(node)
                step = back[node]
                returns.append(step)
                node = step["to"]
        for node in dict.fromkeys(path + [e["to"] for e in returns]):
            result = model.states[node]["status"]
            if result != "pass":
                issues.append({"reason": "state_" + result, "state": node})
        for step in steps + returns:
            if step["status"] != "pass":
                issues.append({"reason": step["phase"] + "_" + step["status"], "from": step["from"], "to": step["to"]})
    # return_steps shares suffixes across the rollout. Its encounter order
    # need not be the order of travel when returning from the goal.
    goal_return_path = []
    if status == "supported":
        cursor = goal
        goal_return_path.append(cursor)
        while cursor != start:
            cursor = back[cursor]["to"]
            goal_return_path.append(cursor)
    unknown_states = sum(s["status"] == "unknown" for s in model.states.values())
    unknown_steps = sum(s["status"] == "unknown" for s in edges)
    failures = [edge for edge in edges if edge["status"] == "fail"]
    references = defaultdict(set)
    for edge in edges:
        if edge["evidence"]:
            references[edge["evidence"]].add((edge["from"], edge["to"]))
    shared = sorted(key for key, pairs in references.items() if len(pairs) > 1)
    verdict = {
        "supported": f"Supplied results support {len(steps)} forward steps with a return from every step.",
        "unknown": "Insufficient evidence for a forward path with a return from every step.",
        "blocked": "Failures block every declared rollout with its required returns.",
    }[status]
    if issues:
        verdict += " Review " + ", ".join(issues[0].values()) + "."
    if failures:
        verdict += f" {len(failures)} directed steps failed."
    if shared:
        verdict += f" Review {len(shared)} evidence IDs used for different steps."
    if unknown_states or unknown_steps:
        verdict += f" Model has {unknown_states} unknown states and {unknown_steps} unknown steps."
    return {
        "summary": dict(
            verdict=verdict,
            status=status,
            partial_success=status == "unknown" or bool(unknown_states or unknown_steps or shared),
            unknown_states=unknown_states,
            unknown_steps=unknown_steps,
            failed_steps=len(failures),
            reused_step_ids=len(shared),
        ),
        "start": start,
        "goal": goal,
        "forward_path": path,
        "forward_steps": steps,
        "return_steps": returns,
        "goal_return_path": goal_return_path,
        "issues": issues,
        "failed_examples": failures[:5],
        "shared_evidence": shared[:5],
        "scope": "Directed steps and evidence IDs supplied by the caller. Only a supported path has passing evidence throughout. No target executed or evidence authenticated.",
    }


@roam_capability(
    name="cutover",
    category="reports",
    summary="Check rollout and rollback paths against supplied observations",
    displaces=("manual_rollout_review",),
    ai_safe=True,
    requires_index=False,
    mcp_expose=True,
    mcp_preset=("full",),
    side_effect=False,
    stale_sensitive=False,
    inputs=("path",),
    outputs=("forward_path", "return_steps", "goal_return_path", "issues"),
)
@click.command("cutover")
@click.argument("path")
@click.pass_context
def cutover_cmd(ctx, path):
    """Review rollout and rollback evidence in a roam-transition-v1 JSON file.

    Replace manual tracing of deployment steps with a shortest supported
    route requiring a return after every step. See docs/concepts/detector-evidence.md.
    """
    emit_review(ctx, "cutover", path, cutover_report)
