"""Detect suboptimal algorithms and suggest better approaches (algo command)."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path, PurePosixPath, PureWindowsPath

import click

from roam.capability import roam_capability
from roam.catalog.fixes import get_fix
from roam.catalog.tasks import get_task, get_tip
from roam.commands.resolve import ensure_index
from roam.db.connection import open_db
from roam.output.confidence import confidence_level_rank
from roam.output.formatter import abbrev_kind, echo_text_warnings, json_envelope, to_json


def _resolve_scope_file_ids(conn, scope_paths) -> tuple[set[int], list[str]]:
    """Map ``--path`` values to indexed file ids.

    Each value matches an exact indexed path OR, as a directory, every
    indexed path under it (prefix match on the normalized form). Returns
    ``(file_ids, misses)`` — misses are values that matched nothing, so
    the caller can disclose them instead of silently scanning zero files.
    """
    ids: set[int] = set()
    misses: list[str] = []
    for raw in scope_paths:
        literal = str(raw).replace("\\", "/")
        path = PurePosixPath(literal)
        if not literal or path.is_absolute() or PureWindowsPath(literal).drive or ".." in path.parts:
            misses.append(str(raw))
            continue
        norm = path.as_posix()
        if norm == ".":
            rows = conn.execute("SELECT id FROM files")
        else:
            # Indexed, literal prefix range. "0" immediately follows "/" in
            # binary order, so "src/" descendants qualify and "src2/" does not.
            rows = conn.execute(
                "SELECT id FROM files WHERE path = ? OR (path >= ? AND path < ?)",
                (norm, norm + "/", norm + "0"),
            )
        matched = False
        for (fid,) in rows:
            ids.add(int(fid))
            matched = True
        if not matched:
            misses.append(str(raw))
    return ids, misses


def _review_site(finding):
    """Match the same review question, independently of its rank."""
    from roam.output.sarif import algo_review_digest

    if not isinstance(finding, dict) or not all(
        isinstance(finding.get(key), str) and finding[key] for key in ("task_id", "location")
    ):
        raise ValueError("missing finding identity")
    evidence = finding.get("evidence", {})
    if not isinstance(evidence, dict):
        raise ValueError("invalid review evidence")
    selection = evidence.get("selection", {})
    use = evidence.get("result_use", {})
    if not isinstance(selection, dict) or not isinstance(use, dict):
        raise ValueError("invalid operation evidence")
    digest = algo_review_digest(finding)
    if digest is None:
        return None
    return (
        finding["task_id"],
        finding["location"],
        finding.get("symbol_name"),
        selection.get("occurrence", 1),
        use.get("column"),
        use.get("producer"),
        use.get("name"),
        digest,
    )


def _since_review(findings, filename):
    """Keep the live observations if the comparison itself cannot be trusted."""
    import json
    from collections import Counter

    try:
        baseline = json.loads(Path(filename).read_text(encoding="utf-8-sig"))
        if not isinstance(baseline, dict) or baseline.get("command", "algo") not in ("algo", "math"):
            raise ValueError("expected an algo report")
        rows = baseline.get("findings")
        summary = baseline.get("summary", {})
        meta = baseline.get("_meta", {})
        if not isinstance(rows, list) or not isinstance(summary, dict) or not isinstance(meta, dict):
            raise ValueError("expected an unabridged findings list")
        if (
            summary.get("truncated")
            or summary.get("partial_success")
            or "baseline" in summary
            or summary.get("detectors_failed")
            or meta.get("stale_index")
            or meta.get("index_state") == "stale"
            or meta.get("truncated")
            or any(summary.get(key, len(rows)) != len(rows) for key in ("total", "total_before_limit"))
        ):
            raise ValueError("partial, paged or differential report")
        keys = Counter(_review_site(row) for row in rows)
    except (ValueError, OSError, TypeError, RecursionError) as exc:
        # Never use the valid prefix of a broken snapshot to hide current sites.
        return (
            findings,
            {"state": "unavailable"},
            (
                f"--since baseline unavailable ({type(exc).__name__}). Showing current candidates. "
                "Save a complete scan with roam --budget 0 --json algo --limit 0 and the same filters."
            ),
        )
    # Several distinct operations may share a legacy line-level identity.
    # A single reviewed row can close at most one current row.
    delta = []
    for finding in findings:
        key = _review_site(finding)
        if key is not None and keys[key]:
            keys[key] -= 1
        else:
            delta.append(finding)
    return (
        delta,
        {
            "state": "compared",
            "reference": len(rows),
            "current": len(findings),
            "matched": len(findings) - len(delta),
            "remaining": len(delta),
        },
        None,
    )


def _lookup_patterns(findings: list[dict]) -> list[dict]:
    """Group comparable questions before paging. Shared keys do not imply shared implementations."""
    groups = defaultdict(list)
    fields = ("field", "demand", "missing", "equality")
    for finding in findings:
        detail = (finding.get("evidence") or {}).get("lookup")
        if finding.get("task_id") == "repeated-lookup" and detail and not finding.get("suppressed"):
            key = tuple(detail[field] for field in fields)
            groups[key].append(finding["location"].rsplit(":", 1)[0])
    return [
        {**dict(zip(fields, key)), "sites": len(paths), "files": len(set(paths))}
        for key, paths in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
        if len(paths) > 1
    ][:5]


def _apply_task_cap(findings: list[dict], limit: int, max_per_task: int) -> tuple[list[dict], int]:
    """Apply a first-page per-task cap, then backfill to preserve limit."""
    if limit <= 0:
        # limit <= 0 means "no cap" (0 = all), matching the convention the sibling
        # list commands honor -- NOT "return nothing". Returning [] here was a silent
        # false-negative footgun (`roam algo --limit 0` showed zero findings).
        return list(findings), 0
    if max_per_task <= 0:
        return findings[:limit], 0

    selected: list[dict] = []
    deferred: list[dict] = []
    counts: dict[str, int] = {}
    deferred_count = 0

    for finding in findings:
        task_id = str(finding.get("task_id") or "")
        seen = counts.get(task_id, 0)
        if seen < max_per_task:
            selected.append(finding)
            counts[task_id] = seen + 1
        else:
            deferred.append(finding)
            deferred_count += 1

    if len(selected) >= limit:
        return selected[:limit], deferred_count

    selected.extend(deferred[: max(0, limit - len(selected))])
    return selected, deferred_count


def _reuse_body(target: str):
    """Bind the indexed symbol to exactly one definition in the same source snapshot."""
    import hashlib

    from roam.db.connection import find_project_root
    from roam.index.parser import parse_file
    from roam.languages.c_lang import CExtractor

    filename, _, name = target.replace("\\", "/").partition(":")
    filename = filename.removeprefix("./")
    if not filename or not name:
        raise ValueError("Supply --reuse-calls PATH:FUNCTION with the exact indexed relative path")
    ensure_index()
    with open_db(readonly=True) as conn:
        rows = conn.execute(
            "SELECT f.language, f.hash, s.name, s.line_start, s.line_end FROM symbols s "
            "JOIN files f ON f.id=s.file_id WHERE f.path=? AND (s.name=? OR s.qualified_name=?) "
            "AND s.kind IN ('function','method') LIMIT 2",
            (filename, name, name),
        ).fetchall()
    if not rows:
        raise ValueError("Choose an indexed C, C++ or Python function with --reuse-calls PATH:FUNCTION")
    if len(rows) > 1:
        raise ValueError("Ambiguous --reuse-calls target. Choose a unique indexed function or qualified name")
    language, digest, indexed_name, start, end = rows[0]
    if language not in {"c", "cpp", "python"}:
        raise ValueError("Use --reuse-calls on an indexed C, C++ or Python function")
    root = find_project_root().resolve()
    path = (root / filename).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("Choose a source file inside the project and run roam index")
    maximum = 8 * 1024 * 1024
    with path.open("rb") as stream:
        source = stream.read(maximum + 1)
    if len(source) > maximum:
        raise ValueError("Choose a source file up to 8 MiB")
    if hashlib.sha256(source).hexdigest() != digest:
        raise ValueError("Source differs from the index. Run roam index and retry")
    tree, _, _ = parse_file(path, language, source=source)
    if tree is None:
        raise ValueError(f"Unable to parse the source. Check the installed {language} grammar")
    stack = [tree.root_node]
    bodies = []
    while stack:
        node = stack.pop()
        if node.start_point[0] + 1 > start or node.end_point[0] + 1 < end:
            continue
        # Python indexes the decorator span but only the function body belongs in the review.
        definition = node
        if language == "python" and node.type == "decorated_definition":
            definition = node.child_by_field_name("definition")
        if (
            definition is not None
            and definition.type == "function_definition"
            and node.start_point[0] + 1 == start
            and definition.end_point[0] + 1 == end
        ):
            if language == "python":
                identifier = definition.child_by_field_name("name")
                actual = identifier.text.decode("utf-8") if identifier else None
            else:
                actual, _ = CExtractor()._parse_function_declarator(node.child_by_field_name("declarator"), source)
            body = definition.child_by_field_name("body")
            if actual == indexed_name and body is not None and not node.has_error:
                bodies.append(body)
            continue
        stack.extend(node.named_children)
    if len(bodies) != 1:
        raise ValueError("Could not verify one complete function definition. Check the source and run roam index")
    return bodies[0], digest, filename, language


def _reuse_groups(body, callee: str, slots: list[int], limit: int, *, python=False):
    """Compare exact argument bytes locally. Only locations and slot numbers leave this function."""
    from roam.index.complexity import _call_argument_nodes

    direct = callee.encode()
    groups = defaultdict(list)
    total = excluded = short = unsupported = argument_bytes = 0
    nested_scopes = {"function_definition", "lambda_expression", "class_specifier", "struct_specifier"}
    call_type = "call" if python else "call_expression"
    if python:
        if "::" in callee:
            raise ValueError("Use a bare Python function name with --callee")
        nested_scopes.update(
            (
                "lambda",
                "class_definition",
                "decorated_definition",
                "generator_expression",
                "list_comprehension",
                "set_comprehension",
                "dictionary_comprehension",
            )
        )
    stack = [(body, False)]
    while stack:
        node, nested = stack.pop()
        nested = nested or node.type in nested_scopes
        stack.extend((child, nested) for child in reversed(node.named_children))
        if node.type != call_type:
            continue
        fn = node.child_by_field_name("function")
        if fn is None or fn.type not in {"identifier", "qualified_identifier"} or fn.text != direct:
            continue
        argument_bytes += node.end_byte - node.start_byte
        if total + excluded >= 4096 or argument_bytes > 8 * 1024 * 1024:
            raise ValueError("Choose a smaller function with at most 4096 matching calls and 8 MiB of call expressions")
        if nested:
            excluded += 1
            continue
        total += 1
        nodes = [arg for arg in _call_argument_nodes(node) if arg.type not in {"comment", "line_continuation"}]
        if python:
            arguments = node.child_by_field_name("arguments")
            if arguments is not None and arguments.type == "generator_expression":
                nodes = [arguments]  # f(x for x in xs) has one argument and no argument_list node
        if len(nodes) > 64:
            raise ValueError("Choose calls with at most 64 arguments")
        if python and any(arg.type in {"keyword_argument", "list_splat", "dictionary_splat"} for arg in nodes):
            unsupported += 1
            continue
        if len(nodes) < max(slots):
            short += 1
            continue
        args = tuple(arg.text for arg in nodes)
        key = (len(args), tuple(args[i - 1] for i in slots))
        line, column = node.start_point
        groups[key].append((args, {"line": line + 1, "column": column + 1}))

    repeated = sorted((g for g in groups.values() if len(g) > 1), key=len, reverse=True)
    results = []
    remaining = 256
    for group in repeated[: limit or None]:
        if remaining < 2:
            break
        arity = len(group[0][0])
        different = [i + 1 for i in range(arity) if any(args[i] != group[0][0][i] for args, _ in group)]
        sites = [site for _, site in group[:remaining]]
        results.append({"arity": arity, "site_count": len(group), "differing_slots": different, "sites": sites})
        remaining -= len(sites)
    omitted = sum(map(len, repeated)) - (256 - remaining)
    verdict = (
        f"{len(repeated)} repeated input group{'s' if len(repeated) != 1 else ''} "
        f"across {total} source call site{'s' if total != 1 else ''}"
    )
    if excluded:
        verdict += f". Excluded {excluded} matching call{'s' if excluded != 1 else ''} in nested scopes"
    if short:
        verdict += f". Skipped {short} call{'s' if short != 1 else ''} missing selected slots"
    if unsupported:
        verdict += f". Skipped {unsupported} call{'s' if unsupported != 1 else ''} with keyword or unpacked arguments"
    if omitted:
        verdict += f". Omitted {omitted} repeated site{'s' if omitted != 1 else ''} from display"
    return {
        "verdict": verdict + ". Check control flow, mutation and result lifetime before reuse",
        "total_sites": total,
        "excluded_nested_sites": excluded,
        "eligible_sites": total - short - unsupported,
        "unsupported_arguments": unsupported,
        "insufficient_arity": short,
        "repeated_groups": len(repeated),
        "omitted_groups": len(repeated) - len(results),
        "omitted_sites": omitted,
        "partial_success": bool(short or unsupported or omitted),
    }, results


def _work_sites(path, source, callee):
    """Review a single working snapshot without consulting a possibly stale index."""
    import ast

    from roam.parser_pack import get_parser

    suffix = path.suffix.lower()
    text = source.decode("utf-8-sig")
    if suffix == ".py":
        from roam.catalog.python_idioms import branch_only_work

        return branch_only_work(ast.parse(text), callee)
    if suffix in {".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx"}:
        if callee:
            raise ValueError("Use --callee with Python or Vue files")
        from roam.catalog.detectors import late_selection_work

        tree = get_parser("cpp").parse(source)
        if tree.root_node.has_error:
            raise ValueError("C++ syntax could not be resolved")
        return late_selection_work(tree.root_node, source)
    if suffix == ".vue":
        from roam.catalog.js_idioms import visible_projection_work
        from roam.languages.js_imports import component_script_source

        template = get_parser("vue").parse(source).root_node
        scripts = [n for n in template.named_children if n.type == "script_element"]
        if template.has_error or len(scripts) != 1:
            raise ValueError("Choose a parseable Vue component with one inline setup script")
        tag = scripts[0].named_children[0]
        attrs = {n.text.split(b"=")[0].strip() for n in tag.named_children if n.type == "attribute"}
        if b"setup" not in attrs or b"src" in attrs:
            raise ValueError("Use one inline Vue setup script")
        masked, language = component_script_source(source)
        root = get_parser(language).parse(masked).root_node
        if root.has_error:
            raise ValueError("Vue script syntax could not be resolved")
        return visible_projection_work(root, masked, template, callee)
    raise ValueError("Choose a Python, C++ or Vue setup file")


def _review_work(ctx, paths, callee, limit):
    import hashlib
    import re
    from pathlib import Path

    from roam.parser_pack import DownloadError, LanguageNotFoundError

    options = ctx.obj or {}
    root = Path.cwd().resolve()
    allowed = {"avoidable_work", "callee", "limit"}
    findings, snapshots, issues = [], [], []
    if options.get("sarif") or any(
        ctx.get_parameter_source(k) == click.core.ParameterSource.COMMANDLINE for k in ctx.params.keys() - allowed
    ):
        issues.append({"reason": "Use --avoidable-work with optional --limit and --callee in text or JSON"})
    elif len(paths) > 128 or limit < 0 or (callee is not None and not re.fullmatch(r"[a-zA-Z_]\w*", callee)):
        issues.append({"reason": "Choose up to 128 files, a nonnegative limit and a bare callee"})
    else:
        remaining = 16 * 1024 * 1024
        seen = set()
        for filename in paths:
            try:
                relative = Path(filename)
                if relative.anchor or ".." in relative.parts:
                    raise ValueError("Use paths relative to the current directory")
                file = relative.resolve()
                if not file.is_relative_to(root) or not file.is_file():
                    raise ValueError("Choose a regular file under the current directory")
                if file in seen:
                    raise ValueError("Supply each file once")
                seen.add(file)
                with file.open("rb") as stream:
                    source = stream.read(min(remaining, 2 * 1024 * 1024) + 1)
                remaining -= len(source)
                if remaining < 0 or len(source) > 2 * 1024 * 1024:
                    raise ValueError("Choose files up to 2 MiB each and 16 MiB combined")
                if not source.strip():
                    raise ValueError("Supply a nonempty source file")
                rows = list(_work_sites(file, source, callee))
                path = relative.as_posix()
                snapshots.append({"path": path, "sha256": hashlib.sha256(source).hexdigest()})
                findings.extend({"path": path, **row} for row in sorted(rows, key=lambda r: r["work_lines"][0]))
            except (
                OSError,
                ValueError,
                SyntaxError,
                RecursionError,
                RuntimeError,
                DownloadError,
                LanguageNotFoundError,
                LookupError,
            ) as exc:
                reason = str(exc) if type(exc) is ValueError else f"Cannot review source ({type(exc).__name__})"
                issues.append({"path": filename, "reason": reason})

    shown = findings[:limit] if limit else findings
    omitted = len(findings) - len(shown)
    status = "invalid_work_review" if not snapshots else "partial" if issues else "reviewed"
    sites = "site" if len(findings) == 1 else "sites"
    files = "file" if len(paths) == 1 else "files"
    verdict = f"Review {len(findings)} possible work {sites} in {len(snapshots)}/{len(paths)} {files}"
    helpers = sum(row["basis"] == "imported_projection" for row in findings)
    if helpers:
        verdict += f" ({helpers} imported helper {'call' if helpers == 1 else 'calls'} with unknown cost)"
    if issues:
        verdict = ("Partial review. " + verdict if snapshots else "No files reviewed") + ". " + issues[0]["reason"]
    if omitted:
        verdict += f" ({omitted} omitted by --limit)"
    summary = {
        "verdict": verdict,
        "status": status,
        "partial_success": bool(issues),
        "files_requested": len(paths),
        "files_scanned": len(snapshots),
        "candidates": len(findings),
        "imported_projections": helpers,
        "omitted": omitted,
    }
    definition = (
        "Source candidates only. Measure cost and verify effects before changing execution. "
        "One row per conditionally used assignment, gated recursive buffer or visibility binding and projection. "
        "Lines are one-based. Consumer lines are branch reads, intervening references or direct visibility-bound props."
    )
    if options.get("json"):
        click.echo(
            to_json(
                json_envelope(
                    "algo",
                    summary=summary,
                    mode="avoidable_work",
                    include_index_metadata=False,
                    agent_contract={
                        "facts": [verdict],
                        "risks": ["Measure cost and check effects on every consumer before moving work."]
                        if snapshots
                        else [issues[0]["reason"]],
                    },
                    definition=definition,
                    snapshots=snapshots,
                    findings=shown,
                    issues=issues,
                    callee=callee,
                    budget=options.get("budget", 0),
                    persist_response=False,
                    allow_cache=False,
                )
            )
        )
    else:
        click.echo("VERDICT: " + verdict)
        click.echo(definition)
        for issue in issues:
            click.echo(f"{issue.get('path', 'options')}: {issue['reason']}")
        for row in shown:
            click.echo(
                f"{row['path']}:{row['work_lines'][0]} {row['kind']} {row['value']} "
                f"work {row['work_lines']} gate {row['gate_line']} consumers {row['consumer_lines']}"
            )
            if row.get("input_rebound_lines"):
                click.echo(f"  Inputs rebound on lines {row['input_rebound_lines']}. Preserve the original snapshot.")
            if row.get("gate_defined_later"):
                click.echo("  Gate assigned after the work. Verify evaluation order.")
            if row.get("chain"):
                click.echo("  Computed path " + " -> ".join(row["chain"]))
                if row["helper"]:
                    click.echo(f"  Check helper {row['helper']} ({row['basis']})")
                if row["visibility_count"] > 1:
                    click.echo(f"  Shared across {row['visibility_count']} visibility flags.")
                if row["other_binding_lines"]:
                    click.echo(f"  Other bindings on lines {row['other_binding_lines']}")
                if row["script_lines"]:
                    click.echo(f"  Check script references on lines {row['script_lines']}")
            click.echo("  " + row["check"])
    if not snapshots:
        ctx.exit(2)


def _review_compression(ctx, filename):
    from pathlib import Path

    from roam.commands.case_table_analysis import review_compression_trials

    options = ctx.obj or {}
    try:
        if options.get("sarif") or any(
            ctx.get_parameter_source(k) == click.core.ParameterSource.COMMANDLINE
            for k in ctx.params.keys() - {"compression_trials"}
        ):
            raise ValueError("Use --compression-trials separately from other algo options, in text or JSON")
        path = Path(filename)
        if not path.is_file() or path.stat().st_size > 1_048_576:
            raise ValueError("Supply a local JSON file up to 1 MiB")
        with path.open("rb") as stream:
            raw = stream.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ValueError("Trial file exceeds 1 MiB")
        summary, fields = review_compression_trials(raw.decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        reason = str(exc) if type(exc) is ValueError else "Supply a readable, valid UTF-8 JSON trial file"
        summary = {"verdict": reason, "partial_success": True, "status": "invalid_compression_trials"}
        fields = {"trials": []}
    if options.get("json"):
        click.echo(
            to_json(
                json_envelope(
                    "algo",
                    summary=summary,
                    mode="compression_trials",
                    budget=options.get("budget", 0),
                    persist_response=False,
                    allow_cache=False,
                    **fields,
                )
            )
        )
    else:
        click.echo("VERDICT: " + summary["verdict"])
        if fields["trials"]:
            click.echo(fields["definition"])
            click.echo(f"Baseline {fields['baseline']}  context {fields['context']}  limits {fields['limits']}")
            for row in fields["trials"]:
                saved = "unavailable" if row["saved_bytes"] is None else f"{row['saved_bytes']} B"
                click.echo(
                    f"{row['name']}  total={row['total_bytes']} B  saved={saved}  "
                    f"encode_us={row['encode_us']}  decode_us={row['decode_us']}  peak_bytes={row['peak_bytes']}"
                )
                if not row["roundtrip_match"]:
                    click.echo("  Decoded digest differs from input")
                for key in ("missing", "excess", "gap_after_removing"):
                    if row[key]:
                        click.echo(f"  {key}: {row[key]}")
            if fields["ablation"]:
                click.echo(f"Joint removal minus separate penalties: {fields['ablation']['interaction_bytes']} B")
    if summary["status"] == "invalid_compression_trials":
        ctx.exit(2)


def _review_reuse(ctx, target, callee, input_slots, limit):
    import re

    options = ctx.obj or {}
    allowed = {"reuse_calls", "callee", "input_slots", "limit"}
    try:
        if options.get("sarif") or any(
            ctx.get_parameter_source(k) == click.core.ParameterSource.COMMANDLINE for k in ctx.params.keys() - allowed
        ):
            raise ValueError("Use --reuse-calls with --callee, --input-slots and optional --limit in text or JSON")
        if not target or not re.fullmatch(r"[a-zA-Z_]\w*(?:::[a-zA-Z_]\w*)*", callee or ""):
            raise ValueError("Supply --reuse-calls PATH:FUNCTION and --callee NAME for a direct call")
        if not re.fullmatch(r"[1-9][0-9]?(?:,[1-9][0-9]?){0,63}", input_slots or ""):
            raise ValueError("Supply --input-slots as comma-separated one-based positions such as 3,4,5")
        slots = [int(value) for value in input_slots.split(",")]
        if max(slots) > 64 or len(set(slots)) != len(slots):
            raise ValueError("Supply distinct --input-slots positions from 1 to 64")
        if limit < 0:
            raise ValueError("Choose a nonnegative --limit")
        body, digest, filename, language = _reuse_body(target)
        summary, groups = _reuse_groups(body, callee, slots, limit, python=language == "python")
        fields = {
            "target": target,
            "callee": callee,
            "input_slots": slots,
            "sha256": digest,
            "definition": (
                "Exact selected argument spellings and equal arity at direct call sites. Matching calls in nested "
                "functions, lambdas, classes, structs and Python comprehensions or generators count separately "
                "from total_sites and groups, and toward the traversal limits. Python keyword or unpacked "
                "calls are skipped. Lines and byte columns are one-based. These are review candidates. Verify runtime "
                "values, overloads, aliases, side effects, output capacity and error handling separately."
            ),
            "groups": groups,
        }
    except (ValueError, OSError, click.ClickException) as exc:
        summary = {"verdict": str(exc), "partial_success": True, "status": "invalid_reuse_review"}
        fields = {"groups": []}
    if options.get("json"):
        click.echo(
            to_json(
                json_envelope(
                    "algo",
                    summary=summary,
                    mode="reuse_calls",
                    budget=options.get("budget", 0),
                    persist_response=False,
                    allow_cache=False,
                    **fields,
                )
            )
        )
    else:
        click.echo("VERDICT: " + summary["verdict"])
        if "definition" in fields:
            click.echo(fields["definition"])
            for group in fields["groups"]:
                sites = ", ".join(f"{filename}:{s['line']}:{s['column']}" for s in group["sites"])
                click.echo(
                    f"{callee} ({group['arity']} arguments), differing slots {group['differing_slots']}: {sites}"
                )
    if summary.get("status") == "invalid_reuse_review":
        ctx.exit(2)


def _review_procedure_frame(ctx, target, limit):
    """Review one indexed definition, with the same mode isolation as --reuse-calls."""
    from roam.db.connection import find_project_root
    from roam.languages.foxpro_lang import foxpro_procedure_frame

    options = ctx.obj or {}
    try:
        if options.get("sarif") or any(
            ctx.get_parameter_source(k) == click.core.ParameterSource.COMMANDLINE
            for k in ctx.params.keys() - {"procedure_frame", "limit"}
        ):
            raise ValueError("Use --procedure-frame with optional --limit in text or JSON")
        filename, _, name = target.replace("\\", "/").partition(":")
        filename = filename.removeprefix("./")
        if not filename or not name or ":" in name or ".." in filename.split("/"):
            raise ValueError("Supply --procedure-frame PATH:PROCEDURE with the exact indexed relative path")
        if limit < 0:
            raise ValueError("Choose a nonnegative --limit")
        ensure_index()
        with open_db(readonly=True) as conn:
            rows = conn.execute(
                "SELECT f.hash, s.qualified_name, s.line_start, s.line_end FROM symbols s "
                "JOIN files f ON f.id=s.file_id WHERE f.path=? AND f.language='foxpro' "
                "AND (s.name=? COLLATE NOCASE OR s.qualified_name=? COLLATE NOCASE) "
                "AND s.kind IN ('function','method') LIMIT 2",
                (filename, name, name),
            ).fetchall()
        if len(rows) != 1:
            raise ValueError("Choose a unique indexed FoxPro procedure or fully qualified method")
        root = find_project_root().resolve()
        path = root / filename
        if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.is_file():
            raise ValueError("Choose a source file inside the project and run roam index")
        summary, fields = foxpro_procedure_frame(path, name, *rows[0], limit)
        fields["path"] = filename
    except (ValueError, OSError, click.ClickException) as exc:
        summary = {"verdict": str(exc), "partial_success": True, "status": "invalid_procedure_frame"}
        fields = {"observations": []}
    if options.get("json"):
        click.echo(
            to_json(
                json_envelope(
                    "algo",
                    summary=summary,
                    mode="procedure_frame",
                    budget=options.get("budget", 0),
                    persist_response=False,
                    allow_cache=False,
                    **fields,
                )
            )
        )
    else:
        click.echo("VERDICT: " + summary["verdict"])
        if "definition" in fields:
            click.echo(f"{filename}:{fields['qualified_name']} ({fields['line_kind']} lines)")
            click.echo(fields["definition"])
            for item in fields["observations"]:
                click.echo(f"L{item['line']}  {item['kind']}  {item['name']}  ({item['count']})")
    if summary.get("status") == "invalid_procedure_frame":
        ctx.exit(2)


@roam_capability(
    name="algo",
    category="health",
    summary="Detect suboptimal algorithms and suggest better approaches",
    maturity="stable",
    mcp_expose=True,
    mcp_preset=("review", "debug", "architecture", "full"),
    side_effect=False,
    task_required=False,
    destructive=False,
    stale_sensitive=True,
    ai_safe=True,
    requires_index=True,
)
@click.command()
@click.option(
    "--procedure-frame",
    metavar="PATH:PROCEDURE",
    help="Review one indexed FoxPro procedure or qualified form or class method and its runtime dependencies.",
)
@click.option(
    "--avoidable-work",
    multiple=True,
    metavar="FILE",
    help="Review late decisions in Python, C++ or Vue setup source. Repeat for more files.",
)
@click.option(
    "--compression-trials", metavar="FILE", help="Compare measured compression costs and limits on one input."
)
@click.option("--reuse-calls", metavar="PATH:FUNCTION", help="Review repeated inputs in one C, C++ or Python function.")
@click.option(
    "--callee",
    metavar="NAME",
    help="Match a direct callee for --reuse-calls or restrict --avoidable-work to a Python or Vue call.",
)
@click.option("--input-slots", metavar="N,N,...", help="Compare these one-based argument positions with --reuse-calls.")
@click.option(
    "--counts-only",
    is_flag=True,
    help="With --cases and an existing index, aggregate up to 4096 direct pairs or 256 with analysis options (1 MiB).",
)
@click.option(
    "--cases", metavar="FILE", help="Review paired observations against a catalog task and find a nearby agreeing case."
)
@click.option("--task", "task_filter", default=None, help="Filter by task ID (e.g. sorting, membership)")
@click.option(
    "--confidence",
    "confidence_filter",
    default=None,
    # W1005-followup-D: widened from 3-tier {high, medium, low} to the W547
    # canonical 7-tier so agents can pass any of {critical, error, high,
    # warning, medium, low, info} and have the floor compared via
    # ``severity_rank()`` from ``roam.output._severity``. Detectors emit only
    # {high, medium, low} (CVSS 3-tier) but the Choice accepts the full
    # canonical vocabulary so canonical-aware agents can pass any tier.
    # Semantic change: equality → floor (pre-fix kept findings with EXACTLY
    # that confidence; post-fix keeps findings AT OR ABOVE that rank).
    type=click.Choice(
        ["critical", "error", "high", "warning", "medium", "low", "info"],
        case_sensitive=False,
    ),
    help=(
        "Minimum confidence floor. Uses the canonical W547 7-tier ordering "
        "(critical > error == high > warning > medium > low > info). "
        "Detectors emit high/medium/low today; canonical aliases rank via "
        "the same severity_rank() comparator."
    ),
)
@click.option(
    "--profile",
    "profile",
    default="balanced",
    type=click.Choice(["balanced", "strict", "aggressive"], case_sensitive=False),
    help="Precision profile (strict reduces false positives; aggressive surfaces more candidates)",
)
@click.option(
    "--top",
    "--limit",
    "-n",
    "limit",
    default=30,
    type=int,
    help="Max findings to show (alias: --limit, -n)",
)
@click.option(
    "--max-per-task",
    default=5,
    type=click.IntRange(min=0),
    help="Diversity cap for first page (0 disables, default 5 before backfill).",
)
@click.option(
    "--framework",
    "framework",
    default=None,
    help=(
        "Layer a framework-specific cache allowlist on top of defaults. "
        "Bundled profiles include django, rails, nestjs, vue3-tanstack, "
        "laravel-multitenant. Unknown names "
        "are tolerated (defaults still apply). See `roam algo --list-frameworks`."
    ),
)
@click.option(
    "--list-frameworks",
    "list_frameworks",
    is_flag=True,
    default=False,
    help="Print bundled framework profiles and exit.",
)
@click.option(
    "--list-detectors",
    "list_detectors",
    is_flag=True,
    default=False,
    help=("Print runtime detectors with metadata (task, languages, confidence-basis, query-cost, version) and exit."),
)
@click.option(
    "--list-tasks",
    "list_tasks",
    is_flag=True,
    default=False,
    help="List tasks without indexing. Add --task ID to see its cost and review example when available.",
)
@click.option(
    "--only",
    "only_detectors",
    multiple=True,
    default=(),
    help=(
        "Restrict the scan to these runtime detector names (repeatable). "
        "Names match `roam algo --list-detectors` output."
    ),
)
@click.option(
    "--exclude",
    "exclude_detectors",
    multiple=True,
    default=(),
    help=("Skip these runtime detector names (repeatable). Ignored if `--only` is set with the same name."),
)
@click.option(
    "--since",
    "since_baseline",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help=(
        "show only NEW findings vs the JSON envelope at this path. "
        "Use `roam --json algo --list-tasks` to pick a task. Pair with `roam --budget 0 --json algo --limit 0 > .roam/math-baseline.json` to take a "
        "snapshot, then `roam algo --since .roam/math-baseline.json` to see "
        "new or changed review sites. Repeated lookups and temporary collections also compare operation evidence."
    ),
)
@click.option(
    "--include-tests",
    is_flag=True,
    default=False,
    help=(
        "X14 — include test files in the scan. Default excludes them because "
        "test fixtures intentionally use anti-patterns for assertion. Use "
        "this flag when you want to lint your test code too."
    ),
)
@click.option(
    "--path",
    "scope_paths",
    multiple=True,
    default=(),
    help=(
        "Select indexed files or directories relative to the project root (repeatable). "
        "Use . for the entire index. Absolute paths and parent components are reported as unmatched."
    ),
)
@click.pass_context
def math_cmd(
    ctx,
    task_filter,
    confidence_filter,
    profile,
    limit,
    max_per_task,
    framework,
    list_frameworks,
    list_detectors,
    list_tasks,
    only_detectors,
    exclude_detectors,
    since_baseline,
    include_tests,
    scope_paths,
    cases=None,
    counts_only=False,
    reuse_calls=None,
    callee=None,
    input_slots=None,
    compression_trials=None,
    avoidable_work=(),
    procedure_frame=None,
):
    """Review algorithm choices and the assumptions behind alternatives.

    Scans indexed symbols for common algorithmic anti-patterns
    (manual sort, linear search, nested-loop lookup, busy wait, etc.)
    and suggests alternatives to check against the workload and caller requirements.

    Unlike ``smells`` (which flags style and structural patterns like god
    classes or long methods), this command focuses on algorithm choices and
    computational complexity.

    Primary name: algo. Alias: math (backward compat).

    \b
    Examples:
      roam algo
      roam algo --list-tasks --task nested-lookup
      roam algo --task avoid-materialization
      roam algo --task search-sorted
      roam algo --confidence high --max-per-task 3
      roam algo --framework django
      roam algo --procedure-frame orders.prg:Post
      roam algo --avoidable-work src/report.py
      roam algo --compression-trials trials.json
      roam algo --reuse-calls pack.cpp:pack --callee encode --input-slots 3,4,5
      roam algo --reuse-calls scan.py:Scope.scan --callee lookup --input-slots 1

    See also ``smells`` (style + structural anti-patterns), ``n1``
    (implicit ORM N+1 patterns), and ``complexity`` (per-symbol
    cognitive metrics).
    """
    if procedure_frame is not None:
        return _review_procedure_frame(ctx, procedure_frame, limit)
    if avoidable_work:
        return _review_work(ctx, avoidable_work, callee, limit)
    if compression_trials is not None:
        return _review_compression(ctx, compression_trials)
    if any(v is not None for v in (reuse_calls, callee, input_slots)):
        return _review_reuse(ctx, reuse_calls, callee, input_slots, limit)
    if cases is not None or counts_only:
        from roam.commands.cmd_case_table import paired_report

        return paired_report(ctx, "algo", cases, counts_only=counts_only)
    json_mode = ctx.obj.get("json") if ctx.obj else False
    sarif_mode = ctx.obj.get("sarif") if ctx.obj else False
    _json_mode_warnings: list[str] = []

    if list_frameworks:
        from roam.catalog.detectors import list_framework_profiles

        frameworks = list(list_framework_profiles())
        if json_mode:
            click.echo(
                to_json(
                    json_envelope(
                        "algo",
                        summary={
                            "verdict": f"{len(frameworks)} bundled framework profiles",
                            "framework_count": len(frameworks),
                        },
                        frameworks=frameworks,
                    )
                )
            )
            return
        for name in frameworks:
            click.echo(name)
        return

    if list_detectors:
        # A3/W1316 — enumerate the full runtime detector surface. The
        # decorator registry covers the universal catalog detectors; the
        # runtime also loads Python-specific idiom detectors from
        # python_idioms.py. Emit JSON when --json was set so CI / agents can
        # consume the metadata without parsing text columns.
        from roam.catalog.detectors import list_detector_surface

        entries = sorted(list_detector_surface(), key=lambda e: (e["source"], e["task_id"], e["name"]))
        decorated_count = sum(1 for e in entries if e.get("source") == "catalog")
        python_idiom_count = sum(1 for e in entries if e.get("source") == "python_idioms")
        js_idiom_count = sum(1 for e in entries if e.get("source") == "js_idioms")
        if json_mode:
            click.echo(
                to_json(
                    json_envelope(
                        "algo",
                        summary={
                            "verdict": (
                                f"{len(entries)} registered detectors "
                                f"({decorated_count} decorated detectors, "
                                f"{python_idiom_count} Python idiom detectors, "
                                f"{js_idiom_count} JS idiom detectors)"
                            ),
                            "detector_count": len(entries),
                            "decorated_detector_count": decorated_count,
                            "python_idiom_detector_count": python_idiom_count,
                            "js_idiom_detector_count": js_idiom_count,
                        },
                        detectors=entries,
                    )
                )
            )
            return
        click.echo(
            f"VERDICT: {len(entries)} registered detectors "
            f"({decorated_count} decorated detectors, {python_idiom_count} Python idiom detectors, "
            f"{js_idiom_count} JS idiom detectors)"
        )
        if not entries:
            return
        click.echo()
        click.echo(
            f"  {'name':<38s} {'task':<34s} {'source':<14s} {'confidence':<16s} {'cost':<8s} {'version':<8s} languages"
        )
        for e in entries:
            langs = ",".join(e["languages"]) or "any"
            click.echo(
                f"  {e['name']:<38s} {e['task_id']:<34s} {e.get('source', 'catalog'):<14s} "
                f"{e['confidence_basis']:<16s} {e['query_cost']:<8s} {e['version']:<8s} {langs}"
            )
        return

    from roam.catalog.tasks import REVIEW_EXAMPLES

    if list_tasks:
        from collections import Counter

        from roam.catalog.detectors import list_detector_surface
        from roam.catalog.tasks import CATALOG, best_way

        entries = list_detector_surface()
        if task_filter:
            entries = [e for e in entries if e["task_id"] == task_filter]
            if not entries:
                message = f"Unknown task {task_filter!r}. Run `roam algo --list-tasks` to see task ids."
                if json_mode:
                    click.echo(
                        to_json(
                            json_envelope(
                                "algo",
                                summary={
                                    "verdict": message,
                                    "partial_success": True,
                                    "task_count": 0,
                                    "detector_count": 0,
                                    "unknown_task": task_filter,
                                },
                                tasks=[],
                            )
                        )
                    )
                elif sarif_mode:
                    from roam.output.sarif import with_sarif_disclosures, write_sarif

                    failure = with_sarif_disclosures({}, [message])
                    invocation = failure["runs"][0]["invocations"][0]
                    invocation["executionSuccessful"] = False
                    invocation["toolExecutionNotifications"][0]["level"] = "error"
                    click.echo(write_sarif(failure))
                else:
                    click.BadParameter(message, ctx=ctx, param_hint="--task").show()
                ctx.exit(2)
        counts = Counter(e["task_id"] for e in entries)
        sources_by_task: dict[str, set[str]] = defaultdict(set)
        languages_by_task: dict[str, set[str]] = defaultdict(set)
        for e in entries:
            task_id = e["task_id"]
            sources_by_task[task_id].add(e.get("source", "catalog"))
            languages_by_task[task_id].update(e.get("languages") or ("any",))

        tasks = []
        for task_id in sorted(counts):
            task = get_task(task_id)
            best = best_way(task_id) if task_id in CATALOG else None
            tasks.append(
                {
                    "task_id": task_id,
                    "name": task["name"] if task else REVIEW_EXAMPLES.get(task_id, {}).get("name", task_id),
                    "category": (
                        task["category"]
                        if task
                        else ("javascript" if "js_idioms" in sources_by_task[task_id] else "python")
                    ),
                    "kind": task["kind"] if task else "idiom",
                    "detector_count": counts[task_id],
                    "sources": sorted(sources_by_task[task_id]),
                    "languages": sorted(languages_by_task[task_id]),
                    "best_way": best["id"] if best else "",
                    "best_name": best["name"] if best else "",
                    "best_time": best["time"] if best else "",
                    **({"review": REVIEW_EXAMPLES[task_id]} if task_id in REVIEW_EXAMPLES else {}),
                }
            )

        catalog_task_count = sum(1 for t in tasks if t["task_id"] in CATALOG)
        js_task_count = sum(1 for t in tasks if t["task_id"] not in CATALOG and "js_idioms" in t["sources"])
        python_task_count = len(tasks) - catalog_task_count - js_task_count
        verdict = (
            f"Review {tasks[0]['name']}" + (f" ({task_filter})" if tasks[0]["name"] != task_filter else "")
            if task_filter and tasks
            else f"{len(tasks)} algo task ids ({catalog_task_count} catalog tasks, "
            f"{python_task_count} Python idiom tasks, {js_task_count} JS idiom tasks)"
        )
        if json_mode:
            click.echo(
                to_json(
                    json_envelope(
                        "algo",
                        summary={
                            "verdict": verdict,
                            "task_count": len(tasks),
                            "catalog_task_count": catalog_task_count,
                            "python_idiom_task_count": python_task_count,
                            "js_idiom_task_count": js_task_count,
                            "detector_count": len(entries),
                        },
                        tasks=tasks,
                    )
                )
            )
            return

        click.echo(f"VERDICT: {verdict}")
        if not tasks:
            return
        click.echo()
        click.echo(f"  {'task':<32s} {'category':<15s} {'kind':<10s} {'detectors':<9s} option")
        for t in tasks:
            best = t["best_name"] or "-"
            click.echo(f"  {t['task_id']:<32s} {t['category']:<15s} {t['kind']:<10s} {t['detector_count']:<9d} {best}")
            if task_filter:
                if t["best_time"]:
                    click.echo(f"  Cost: {t['best_time']}")
                if "review" in t:
                    review = t["review"]
                    if "cost" in review:
                        click.echo(f"  Measure: {review['cost']}")
                    click.echo(f"  {review['question']}")
                    click.echo(f"  Try: {review['example']}")
                    click.echo(f"  Observe: {review['observe']}")
                    if review.get("cases"):
                        click.echo(
                            f"  Get example inputs and expected outputs with roam --json algo --list-tasks --task {task_filter}"
                        )
        return

    # validate --task against the detector task surface; on typo, show
    # the closest matches by edit distance instead of running all detectors
    # silently to find zero results.
    if task_filter:
        from roam.catalog.detectors import list_detector_surface

        known_task_ids = sorted({entry["task_id"] for entry in list_detector_surface()})
        if task_filter not in known_task_ids:
            import difflib

            # W1083-followup: cutoff=0.4/n=3 intentional — looser than the
            # canonical 0.6/2 used by the ``structured_unknown_filter``
            # helper. The CATALOG task-id vocabulary is short kebab-case
            # domain terms (``loop-lookup``, ``useeffect-missing-deps``,
            # ``chained-collection-walk``, ``regex-in-loop``) with high
            # token variety and frequent permutation typos
            # (``lookup-loop``, ``walk-collection-chained``). Cutoff 0.6
            # rejects plausible candidates at this length; 0.4 keeps the
            # suggestion useful. n=3 surfaces multiple ranked candidates
            # because the closest match by ratio is often not the
            # intended one when names share a verb prefix. Leave the
            # knobs alone; do NOT migrate this site to the canonical
            # helper without first re-balancing the catalog vocabulary.
            close = difflib.get_close_matches(task_filter, known_task_ids, n=3, cutoff=0.4)
            hint = f" Did you mean: {', '.join(close)}?" if close else ""
            msg = (
                f"--task '{task_filter}' is not a known task id."
                f" Run `roam algo --list-detectors` to see task ids.{hint}"
            )
            if json_mode:
                _json_mode_warnings.append(msg)
            else:
                click.echo(f"NOTE: {msg}", err=True)

    ensure_index()

    from roam.catalog.detectors import autodetect_framework_profile, run_detectors
    from roam.db.freshness import observe_math_signals

    # auto-detect when no --framework was passed.
    # Sniffs package.json / composer.json for known stack signals and
    # silently activates a profile. Surfaces the choice in the verdict
    # text so it's not invisible.
    framework_autodetected = False
    if not framework:
        auto = autodetect_framework_profile()
        if auto:
            framework = auto
            framework_autodetected = True

    with open_db(readonly=True) as conn:
        signal_issue = observe_math_signals(conn)
        scope_file_ids = None
        scope_misses: list[str] = []
        if scope_paths:
            scope_file_ids, scope_misses = _resolve_scope_file_ids(conn, scope_paths)

        findings, detector_meta = run_detectors(
            conn,
            task_filter,
            confidence_filter,
            profile=profile,
            return_meta=True,
            framework=framework,
            include_tests=include_tests,
            only=only_detectors,
            exclude=exclude_detectors,
            scope_file_ids=scope_file_ids,
        )
        if scope_misses:
            _json_mode_warnings.append(f"--path matched no indexed files for: {', '.join(scope_misses)}")

        if detector_meta.get("framework_unknown"):
            msg = (
                f"framework '{detector_meta['framework_unknown']}' is not a "
                "bundled profile. Defaults applied. Run `roam algo --list-frameworks` "
                "to see options."
            )
            if json_mode:
                _json_mode_warnings.append(msg)
            else:
                click.echo(f"NOTE: {msg}", err=True)

        # W1057 (Pattern 1D + Pattern 2): surface unknown --only/--exclude
        # names so a typo doesn't silently filter the run to zero detectors.
        # Mirrors the framework_unknown discipline above. Collected for the
        # JSON envelope's warnings_out / partial_success folding below.
        # W1064: append difflib closest-match suggestions per unknown name —
        # mirrors the `--task` precedent above (line 253). Cutoff 0.6 catches
        # plausible typos ("typo_fixx" → "typo_fix") without spamming
        # unrelated names.
        # W1083-followup-3: delegate to ``structured_unknown_filter_many``
        # for the partition + per-unknown ``did_you_mean`` suggestion +
        # warnings-list formatting. Mirrors the cmd_smells migration. The
        # callsite still feeds ``detector_meta["only_unknown"]`` /
        # ``exclude_unknown`` into the fragment via the pre-computed
        # ``known`` set (run_detectors already partitioned upstream — the
        # helper re-validates against the registry so the disclosure
        # message is consistent with the single-value helper family).
        from roam.catalog.detectors import list_detector_names
        from roam.output.structured_unknowns import (
            structured_unknown_filter_many,
            to_summary_payload_many,
        )

        _filter_warnings: list[str] = []
        only_unknown = detector_meta.get("only_unknown") or []
        exclude_unknown = detector_meta.get("exclude_unknown") or []
        _registry_keys = list_detector_names()

        # ``only_frag`` / ``exclude_frag`` are stamped onto the summary
        # below conditionally. We compute them up-front so the text-mode
        # NOTE strings stay byte-close to the pre-migration shape.
        _only_frag: dict | None = None
        _exclude_frag: dict | None = None
        if only_unknown:
            _only_frag = structured_unknown_filter_many(
                list(only_unknown),
                _registry_keys,
                field_name="only_detector",
                fact_anchor="detectors",
                state="unknown_only_detectors",
            )
            msg = (
                f"--only: unknown detector name(s): {', '.join(only_unknown)}. "
                "Run `roam algo --list-detectors` to see registered names." + _only_frag["verdict_suffix"]
            )
            if not json_mode:
                click.echo(f"NOTE: {msg}", err=True)
            _filter_warnings.append(msg)
        if exclude_unknown:
            _exclude_frag = structured_unknown_filter_many(
                list(exclude_unknown),
                _registry_keys,
                field_name="exclude_detector",
                fact_anchor="detectors",
                state="unknown_exclude_detectors",
            )
            msg = (
                f"--exclude: unknown detector name(s): {', '.join(exclude_unknown)}. "
                "Run `roam algo --list-detectors` to see registered names." + _exclude_frag["verdict_suffix"]
            )
            if not json_mode:
                click.echo(f"NOTE: {msg}", err=True)
            _filter_warnings.append(msg)

        baseline_report = None
        if since_baseline:
            findings, baseline_report, warning = _since_review(findings, since_baseline)
            if warning:
                _filter_warnings.append(warning)
            else:
                click.echo(
                    f"--since: baseline had {baseline_report['reference']} finding(s); "
                    f"current run has {baseline_report['current']}; "
                    f"showing {baseline_report['remaining']} NEW since baseline.",
                    err=True,
                )

        # Build symbol_id -> language mapping for language-aware tips
        sym_ids = [f["symbol_id"] for f in findings if f.get("symbol_id")]
        lang_map: dict[int, str] = {}
        if sym_ids:
            from roam.db.connection import batched_in

            rows = batched_in(
                conn,
                "SELECT s.id, f.language FROM symbols s JOIN files f ON s.file_id = f.id WHERE s.id IN ({ph})",
                sym_ids,
            )
            for r in rows:
                if r["language"]:
                    lang_map[r["id"]] = r["language"]

        # Enrich findings with language-aware tips
        for f in findings:
            lang = lang_map.get(f.get("symbol_id"), "")
            f["language"] = lang
            if not f.get("tip"):
                f["tip"] = get_tip(f["task_id"], f["suggested_way"], lang)
            if not f.get("fix"):
                example = REVIEW_EXAMPLES.get(f["task_id"], {}).get("example")
                f["fix"] = (example or "") if f.get("review_only") else get_fix(f["task_id"], lang)

        # M7 — suppression: annotate findings (don't drop). Three sources
        # checked in order: per-finding suppressions.json, .roamignore-findings
        # globs, inline `roam: ignore-math[task-id]` annotations.
        from roam.commands.finding_suppress import annotate_with_suppression, filter_suppressed

        # W706 (Pattern 2 — silent fallback): collect malformed-suppression-file
        # warnings while annotating findings. Empty list on the happy path;
        # non-empty means `.roamignore-findings` is unreadable / has a bad
        # shape / has malformed entries — surface via summary.warnings_out +
        # flip partial_success so the agent sees WHY suppressions are not
        # firing. Mirrors the cmd_alerts / cmd_pr_risk discipline.
        _suppression_warnings: list[str] = []
        findings, suppressed_before_limit = annotate_with_suppression(
            findings,
            command="math",
            warnings_out=_suppression_warnings,
        )
        # Default: hide suppressed findings from text output, keep in JSON.
        # JSON consumers (CI, dashboards) need them visible to detect over-suppression.

        # Sort by impact score first, then confidence.
        # W596: canonical confidence-LEVEL rank — negate for high-first sort.
        findings.sort(
            key=lambda f: (
                -float(f.get("impact_score", 0.0) or 0.0),
                -confidence_level_rank(f["confidence"], fallback=-1),
            )
        )

        # Apply limit + optional first-page diversity cap.
        lookup_patterns = _lookup_patterns(findings) if "lookup_scan" in detector_meta else []
        effective_cap = max_per_task if not task_filter else 0
        total_before_limit = len(findings)
        truncated = limit > 0 and total_before_limit > limit
        findings, deferred_by_cap = _apply_task_cap(findings, limit, effective_cap)

        # Group by task category
        by_category = defaultdict(list)
        for f in findings:
            task = get_task(f["task_id"])
            cat = task["category"] if task else "other"
            by_category[cat].append(f)

        by_confidence = defaultdict(int)
        for f in findings:
            by_confidence[f["confidence"]] += 1

        total = len(findings)
        conf_parts = []
        for c in ("high", "medium", "low"):
            if by_confidence.get(c):
                conf_parts.append(f"{by_confidence[c]} {c}")
        conf_str = ", ".join(conf_parts) if conf_parts else "none"

        # M14: honest verdict — distinguish raw counts from verified status.
        # Suppressed findings stay in `findings` so they appear in JSON; we
        # subtract from `total` for the verdict line (unsuppressed candidates).
        # Keep all three existing counters on the same page. Subtracting
        # all suppressions from a limited result could yield negative totals.
        suppressed_count = sum(1 for f in findings if f.get("suppressed"))
        unsuppressed_total = total - suppressed_count
        # when many findings cluster on one detector, hint
        # at the dominant category in the verdict line so users skim it before
        # the detail. e.g. "12 algorithmic improvements (10 high; mostly: io-in-loop)"
        category_hint = ""
        if total >= 5:
            from collections import Counter

            cat_counts = Counter(f.get("task_id", "?") for f in findings)
            top_cat, top_n = cat_counts.most_common(1)[0]
            if top_n >= max(3, total // 2):
                category_hint = f"; mostly: {top_cat}"
        if total == 0 and baseline_report and baseline_report.get("matched"):
            verdict = f"No new candidates. {baseline_report['matched']} unchanged since baseline."
        elif total == 0 and scope_misses:
            verdict = "No candidates returned for the matched files."
        elif total == 0:
            # informative zero-state. When 0 findings,
            # tell the user (a) which profile filter was active, (b) how
            # many detectors ran, (c) what to try next.
            profile_note = ""
            if profile != "balanced":
                profile_note = f" (profile={profile} may be too strict; try --profile balanced)"
            verdict = (
                f"No algorithmic issues detected{profile_note} — "
                f"{detector_meta.get('detectors_executed', 0)} detector(s) ran cleanly. "
                f"Try `roam algo --profile aggressive` for more candidates "
                f"or `roam debt --top 10` for refactoring ROI hotspots."
            )
        elif suppressed_count > 0:
            verdict = (
                f"{unsuppressed_total} unsuppressed candidate{'s' if unsuppressed_total != 1 else ''} "
                f"surfaced ({conf_str}{category_hint}); {suppressed_count} suppressed via "
                ".roamignore-findings / inline annotation / suppressions.json"
            )
        elif any(f.get("review_only") for f in findings):
            verdict = f"Review {total} algorithmic candidate{'s' if total != 1 else ''} ({conf_str}{category_hint})"
        else:
            verdict = f"{total} algorithmic improvement{'s' if total != 1 else ''} found ({conf_str}{category_hint})"

        lookup_scan = detector_meta.get("lookup_scan")
        operation_scan = detector_meta.get("operation_scan")
        for scan, label, empty in (
            (lookup_scan, "lookup", "repeated key searches"),
            (operation_scan, "operation", "temporary collection candidates"),
        ):
            if scan is None:
                continue
            checked, selected = scan["files_checked"], scan["files_selected"]
            unbound = scan["unbound_sites"]
            if not total and not (baseline_report or {}).get("matched"):
                verdict = f"No {empty} returned under the current scope and filters."
            if checked < selected or not selected or unbound:
                warning = f"Incomplete {label} review ({checked} of {selected} files checked, {unbound} unbound sites)"
                stale, missing = scan["stale_files"], scan["missing_hashes"]
                if stale or missing:
                    warning += f". Skipped {stale} changed files and {missing} without indexed hashes. Run roam index"
                _filter_warnings.append(warning)
                verdict = f"{warning}. {verdict}"
        use_scan = detector_meta.get("result_use_scan")
        if use_scan is not None:
            checked, selected = use_scan["files_checked"], use_scan["files_selected"]
            if not total and task_filter == "py-first-result" and not (baseline_report or {}).get("matched"):
                verdict = "No first-result candidates returned under current scope and filters. Include both sides."
            if checked < selected or not selected:
                warning = f"Incomplete first-result review ({checked} of {selected} Python files checked)"
                _filter_warnings.append(warning)
                verdict = f"{warning}. {verdict}"
        loop_scans = detector_meta.get("python_loop_scans", {})
        symbol_scans = detector_meta.get("python_symbol_scans", {})
        incomplete = []
        for task_id, scan in loop_scans.items():
            selected = scan["files_selected"]
            if (
                scan["files_checked"] < selected
                or scan["unbound_sites"]
                or (
                    not selected
                    and (
                        task_filter == task_id
                        or (only_detectors and len(loop_scans) == detector_meta.get("detectors_executed"))
                    )
                )
            ):
                incomplete.append(task_id)
        for task_id, scan in symbol_scans.items():
            if scan["checked"] < scan["selected"]:
                incomplete.append(task_id)
        problems = []
        if incomplete:
            problems.append(
                "Some Python source could not be checked for "
                + ", ".join(sorted(incomplete))
                + ". Check the source and run roam index"
            )
        if failed := detector_meta.get("detectors_failed"):
            problems.append(f"{failed} detector(s) failed")
        if problems:
            warning = "Incomplete scan. " + ". ".join(problems)
            _filter_warnings.append(warning)
            verdict = f"{warning}. {verdict}" if total else f"{warning}. No candidates returned."
        if truncated:
            verdict += f". Page contains {total} of {total_before_limit} findings."

        if scope_misses:
            if not scope_file_ids:
                verdict = "Incomplete scan. --path matched no indexed files. Use a project-relative path."
            else:
                note = f"Incomplete scope. Matched {len(scope_paths) - len(scope_misses)} of {len(scope_paths)} requested paths."
                verdict = f"{note} {verdict}"

        # W-dogfood: LAW 6 (verdict-works-alone) + Pattern 2 (silent
        # fallback). When --only/--exclude contained unknown detector
        # names the run was degraded — either to zero detectors or to a
        # silently-broader scan. The structured summary already carries
        # ``partial_success`` + ``state`` + ``only_unknown`` /
        # ``exclude_unknown``, but the verdict line previously read
        # ``No algorithmic issues detected — 0 detector(s) ran cleanly``
        # or ``30 algorithmic improvements found``, indistinguishable
        # from a clean run. Prepend an explicit warning so an agent
        # that consumes only the verdict (LAW 6) sees the degradation.
        only_unknown_names = detector_meta.get("only_unknown") or []
        exclude_unknown_names = detector_meta.get("exclude_unknown") or []
        if only_unknown_names or exclude_unknown_names:
            parts: list[str] = []
            if only_unknown_names:
                parts.append(f"unknown --only: {', '.join(only_unknown_names)}")
            if exclude_unknown_names:
                parts.append(f"unknown --exclude: {', '.join(exclude_unknown_names)}")
            verdict = f"WARNING ({'; '.join(parts)}) — {verdict}"

        if baseline_report and baseline_report["state"] == "unavailable":
            verdict = "Baseline unavailable. Showing current results. " + verdict

        if signal_issue:
            _filter_warnings.append(signal_issue)
            result = verdict if total else "No candidates returned."
            verdict = f"Incomplete scan. {signal_issue}. {result}"

        # Link to each curated experiment once per page. Never duplicate its
        # input table for every occurrence in a large source scan.
        review_guides = {}
        for finding in findings:
            task_id = finding["task_id"]
            if not finding.get("suppressed") and task_id not in review_guides and task_id in REVIEW_EXAMPLES:
                review = REVIEW_EXAMPLES[task_id]
                review_guides[task_id] = {
                    "question": review["question"],
                    "example_count": len(review.get("cases", [])),
                    "command": f"roam --json algo --list-tasks --task {task_id}",
                }
        # W1331: the three warning buckets used to be folded together
        # inside the ``if json_mode:`` branch alone. A malformed
        # ``.roamignore-findings`` therefore disabled every suppression
        # rule while ``--sarif`` handed the CI gate an unannotated finding
        # set and the text tail printed a clean-looking report.
        _all_warnings_out = list(_json_mode_warnings) + list(_suppression_warnings) + list(_filter_warnings)

        if sarif_mode:
            from roam.output.sarif import algo_to_sarif, with_sarif_disclosures, write_sarif

            sarif = algo_to_sarif(
                findings,
                detector_meta.get("detector_metadata", {}),
            )
            sarif = with_sarif_disclosures(sarif, _all_warnings_out)
            click.echo(write_sarif(sarif))
            echo_text_warnings(_all_warnings_out)
            return

        # --- JSON output ---
        if json_mode:
            # W706 (Pattern 2): build summary first so we can fold suppression-
            # loader warnings into partial_success / warnings_count before
            # emitting. Empty accumulator = byte-identical pre-W706 envelope.
            _math_summary: dict = {
                "verdict": verdict,
                "total": total,
                "total_before_limit": total_before_limit,
                **({"baseline": baseline_report} if baseline_report else {}),
                **({"python_loop_scans": loop_scans} if loop_scans else {}),
                **({"python_symbol_scans": symbol_scans} if symbol_scans else {}),
                **({"result_use_scan": use_scan} if use_scan is not None else {}),
                **({"lookup_scan": lookup_scan} if lookup_scan is not None else {}),
                **({"operation_scan": operation_scan} if operation_scan is not None else {}),
                **({"lookup_patterns": lookup_patterns} if lookup_scan is not None else {}),
                "suppressed_before_limit": suppressed_before_limit,
                "unsuppressed_total": unsuppressed_total,
                "suppressed_count": suppressed_count,
                "by_category": dict((k, len(v)) for k, v in by_category.items()),
                "by_confidence": dict(by_confidence),
                "truncated": truncated,
                "detectors_executed": detector_meta.get("detectors_executed", 0),
                "detectors_failed": detector_meta.get("detectors_failed", 0),
                "failed_detectors": detector_meta.get("failed_detectors", []),
                "detector_metadata": detector_meta.get("detector_metadata", {}),
                "profile": detector_meta.get("profile", profile),
                "profile_filtered": detector_meta.get("profile_filtered", 0),
                # surface T7 auto-detection in JSON summary
                # so CI / dashboards can record which framework profile was
                # active without having to re-derive it from the verdict text.
                "framework": detector_meta.get("framework"),
                "framework_autodetected": framework_autodetected,
                "framework_unknown": detector_meta.get("framework_unknown"),
                "max_per_task": effective_cap,
                "deferred_by_task_cap": deferred_by_cap,
                # --path scoping disclosure: which paths were requested and
                # how many indexed files they resolved to (None = unscoped
                # whole-project sweep, the historical default).
                "scoped_paths": list(scope_paths) or None,
                **({"unmatched_paths": scope_misses} if scope_misses else {}),
                "scope_file_count": (len(scope_file_ids) if scope_file_ids is not None else None),
                "max_impact_score": max(
                    [float(f.get("impact_score", 0.0) or 0.0) for f in findings],
                    default=0.0,
                ),
                # top_tasks_by_count helps CI
                # dashboards / agents prioritise without iterating
                # every finding. Format: [{task_id, count}, ...].
                "top_tasks_by_count": [
                    {"task_id": tid, "count": n}
                    for tid, n in __import__("collections")
                    .Counter(f.get("task_id", "?") for f in findings)
                    .most_common(3)
                ],
            }
            # W706 (Pattern 2): surface suppression-loader silent-fallback
            # warnings. partial_success flips True iff any warning fired —
            # mirrors the cmd_alerts / cmd_pr_risk warnings_out discipline.
            # W1057 (Pattern 1D + Pattern 2): unknown --only/--exclude names
            # fold into the same warnings_out / partial_success discipline.
            if _all_warnings_out:
                _math_summary["partial_success"] = True
                _math_summary["warnings_count"] = len(_all_warnings_out)
            # W1057: surface the unknown-name lists on the summary ONLY when
            # the caller supplied --only/--exclude (detector-meta keys are
            # conditional). Keeps the default-path envelope byte-identical.
            if "only_unknown" in detector_meta:
                _math_summary["only_unknown"] = list(detector_meta["only_unknown"])
            if "exclude_unknown" in detector_meta:
                _math_summary["exclude_unknown"] = list(detector_meta["exclude_unknown"])
            # W1083-followup-3: splice the multi-value-helper fragment per
            # --only / --exclude. ``include_known=False`` keeps the existing
            # envelope close to pre-migration shape (cmd_math did not surface
            # a ``known_detectors`` field; the only-/exclude_unknown keys
            # above already carry the actionable disclosure). The fragment
            # adds per-unknown ``did_you_mean`` suggestions and the new
            # ``state`` + ``unknown_<group>_detectors`` echo fields.
            if _only_frag is not None:
                _math_summary.update(to_summary_payload_many(_only_frag, include_known=False))
            if _exclude_frag is not None:
                # When BOTH --only and --exclude have unknowns, the second
                # splice overwrites the first ``state`` + ``partial_success``
                # (already True from the only-branch). ``did_you_mean`` is
                # similarly overwritten — we re-merge it below to retain
                # both unknown-source suggestion maps under disambiguated
                # keys so the consumer can tell which group a typo came from.
                _exclude_payload = to_summary_payload_many(_exclude_frag, include_known=False)
                # Re-key did_you_mean per source so both groups survive the
                # merge (one common Pattern-3a antidote: don't let the
                # second splice silently overwrite the first).
                if "did_you_mean" in _math_summary or "did_you_mean" in _exclude_payload:
                    only_dym = _math_summary.pop("did_you_mean", None)
                    excl_dym = _exclude_payload.pop("did_you_mean", None)
                    _math_summary.update(_exclude_payload)
                    if only_dym:
                        _math_summary["only_did_you_mean"] = only_dym
                    if excl_dym:
                        _math_summary["exclude_did_you_mean"] = excl_dym
                else:
                    _math_summary.update(_exclude_payload)
            elif _only_frag is not None and "did_you_mean" in _math_summary:
                # Single-source: keep the disambiguated key name for
                # forward-compat with a future --exclude typo run.
                _math_summary["only_did_you_mean"] = _math_summary.pop("did_you_mean")
            _envelope_extras: dict = {"findings": findings}
            if review_guides:
                _envelope_extras["review_guides"] = review_guides
            if _all_warnings_out:
                # Carry the actionable warning strings on the envelope so the
                # agent can see WHY suppressions did not load (malformed YAML,
                # missing `rules:` key, non-dict entries, etc.) OR why --only /
                # --exclude filtered to zero (unknown detector name). Empty
                # list on the happy path.
                _envelope_extras["warnings_out"] = _all_warnings_out
            click.echo(
                to_json(
                    json_envelope(
                        "algo",
                        summary=_math_summary,
                        **_envelope_extras,
                    )
                )
            )
            return

        # --- Text output ---
        # W1331: same disclosure for the human-readable branch.
        echo_text_warnings(_all_warnings_out)
        click.echo(f"VERDICT: {verdict}")
        if lookup_patterns:
            click.echo("Repeated lookup patterns across unsuppressed sites before paging:")
            for group in lookup_patterns:
                click.echo(
                    f"  {group['field']} ({group['demand']}, {group['equality']}, missing={group['missing']})"
                    f"  {group['sites']} sites in {group['files']} files"
                )
        if effective_cap > 0 and not task_filter:
            click.echo(f"Ordering: highest impact first (diversity cap {effective_cap}/task on first page)")
        else:
            click.echo("Ordering: highest impact first")
        profile_line = (
            f"Profile: {detector_meta.get('profile', profile)} "
            f"(filtered {detector_meta.get('profile_filtered', 0)} low-signal findings)"
        )
        # surface the active framework profile inline so
        # users see the cache allowlist that's been layered on. when
        # we auto-detected, mark it so the user knows the profile wasn't
        # silently chosen.
        if detector_meta.get("framework"):
            tag = "framework (auto)" if framework_autodetected else "framework"
            profile_line += f"  |  {tag}: {detector_meta['framework']}"
        click.echo(profile_line)
        if detector_meta.get("detectors_failed"):
            click.echo(f"NOTE: {detector_meta['detectors_failed']} detector(s) failed (use --json for details).")
        if not findings:
            return

        # M7 — text output hides suppressed findings (JSON keeps them).
        # Use the unfiltered list for the JSON envelope above; here we filter.
        text_findings = filter_suppressed(findings)
        if not text_findings:
            click.echo()
            click.echo(
                "(all findings on this page suppressed, run roam --budget 0 --json algo --limit 0 and retain your filters)"
            )
            return

        click.echo()

        # Group by task_id for display
        by_task = defaultdict(list)
        for f in text_findings:
            by_task[f["task_id"]].append(f)

        for task_id, task_findings in by_task.items():
            task = get_task(task_id)
            task_name = task["name"] if task else task_id
            click.echo(f"{task_name} ({len(task_findings)}):")
            if guide := review_guides.get(task_id):
                click.echo(f"  Review: {guide['question']}")
                click.echo(f"  Run {guide['command']}")

            for f in task_findings:
                kind_abbr = abbrev_kind(f["kind"])
                name = f["symbol_name"]
                location = f["location"]
                conf = f["confidence"]
                impact_score = float(f.get("impact_score", 0.0) or 0.0)

                # Get catalog info for display
                detected = None
                suggested = None
                if task:
                    for w in task["ways"]:
                        if w["id"] == f["detected_way"]:
                            detected = w
                        if w["id"] == f["suggested_way"]:
                            suggested = w

                click.echo(f"  {kind_abbr:<5s} {name:<40s} {location}  [{conf}, impact={impact_score:.1f}]")
                if (f.get("evidence") or {}).get("operation"):
                    click.echo(f"        Current: {f['reason']}")
                elif detected:
                    click.echo(f"        Current: {detected['name']} -- {detected['time']}")
                if suggested and suggested != detected:
                    label = "Option" if f.get("review_only") else "Better"
                    click.echo(f"        {label}:  {suggested['name']} -- {suggested['time']}")
                tip_text = f.get("tip", "")
                if tip_text and (f.get("review_only") or (suggested and suggested != detected)):
                    click.echo(f"        Tip: {tip_text}")
                fix_text = f.get("fix", "")
                if fix_text:
                    label = "Check" if f.get("review_only") else "Fix"
                    click.echo(f"        {label}: {fix_text.splitlines()[0]}")
                # surface matched_patterns on a single line
                # so users see WHY this fired without --json. Quiet (line
                # omitted) when the detector didn't populate the field.
                patterns = (f.get("evidence") or {}).get("matched_patterns") or []
                if patterns:
                    click.echo(f"        Matched: {', '.join(str(p) for p in patterns[:4])}")
                for context_line in (f.get("evidence") or {}).get("context_lines", []):
                    if context_line.get("is_match"):
                        click.echo(f"        Source: {context_line.get('text', '')}")

            click.echo()

        if truncated:
            click.echo(f"  (page contains {total} of {total_before_limit} findings, use --limit 0 to include all)")
