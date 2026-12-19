"""Show shortest dependency path between two symbols.

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because trace outputs are invocation-scoped call-path
enumerations — not per-location violations. Editor consumers should
use the JSON envelope directly. See action.yml _SUPPORTED_SARIF
allowlist + W1175-RESEARCH Bucket B propagation plan + W1148 audit
memo.
"""

from __future__ import annotations

import re

import click

from roam.capability import roam_capability
from roam.commands.resolve import ensure_index, symbol_not_found_hint
from roam.db.connection import open_db
from roam.db.edge_kinds import CALL_EDGE_KINDS
from roam.output.formatter import (
    abbrev_kind,
    echo_text_warnings,
    json_envelope,
    loc,
    resolution_disclosure,
    to_json,
)

# Exhaustive Yen's-algorithm pathfinding is O(K*V*(V+E)) and degrades sharply
# above this threshold. Bounded BFS is always available; the exhaustive code
# path is gated behind --exhaustive on graphs this size.
_MAX_EXHAUSTIVE_GRAPH_SYMBOLS = 18000

# W493-family edge-kind union: call/calls (singular+plural writer drift) plus
# the 'uses'/'uses_trait' phantom-extender kinds documented in
# roam.db.edge_kinds. The classifier treats any of these as a runtime-coupling
# edge ("direct call chain"). Pre-W512 this site inlined ("call", "uses",
# "uses_trait") and silently mis-classified plural-'calls' rows as imports.
_STRONG_COUPLING_EDGE_KINDS: frozenset[str] = frozenset(CALL_EDGE_KINDS) | {"uses", "uses_trait"}


def _combine_resolution(src_tier: str, tgt_tier: str) -> str:
    """W1248: combine two-target tiers into a single most-degraded outcome.

    ``trace`` resolves TWO targets (source + target) where every other
    flagship wave (W1242/W1243/W1244) resolved ONE. The most-degraded
    outcome wins so a single top-level ``resolution`` field still works
    for agents that only read the top-level disclosure. Per-target tiers
    are surfaced separately via ``src_resolution`` / ``tgt_resolution``
    extension fields so consumers can distinguish "both fuzzy" from
    "source fuzzy, target exact" when needed.
    """
    if src_tier == "unresolved" or tgt_tier == "unresolved":
        return "unresolved"
    if "fuzzy" in (src_tier, tgt_tier):
        return "fuzzy"
    return "symbol"


def _verdict_fuzzy_suffix(src_tier: str, tgt_tier: str) -> str:
    """W1248: human-readable suffix when one or both targets resolved fuzzily."""
    src_fuzzy = src_tier == "fuzzy"
    tgt_fuzzy = tgt_tier == "fuzzy"
    if src_fuzzy and tgt_fuzzy:
        return " [fuzzy: src+tgt]"
    if src_fuzzy:
        return " [fuzzy: src]"
    if tgt_fuzzy:
        return " [fuzzy: tgt]"
    return ""


def _find_bounded_paths(G, source_id: int, target_id: int, *, max_hops: int, k: int) -> list[list[int]]:
    """Find up to *k* simple paths from source to target with length <= max_hops.

    Uses a bounded DFS (no full-graph traversal) so it scales to 18K+ symbol
    graphs without hard-failing. Returns paths sorted shortest-first.

    The DFS is bounded by ``max_hops`` edges (== ``max_hops + 1`` nodes) and
    cuts off as soon as ``k`` paths have been collected.
    """
    if source_id not in G or target_id not in G:
        return []
    if source_id == target_id:
        return [[source_id]]

    found: list[list[int]] = []
    # Iterative DFS to avoid Python recursion limits on long chains.
    # Each stack entry is (current_node, path_so_far, visited_set).
    stack: list = [(source_id, [source_id], {source_id})]
    max_nodes = int(max_hops) + 1  # path length in nodes

    while stack and len(found) < k:
        node, path, visited = stack.pop()
        if len(path) >= max_nodes:
            continue
        for succ in G.successors(node):
            if succ in visited:
                continue
            new_path = path + [succ]
            if succ == target_id:
                found.append(new_path)
                if len(found) >= k:
                    break
                continue
            if len(new_path) < max_nodes:
                stack.append((succ, new_path, visited | {succ}))

    found.sort(key=len)
    return found[:k]


def _edge_count(nodes):
    """JSON hops counts annotated nodes for compatibility. The search budget counts edges."""
    return len(nodes) - 1 if nodes else None


def _edge_label(nodes):
    count = _edge_count(nodes)
    if count is None:
        return "length unavailable"
    return f"{count} edge" if count == 1 else f"{count} edges"


def _classify_coupling(hops):
    """Classify path coupling strength from edge kinds.

    Returns a label like "strong (direct call chain)" based on the
    ratio of call/uses edges vs import/template edges.
    """
    kinds = [h.get("edge_kind", "") for h in hops[1:] if h.get("edge_kind")]
    total = len(kinds)
    if total == 0:
        # No symbol-level edges. 2-hop paths are file-level import shortcuts
        # (the code adds these when source file imports target file).
        # Longer paths with no edges shouldn't happen, but handle gracefully.
        if len(hops) == 2:
            return "structural (file import)"
        return "unknown"
    call_count = sum(1 for k in kinds if k in _STRONG_COUPLING_EDGE_KINDS)
    ratio = call_count / total
    if ratio == 1.0:
        return "strong (direct call chain)"
    if ratio >= 0.5:
        return "moderate (mixed call + import)"
    return "weak (via imports/template)"


def _detect_hubs(path_ids, G, threshold=50):
    """Detect hub nodes (high-degree) in path intermediates.

    Returns list of (node_id, degree) for intermediate nodes exceeding threshold.
    Skips first and last node (source/target are intentional).
    """
    hubs = []
    for node_id in path_ids[1:-1]:  # Skip source and target
        degree = G.in_degree(node_id) + G.out_degree(node_id)
        if degree > threshold:
            hubs.append((node_id, degree))
    return hubs


def _path_quality(hops, hubs):
    """Score path quality (higher = better). Three factors:

    1. Coupling: call/uses edges = 1.0 (runtime dependency), file imports = 0.5
       (structural dependency), import-only = 0.0 (weak).
    2. Directness: shorter paths are inherently more meaningful. 2-hop = 1.0,
       each extra hop reduces by 0.15.
    3. Hub penalty: high-degree intermediates make connections coincidental.
       Scales with degree — a mega-hub (degree 500+) penalizes more than a
       borderline hub (degree 50).

    Combined: coupling * 0.7 + directness * 0.3 - hub_penalty.
    """
    if not hops:
        return 0.0

    n_hops = len(hops)

    # --- Coupling score ---
    kinds = [h.get("edge_kind", "") for h in hops[1:] if h.get("edge_kind")]
    if kinds:
        total = len(kinds)
        coupling = sum(1 for k in kinds if k in _STRONG_COUPLING_EDGE_KINDS) / total
    else:
        # No edge kind info — file-level import shortcut paths.
        # These represent intentional structural dependencies (someone wrote
        # the import), so they deserve moderate coupling, not zero.
        coupling = 0.5

    # --- Directness bonus ---
    # 2 hops = 1.0, 3 hops = 0.85, 4 hops = 0.7, 5 hops = 0.55, ...
    directness = max(0.0, min(1.0, 1.0 - (n_hops - 2) * 0.15))

    base = coupling * 0.7 + directness * 0.3

    # --- Hub penalty (scales with degree) ---
    hub_penalty = 0.0
    for _, degree in hubs:
        # degree 50 → 0.30, degree 100 → 0.40, degree 250+ → 0.50 (capped)
        hub_penalty += min(0.5, 0.2 + degree / 500)

    return base - hub_penalty


def _build_hops(path_ids, annotated, G):
    """Build hop annotations for a single path."""
    hops = []
    for i, node in enumerate(annotated):
        hop = {
            "name": node["name"],
            "kind": node["kind"],
            "location": loc(node["file_path"], node["line"]),
        }
        if i > 0:
            prev_id = path_ids[i - 1]
            curr_id = path_ids[i]
            edge_kind = G.edges.get((prev_id, curr_id), {}).get("kind", "")
            if not edge_kind:
                edge_kind = G.edges.get((curr_id, prev_id), {}).get("kind", "")
            hop["edge_kind"] = edge_kind
        hops.append(hop)
    return hops


def _ancestor(node, kind):
    while node is not None and node.type != kind:
        node = node.parent
    return node


def _tokens(tree, data, word):
    """Match complete AST tokens, never substrings of comments or strings."""
    for hit in re.finditer(rb"(?<![\w$])" + re.escape(word.encode()) + rb"(?!\w)", data):
        node = tree.root_node.descendant_for_byte_range(*hit.span())
        if node is not None and node.start_byte == hit.start() and node.end_byte == hit.end():
            yield node


def _literal(node):
    if node is None or node.type not in ("string", "encapsed_string"):
        return None
    if len(node.named_children) != 1 or node.named_children[0].type not in ("string_content", "string_fragment"):
        return None
    return node.text[1:-1].decode("utf-8", "replace")


def _name(node):
    return node.text.decode("utf-8", "replace") if node else ""


def _at(path, node, **details):
    return {"path": path, "line": node.start_point[0] + 1, **details}


def _camel(column):
    first, *rest = column.split("_")
    return first + "".join(x[:1].upper() + x[1:] for x in rest)


def _source_loop(loop, legacy):
    if not loop or len(loop.named_children) != 3:
        return None
    reader, row, _ = loop.named_children
    if reader.type != "member_call_expression" or row.type != "variable_name":
        return None
    if _name(reader.child_by_field_name("object")) != "$this":
        return None
    name = _name(reader.child_by_field_name("name"))
    position = {"read": 1, "readRootStream": 0}.get(name)
    args = reader.child_by_field_name("arguments").named_children
    if position is None or len(args) <= position:
        return None
    arg = args[position]
    if arg.type != "argument" or len(arg.named_children) != 1 or _literal(arg.named_children[0]) != legacy:
        return None
    return reader, row


def _walk_expression(node):
    stack = [node]
    while stack:
        item = stack.pop()
        yield item
        if item.type not in {"anonymous_function", "arrow_function", "comment", "class_declaration"}:
            stack.extend(reversed(item.named_children))


def _keeps_field(body, end_byte, row, field):
    """Allow a new literal key overlay, never silently cross a replaced input row."""

    def touches_row(target):
        while target is not None and target.type == "subscript_expression" and target.named_children:
            target = target.named_children[0]
        return target is not None and target.text == row.text

    for change in _walk_expression(body):
        if change.start_byte >= end_byte:
            break
        if change.type in {"unset_statement", "update_expression"} and any(
            touches_row(n) for n in change.named_children
        ):
            return False
        if change.type not in {
            "assignment_expression",
            "augmented_assignment_expression",
            "reference_assignment_expression",
        }:
            continue
        left = change.child_by_field_name("left")
        if not touches_row(left):
            continue
        rhs = change.child_by_field_name("right")
        if left.text != row.text or not rhs or rhs.type != "binary_expression":
            return False
        array = rhs.child_by_field_name("left")
        if (
            array.type != "array_creation_expression"
            or rhs.child_by_field_name("right").text != row.text
            or b"+" not in [c.text for c in rhs.children if not c.is_named]
        ):
            return False
        for pair in array.named_children:
            if len(pair.named_children) != 2 or _literal(pair.named_children[0]) in {None, field.lower()}:
                return False
    return True


def _stream_mapping(path, node, method, table, legacy, field, inputs):
    """One same-class call through yield, optionally wrapped in $this->prune()."""
    cls = _ancestor(method, "class_declaration")
    if not cls:
        return
    helper = _name(method.child_by_field_name("name"))
    methods = [m for m in cls.child_by_field_name("body").named_children if m.type == "method_declaration"]
    if sum(_name(m.child_by_field_name("name")).lower() == helper.lower() for m in methods) != 1:
        return
    params = [p for p in method.child_by_field_name("parameters").named_children if p.type != "comment"]
    body = method.child_by_field_name("body")
    indices = [
        i
        for i, p in enumerate(params)
        if (param := p.child_by_field_name("name")) is not None
        and _name(param) in inputs
        and _keeps_field(body, node.start_byte, param, field)
    ]
    if not indices:
        return
    for outer in methods:
        if _name(outer.child_by_field_name("name")).lower() != "stream" + table.replace("_", "").lower():
            continue
        for item in _walk_expression(outer):
            if item.type != "yield_expression" or len(item.named_children) != 1:
                continue
            value = item.named_children[0]
            if value.type != "array_element_initializer" or len(value.named_children) != 1:
                continue
            call = value.named_children[0]
            if call.type == "member_call_expression" and _name(call.child_by_field_name("name")) == "prune":
                args = call.child_by_field_name("arguments").named_children
                if (
                    _name(call.child_by_field_name("object")) != "$this"
                    or len(args) != 1
                    or len(args[0].named_children) != 1
                ):
                    continue
                call = args[0].named_children[0]
            if (
                call.type != "member_call_expression"
                or _name(call.child_by_field_name("name")) != helper
                or _name(call.child_by_field_name("object")) != "$this"
            ):
                continue
            loop = _ancestor(item, "foreach_statement")
            source = _source_loop(loop, legacy)
            if not source:
                continue
            reader, row = source
            args = [a for a in call.child_by_field_name("arguments").named_children if a.type != "comment"]
            if any(i < len(args) and args[i].text == row.text for i in indices) and _keeps_field(
                loop.child_by_field_name("body"), call.start_byte, row, field
            ):
                yield _at(
                    path,
                    node,
                    symbol=helper,
                    evidence="stream_helper",
                    reader_line=reader.start_point[0] + 1,
                    call_line=call.start_point[0] + 1,
                )


def _mapping(path, node, legacy, field, table):
    """Bind the keyed expression to the loop's own record and its table reader."""
    entry = node.parent.parent
    if (
        entry.type != "array_element_initializer"
        or len(entry.named_children) != 2
        or entry.named_children[0] != node.parent
    ):
        return
    method = _ancestor(entry, "method_declaration")
    if not method or _ancestor(entry, "anonymous_function") or _ancestor(entry, "arrow_function"):
        return
    inputs = {
        _name(item.named_children[0])
        for item in _walk_expression(entry.named_children[1])
        if item.type == "subscript_expression"
        and len(item.named_children) == 2
        and _literal(item.named_children[1]) == field.lower()
    }
    if not inputs:
        return
    loop = _ancestor(entry, "foreach_statement")
    if not loop and entry.parent.parent.type == "return_statement":
        yield from _stream_mapping(path, node, method, table, legacy, field, inputs)
        return
    method_name = _name(method.child_by_field_name("name"))
    source = _source_loop(loop, legacy)
    if not source or method_name.lower() != "map" + table.replace("_", "").lower():
        return
    reader, row = source
    if _name(row) in inputs and _keeps_field(loop.child_by_field_name("body"), entry.start_byte, row, field):
        yield _at(path, node, symbol=method_name, evidence="loop_mapping", reader_line=reader.start_point[0] + 1)


def _php_fields(stages, path, tree, data, legacy, field, table, column):
    for node in _tokens(tree, data, column):
        if node.type != "string_content" or _literal(node.parent) != column:
            continue
        stages["mapping"].extend(_mapping(path, node, legacy, field, table))
        prop = _ancestor(node, "property_element")
        if prop is None or _name(prop.named_children[0]) not in {"$casts", "$fillable"}:
            continue
        item = node.parent.parent
        if (
            item.type != "array_element_initializer"
            or item.parent.parent != prop
            or item.named_children[0] != node.parent
        ):
            continue
        if len(item.named_children) != (2 if _name(prop.named_children[0]) == "$casts" else 1):
            continue
        cls = _ancestor(prop, "class_declaration")
        if not cls:
            continue
        for decl in cls.child_by_field_name("body").named_children:
            if decl.type != "property_declaration":
                continue
            for member in decl.named_children:
                if member.type != "property_element" or len(member.named_children) != 2:
                    continue
                key, value = member.named_children
                if _name(key) == "$table" and _literal(value) == table:
                    name = _name(cls.child_by_field_name("name"))
                    if not any(r["path"] == path and r["symbol"] == name for r in stages["model"]):
                        stages["model"].append(_at(path, node, symbol=name, table_line=key.start_point[0] + 1))


def _resources(path, tree, data, model):
    for node in _tokens(tree, data, model):
        call = _ancestor(node, "scoped_call_expression")
        if not call or not re.fullmatch(rb"Resource::for\(\s*" + model.encode() + rb"::class\s*\)", call.text):
            continue
        pair = _ancestor(call, "array_element_initializer")
        if pair and len(pair.named_children) == 2:
            key = _literal(pair.named_children[0])
            if key and re.fullmatch(r"[\w-]+", key):
                yield _at(path, node, symbol=model, key=key)


def _query_fields(path, tree, data, resource, field):
    props = [
        n
        for n in _tokens(tree, data, field)
        if n.type == "property_identifier" and n.parent.type == "property_signature"
    ]
    if len(props) != 1:
        return
    interface = _ancestor(props[0], "interface_declaration")
    if not interface or props[0].parent.parent != interface.child_by_field_name("body"):
        return
    for node in _tokens(tree, data, "createResourceQuery"):
        call = node.parent
        if call.type != "call_expression" or call.child_by_field_name("function") != node:
            continue
        generic = call.child_by_field_name("type_arguments")
        if generic and (
            not generic.named_children or generic.named_children[0].text != interface.child_by_field_name("name").text
        ):
            continue
        args = call.child_by_field_name("arguments").named_children
        if len(args) < 2 or [_literal(a) for a in args[:2]] != [resource, "/resource/" + resource]:
            continue
        decl = call.parent
        if decl.type != "variable_declarator":
            continue
        for pair in decl.child_by_field_name("name").named_children:
            if pair.type == "pair_pattern" and _name(pair.child_by_field_name("key")) == "useQuery":
                hook = _name(pair.child_by_field_name("value"))
                yield _at(
                    path,
                    node,
                    symbol=hook,
                    key=resource,
                    field=field,
                    interface=_name(interface.child_by_field_name("name")),
                    field_line=props[0].start_point[0] + 1,
                )


def _imports(path, tree, data, name, origin):
    """Bind a named import to a relative module or the importing project's src alias."""
    import posixpath

    for n in _tokens(tree, data, name):
        if n.parent.type != "import_specifier" or n.parent.child_by_field_name("alias"):
            continue
        stmt = _ancestor(n, "import_statement")
        module = _literal(stmt.child_by_field_name("source")) if stmt else None
        if not module:
            continue
        if module.startswith("."):
            base = posixpath.normpath(posixpath.join(posixpath.dirname(path), module))
        elif module.startswith("@/") and "src" in path.split("/"):
            base = path.split("src/")[0] + "src/" + module[2:]
        else:
            continue
        if origin in {base, base + ".ts", base + ".js"}:
            return True
    return False


def _web_fields(stages, path, tree, data, query):
    """Keep local UI column mentions distinct from typed property access."""
    hook, field = query["symbol"], query["field"]
    if _imports(path, tree, data, hook, query["path"]):
        calls = [
            n
            for n in _tokens(tree, data, hook)
            if n.parent.type == "call_expression" and n.parent.child_by_field_name("function") == n
        ]
        for n in _tokens(tree, data, field):
            if not calls or not path.endswith(".vue"):
                continue
            if n.type == "string_fragment" and n.parent.parent.type == "arguments":
                args = n.parent.parent
                func = args.parent.child_by_field_name("function")
                if not func or func.type != "member_expression" or args.named_children[0] != n.parent:
                    continue
                if _name(func.child_by_field_name("property")) not in {"boolean", "date", "text", "number", "currency"}:
                    continue
                kind = "column"
            elif n.type == "property_identifier" and n.parent.type == "member_expression":
                kind = "property"
            else:
                continue
            stages["screen"].append(_at(path, n, via=hook, query_line=calls[0].start_point[0] + 1, evidence=kind))
        for call in calls:
            decl = call.parent.parent
            if decl.type != "variable_declarator":
                continue
            local = decl.child_by_field_name("name")
            if local.type != "identifier":
                continue
            for n in _tokens(tree, data, _name(local)):
                arg = _ancestor(n, "arguments")
                if not arg or not arg.named_children or arg.named_children[0].text != local.text + b".items.value":
                    continue
                projection = arg.parent.child_by_field_name("function")
                if projection is not None and projection.type == "identifier":
                    yield _at(path, projection, symbol=_name(projection), query_line=call.start_point[0] + 1)

    typ = query["interface"]
    if _imports(path, tree, data, typ, query["path"]):
        for n in _tokens(tree, data, field):
            if n.type != "property_identifier" or n.parent.type != "member_expression":
                continue
            fn = _ancestor(n, "function_declaration")
            if not fn:
                continue
            receiver = n.parent.child_by_field_name("object")
            for param in fn.child_by_field_name("parameters").named_children:
                if (
                    receiver
                    and receiver.type == "identifier"
                    and re.fullmatch(re.escape(receiver.text) + rb"\s*:\s*" + re.escape(typ.encode()), param.text)
                ):
                    stages["reader"].append(
                        _at(path, n, symbol=_name(fn.child_by_field_name("name")), evidence="typed_parameter")
                    )


def _projection_reader(tree, data, field, symbol):
    """Match the first collection's map callback, excluding other arguments."""
    for node in _tokens(tree, data, field):
        if node.type != "property_identifier" or node.parent.type != "member_expression":
            continue
        arrow = _ancestor(node, "arrow_function")
        fn = _ancestor(node, "function_declaration")
        if not arrow or not fn or _name(fn.child_by_field_name("name")) != symbol:
            continue
        if arrow.parent.type != "arguments":
            continue
        mapper = arrow.parent.parent.child_by_field_name("function")
        params = fn.child_by_field_name("parameters").named_children
        if mapper is None or not params:
            continue
        collection = params[0].child_by_field_name("pattern")
        if not collection or mapper.text != collection.text + b".map":
            continue
        receiver = node.parent.child_by_field_name("object")
        binding = arrow.child_by_field_name("parameters") or arrow.child_by_field_name("parameter")
        if binding and receiver and binding.text.strip(b"() ") == receiver.text:
            return node
    return None


def _column_hints(scripts, key):
    """Match a Vue object key derived from the response spelling and a column using that key."""
    for path, (tree, data) in scripts.items():
        if not path.endswith(".vue") or key.encode() not in data:
            continue
        for node in _tokens(tree, data, key):
            if node.type != "property_identifier" or node.parent.type != "member_expression":
                continue
            pair = _ancestor(node, "pair")
            if not pair or pair.child_by_field_name("key").type != "property_identifier":
                continue
            alias = _name(pair.child_by_field_name("key"))
            for arg in _tokens(tree, data, alias):
                if arg.type != "string_fragment" or arg.parent.parent.type != "arguments":
                    continue
                args = arg.parent.parent
                func = args.parent.child_by_field_name("function")
                if not func or args.named_children[0] != arg.parent or func.type != "member_expression":
                    continue
                if _name(func.child_by_field_name("property")) in {
                    "boolean",
                    "date",
                    "text",
                    "number",
                    "currency",
                    "button",
                }:
                    yield _at(path, node, field=alias, column_line=arg.start_point[0] + 1)


def _projection_hints(path, tree, data, model, column, scripts):
    """Find a same-method projection, keeping it outside the verified route stages."""
    from itertools import islice

    if b"getTable" not in data or (b"." + column.encode()) not in data:
        return
    tables = {}
    selected = {}
    for node in _tokens(tree, data, model):
        assign = _ancestor(node, "assignment_expression")
        method = _ancestor(node, "method_declaration")
        if not assign or not method or assign.child_by_field_name("left").type != "variable_name":
            continue
        rhs = assign.child_by_field_name("right")
        if re.fullmatch(rb"\(new\s+" + re.escape(model.encode()) + rb"\s*(?:\(\))?\)->getTable\(\)", rhs.text):
            tables[(method, assign.child_by_field_name("left").text)] = node.start_point[0] + 1
    aliases = {}
    for node in _tokens(tree, data, "table"):
        call = node.parent
        if call.type != "member_call_expression" or call.child_by_field_name("name") != node:
            continue
        method = _ancestor(call, "method_declaration")
        args = call.child_by_field_name("arguments").named_children
        if not args:
            continue
        alias = re.fullmatch(rb"""(\$\w+)\s*\.\s*['"]\s+AS\s+(\w+)['"]""", args[0].text, re.IGNORECASE)
        if alias and (method, alias[1]) in tables:
            aliases[(method, alias[2].decode("ascii"))] = tables[(method, alias[1])]
    for node in _tokens(tree, data, "select"):
        call = node.parent
        if call.type != "member_call_expression" or call.child_by_field_name("name") != node:
            continue
        method = _ancestor(call, "method_declaration")
        for arg in call.child_by_field_name("arguments").named_children:
            field = _literal(arg.named_children[0]) if arg.named_children else None
            if field and field.endswith("." + column) and (method, field.split(".")[0]) in aliases:
                selected[method] = (aliases[(method, field.split(".")[0])], arg.start_point[0] + 1)
    for node in _tokens(tree, data, column):
        method = _ancestor(node, "method_declaration")
        if method not in selected or node.parent.type != "member_access_expression":
            continue
        pair = _ancestor(node, "array_element_initializer")
        if not pair or len(pair.named_children) != 2:
            continue
        key = _literal(pair.named_children[0])
        if not key or not re.fullmatch(r"[a-zA-Z_]\w*", key):
            continue
        table_line, select_line = selected[method]
        columns = list(islice(_column_hints(scripts, key), 13))
        yield _at(
            path,
            node,
            key=key,
            table_line=table_line,
            select_line=select_line,
            conditional=pair.named_children[1].type == "conditional_expression",
            columns=columns[:12],
            columns_truncated=len(columns) > 12,
            evidence="same_method_and_spelling",
        )


def _backend_uses(path, tree, data, model, column):
    """Recognize original-value reads on the model and named model query updates."""
    for node in _tokens(tree, data, column):
        if node.type != "string_content" or _literal(node.parent) != column:
            continue
        direct = node.parent.parent
        call = _ancestor(node, "member_call_expression")
        if call is None:
            continue
        name = _name(call.child_by_field_name("name"))
        receiver = call.child_by_field_name("object")
        if name == "getOriginal" and direct.type == "argument" and direct.parent.named_children[0] == direct:
            cls = _ancestor(call, "class_declaration")
            if not cls or path != model["path"] or _name(cls.child_by_field_name("name")) != model["symbol"]:
                continue
            if _name(receiver) != "$this":
                closure = _ancestor(call, "anonymous_function")
                if not closure or not any(
                    _name(param.child_by_field_name("type")) in ("self", model["symbol"])
                    and _name(param.child_by_field_name("name")) == _name(receiver)
                    for param in closure.child_by_field_name("parameters").named_children
                ):
                    continue
            yield _at(path, node, symbol=name, evidence="model_original")
        elif name == "update" and direct.type == "array_element_initializer":
            if len(direct.named_children) != 2 or direct.named_children[0] != node.parent:
                continue
            args = call.child_by_field_name("arguments")
            if not args or not args.named_children or direct.parent.parent != args.named_children[0]:
                continue
            while receiver and receiver.type == "member_call_expression":
                receiver = receiver.child_by_field_name("object")
            if (
                receiver
                and receiver.type == "scoped_call_expression"
                and _name(receiver.child_by_field_name("scope")) == model["symbol"]
            ):
                yield _at(path, node, symbol=name, evidence="model_query_update")


def _export_input(tree, data, query, screen, symbol, line):
    """Require a query collection argument or a Vue template reference in the call."""
    locals_ = set()
    hook = query["symbol"]
    if _imports(screen, tree, data, hook, query["path"]):
        for n in _tokens(tree, data, hook):
            call = n.parent
            if call.type == "call_expression" and call.child_by_field_name("function") == n:
                decl = call.parent
                if decl.type == "variable_declarator" and decl.child_by_field_name("name").type == "identifier":
                    locals_.add(decl.child_by_field_name("name").text + b".items.value")
    for n in _tokens(tree, data, symbol):
        if (
            n.start_point[0] + 1 != line
            or n.parent.type != "call_expression"
            or n.parent.child_by_field_name("function") != n
        ):
            continue
        for arg in n.parent.child_by_field_name("arguments").named_children:
            if arg.type != "member_expression":
                continue
            if arg.text in locals_:
                return "query_rows"
            obj = arg.child_by_field_name("object")
            if not obj or obj.type != "identifier" or _name(arg.child_by_field_name("property")) != "value":
                continue
            template = re.sub(rb"<!--.*?-->|<script\b[^>]*>.*?</script\s*>", b"", data, flags=re.DOTALL)
            if re.search(
                rb"""<[\w-]+\s[^>]*?(?<![\w:.-])ref\s*=\s*['"]""" + re.escape(obj.text) + rb"""['"]""", template
            ):
                return "template_ref"
    return "shared_screen"


def _reader_screens(conn, stages, scripts, missing_files, query, other_exports):
    """Use directed indexed call edges. File proximity only nominates an export."""
    from collections import deque

    call_placeholders = ",".join("?" for _ in CALL_EDGE_KINDS)

    def callers(target):
        return conn.execute(
            "SELECT s.id,s.name,f.path,e.line FROM edges e JOIN symbols s ON s.id=e.source_id "
            f"JOIN files f ON f.id=s.file_id WHERE e.target_id=? AND e.kind IN ({call_placeholders}) "
            "ORDER BY f.path,e.line,s.id",
            (target, *CALL_EDGE_KINDS),
        )

    for reader in stages["reader"]:
        rows = conn.execute(
            "SELECT s.id FROM symbols s JOIN files f ON f.id=s.file_id "
            "WHERE f.path=? AND s.name=? AND s.line_start<=? AND s.line_end>=?",
            (reader["path"], reader["symbol"], reader["line"], reader["line"]),
        ).fetchall()
        if len(rows) != 1:
            missing_files.add(reader["path"])
            continue
        queue = deque([(rows[0][0], [])])
        visited = {rows[0][0]}
        while queue:
            target, chain = queue.popleft()
            if len(chain) >= 4:
                continue
            for sid, name, path, line in callers(target):
                if sid in visited or path not in scripts:
                    continue
                if not chain and "caller" in reader and (path, line) != (reader["caller"], reader["call_line"]):
                    continue
                visited.add(sid)
                link = {"path": path, "symbol": name, "line": line}
                if path.endswith(".vue"):
                    stages["screen"].append({**link, "via": reader["symbol"], "evidence": "calls", "chain": chain})
                else:
                    queue.append((sid, chain + [link]))

    for screen in sorted({s["path"] for s in stages["screen"]}):
        rows = conn.execute(
            "SELECT s.name,e.line,t.name,g.path,t.line_start FROM edges e JOIN symbols s ON s.id=e.source_id "
            "JOIN files f ON f.id=s.file_id JOIN symbols t ON t.id=e.target_id JOIN files g ON g.id=t.file_id "
            f"WHERE f.path=? AND e.kind IN ({call_placeholders}) "
            "AND (t.name LIKE 'export%' OR t.name LIKE 'download%') "
            "ORDER BY e.line,t.name,g.path",
            (screen, *CALL_EDGE_KINDS),
        )
        for caller, line, symbol, path, definition in rows:
            if path in scripts and _imports(screen, *scripts[screen], symbol, path):
                evidence = _export_input(*scripts[screen], query, screen, symbol, line)
                dest = other_exports if evidence == "shared_screen" else stages["export"]
                dest.append(
                    dict(
                        path=path,
                        line=definition,
                        symbol=symbol,
                        screen=screen,
                        call_line=line,
                        caller=caller,
                        evidence=evidence,
                    )
                )


def _field_trace(conn, source, target):
    """Return bounded source evidence for one explicitly scoped field hypothesis."""
    import hashlib
    from itertools import islice

    from roam.db.connection import find_project_root
    from roam.index.incremental import file_hash
    from roam.index.parser import FOXPRO_MEMO_SUFFIXES, _find_sct_path, memo_lookup_scope, parse_file
    from roam.languages.foxpro_lang import iter_foxpro_field_refs

    ident = r"[A-Za-z_][A-Za-z_0-9]*"
    if not re.fullmatch(rf"{ident}\.{ident}", source) or not re.fullmatch(rf"{ident}\.{ident}\.{ident}", target):
        raise click.UsageError("Use trace --field TABLE.FIELD schema.table.column")
    legacy, field = source.upper().split(".")
    _, table, column = target.split(".")
    root = find_project_root().resolve()
    stages = {
        k: []
        for k in ("legacy", "mapping", "column", "model", "backend", "resource", "query", "reader", "screen", "export")
    }
    files = conn.execute(
        "SELECT path,language,hash FROM files WHERE language IN "
        "('foxpro','php','sql','typescript','javascript','vue') ORDER BY path"
    ).fetchall()
    blocked = set()
    syntax_issues = set()
    other_exports = []
    scripts = {}
    php = {}
    inspected = 0
    size = 0
    with memo_lookup_scope():
        for path, language, digest in files:
            try:
                p = (root / path).resolve()
                if not p.is_relative_to(root) or not p.is_file():
                    blocked.add(path)
                    continue
                length = p.stat().st_size
                if language == "foxpro" and p.suffix.lower() in FOXPRO_MEMO_SUFFIXES:
                    memo = _find_sct_path(p)
                    if (
                        not memo
                        or memo.is_symlink()
                        or not memo.resolve().is_relative_to(root)
                        or not memo.stat().st_size
                    ):
                        blocked.add(path)
                        continue
                    length += memo.stat().st_size
                if length > 8 * 1024 * 1024 or size + length > 128 * 1024 * 1024:
                    blocked.add(path)
                    continue
                size += length
                if length == 0:
                    blocked.add(path)
                    continue
                if language == "foxpro":
                    if file_hash(p) != digest:
                        blocked.add(path)
                        continue
                    stages["legacy"].extend({"path": path, **r} for r in iter_foxpro_field_refs(p, legacy, field))
                else:
                    data = p.read_bytes()
                    if hashlib.sha256(data).hexdigest() != digest:
                        blocked.add(path)
                        continue
                    if language == "sql":
                        tree, *_ = parse_file(p, language, source=data)
                        if tree is None or tree.root_node.has_error:
                            syntax_issues.add(path)
                        for row in conn.execute(
                            "SELECT s.line_start FROM symbols s JOIN files f ON f.id=s.file_id "
                            "WHERE f.path=? AND s.kind='field' AND s.qualified_name=?",
                            (path, target),
                        ):
                            stages["column"].append(dict(path=path, line=row[0], name=target))
                    elif language != "php" or column.encode() in data or b"Resource::for" in data:
                        tree, *_ = parse_file(p, language, source=data)
                        if tree is None or tree.root_node.has_error:
                            syntax_issues.add(path)
                            blocked.add(path)
                            continue
                        if language == "php":
                            _php_fields(stages, path, tree, data, legacy, field, table, column)
                            php[path] = (tree, data)
                        else:
                            scripts[path] = (tree, data)
                inspected += 1
            except (OSError, ValueError, RuntimeError):
                blocked.add(path)

    projection_hints = []
    if len(stages["model"]) == 1:
        model = stages["model"][0]["symbol"]
        for path, parts in php.items():
            if len(projection_hints) <= 12:
                projection_hints.extend(
                    islice(_projection_hints(path, *parts, model, column, scripts), 13 - len(projection_hints))
                )
            stages["backend"].extend(_backend_uses(path, *parts, stages["model"][0], column))
            if b"Resource::for" in parts[1]:
                stages["resource"].extend(_resources(path, *parts, model))
    if len(stages["resource"]) == 1:
        for path, parts in scripts.items():
            stages["query"].extend(_query_fields(path, *parts, stages["resource"][0]["key"], _camel(column)))
    if len(stages["query"]) == 1:
        query = stages["query"][0]
        for path, parts in scripts.items():
            for proj in _web_fields(stages, path, *parts, query):
                symbol = proj["symbol"]
                for dest, (tree, data) in scripts.items():
                    if not _imports(path, *parts, symbol, dest):
                        continue
                    prop = _projection_reader(tree, data, query["field"], symbol)
                    if prop:
                        stages["reader"].append(
                            _at(dest, prop, symbol=symbol, evidence="mapped_rows", caller=path, call_line=proj["line"])
                        )
        _reader_screens(conn, stages, scripts, blocked, query, other_exports)

    counts = {k: len(rows) for k, rows in stages.items()}
    missing = [k for k, n in counts.items() if not n and k not in {"reader", "backend"}]
    ambiguous = [k for k in ("column", "model", "resource", "query", "mapping") if counts[k] > 1]
    truncated = [k for k, n in counts.items() if n > 12]
    if len(projection_hints) > 12 or any(row["columns_truncated"] for row in projection_hints):
        truncated.append("projection_hints")
    if len(other_exports) > 12:
        truncated.append("other_exports")
    partial = bool(blocked or missing or ambiguous or truncated or syntax_issues)
    state = "incomplete" if partial else "candidate"
    verdict = (
        f"{state.capitalize()} field trace {source} → {target}. "
        f"{counts['screen']} screen observations, {counts['export']} candidate export calls. "
        "Runtime field propagation unverified."
    )
    if partial:
        verdict += f" Missing {', '.join(missing) or 'none'}, ambiguous {', '.join(ambiguous) or 'none'}, {len(blocked)} unavailable files, {len(syntax_issues)} files with syntax issues, {len(truncated)} capped stages."
    return dict(
        summary=dict(
            verdict=verdict,
            mode="field",
            state=state,
            partial_success=partial,
            runtime_verified=False,
            missing=missing,
            ambiguous=ambiguous,
            truncated=truncated,
            counts=counts,
            other_export_count=len(other_exports),
            files_considered=len(files),
            files_inspected=inspected,
            unavailable_files=len(blocked),
            files_with_syntax_issues=len(syntax_issues),
        ),
        source=source,
        target=target,
        unavailable=sorted(blocked)[:12],
        syntax_issues=sorted(syntax_issues)[:12],
        stage_order=list(stages),
        projection_hints=projection_hints[:12],
        other_exports=other_exports[:12],
        stages={k: v[:12] for k, v in stages.items()},
        definition="Static field candidates. A mapping method name suggests the destination table. "
        "Model and endpoint matches use names. UI observations identify shared query files or callers. "
        "Export candidates receive query rows or a template reference. Other exports only share the screen. "
        "Projection hints share a method and field spelling only. Verify by changing one field and reopening the export.",
    )


@roam_capability(
    name="trace",
    category="exploration",
    summary="Show shortest path between two symbols",
    maturity="stable",
    mcp_expose=True,
    mcp_preset=("core", "debug"),
    side_effect=False,
    task_required=False,
    destructive=False,
    stale_sensitive=True,
    ai_safe=True,
    requires_index=True,
)
@click.command()
@click.argument("source")
@click.argument("target")
@click.option("--field", is_flag=True, help="Trace TABLE.FIELD to schema.table.column across indexed sources.")
@click.option("-k", "k_paths", default=3, help="Number of alternative paths to find")
@click.option(
    "--max-hops",
    type=int,
    default=6,
    show_default=True,
    help=(
        "cap path search at N edges. Conservative default keeps the search "
        "bounded on production-scale graphs (18K+ symbols). Increase for "
        "longer chains; combine with --exhaustive for Yen's k-shortest."
    ),
)
@click.option(
    "--exhaustive",
    is_flag=True,
    default=False,
    help=(
        "use Yen's k-shortest algorithm over the full graph. Slow on "
        "graphs > 18K symbols; default is a bounded BFS that respects "
        "--max-hops."
    ),
)
@click.pass_context
def trace(ctx, source, target, k_paths, max_hops, exhaustive, field=False):
    """Show shortest path between two symbols.

    Unlike ``impact`` (which shows the blast radius of one symbol), this
    command finds the shortest dependency path connecting two specific
    symbols. The default search is a bounded BFS capped at ``--max-hops``
    edges. Pass --exhaustive for directed paths in the full indexed graph.
    In JSON use edge_count to compare a path to the limit. The legacy
    hops field counts nodes including both endpoints.
    Scope either endpoint by its exact repo-relative file and symbol name.

    Use --field with TABLE.FIELD and schema.table.column in a joint index
    to investigate a FoxPro migration through PHP, SQL, TypeScript and Vue.
    This follows static conventions and reports missing or ambiguous stages.
    Consumers and exports need runtime verification. Symbol search options
    apply only to symbol paths.

    \b
    Examples:
      roam trace handle_login validate_token
      roam trace --field ORDERS.ACTIVE app.orders.is_active
      roam trace UserService.create AuditLog.write -k 3
      roam trace src/auth.py:login src/audit.py:log_event
      roam trace login logout --max-hops 10
      roam --json trace login logout --exhaustive

    See also ``impact`` (blast radius from one symbol), ``uses``
    (direct consumers), and ``why`` (architectural role of a symbol).
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    ensure_index()

    if field:
        if exhaustive or any(
            ctx.get_parameter_source(k) == click.core.ParameterSource.COMMANDLINE for k in ("max_hops", "k_paths")
        ):
            raise click.UsageError("Use --field separately from symbol path options")
        with open_db(readonly=True) as conn:
            data = _field_trace(conn, source, target)
        if json_mode:
            click.echo(to_json(json_envelope("trace", **data)))
        else:
            click.echo("VERDICT: " + data["summary"]["verdict"])
            for hint in data["projection_hints"]:
                click.echo(f"  possible response key {hint['key']} at {hint['path']}:{hint['line']} (route unverified)")
                for col in hint["columns"]:
                    click.echo(f"  possible column {col['field']} at {col['path']}:{col['column_line']}")
            for name, rows in data["stages"].items():
                for row in rows:
                    detail = row.get("symbol", row.get("qualified_name", ""))
                    where = f"{row['path']}:{row['line']}"
                    if row.get("line_kind") == "synthetic":
                        where = f"{row['path']}  {detail} + method line {row['method_line']}"
                        detail = f"memo [{row['memo_byte_start']},{row['memo_byte_end_exclusive']})"
                    label = row.get("evidence", row.get("kind", ""))
                    click.echo(f"  {name:9} {where}  {detail} {label}".rstrip())
            click.echo(data["definition"])
        return

    from roam.graph.builder import build_symbol_graph
    from roam.graph.pathfinding import (
        find_k_paths,
        find_symbol_id_with_tier,
        format_path,
    )

    with open_db(readonly=True) as conn:
        sym_count = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
        if exhaustive and sym_count > _MAX_EXHAUSTIVE_GRAPH_SYMBOLS:
            msg = (
                f"graph too large for exhaustive search ({sym_count} symbols); "
                f"drop --exhaustive to use bounded BFS within --max-hops={max_hops}"
            )
            if json_mode:
                click.echo(
                    to_json(
                        json_envelope(
                            "trace",
                            summary={
                                "verdict": msg,
                                "symbol_count": sym_count,
                                "state": "graph_too_large_for_exhaustive",
                                "partial_success": True,
                                "hops": 0,
                                "hops_definition": "path_node_count",
                                "edge_count": None,
                                "paths": 0,
                            },
                            source=source,
                            target=target,
                            paths=[],
                            path=None,
                            edge_count=None,
                            state="graph_too_large_for_exhaustive",
                            partial_success=True,
                        )
                    )
                )
            else:
                click.echo(f"VERDICT: {msg}")
            return

        # W1248 — ``resolution_block`` carries ``target="src -> tgt"`` for the
        # disclosure, but ``json_envelope`` already takes ``target=<tgt>`` as a
        # top-level kwarg. ``_TOP_LEVEL_RESERVED`` lists the keys we strip
        # before splatting the block as kwargs, and we also drop
        # ``partial_success`` because the caller computes a combined-OR value.
        _TOP_LEVEL_RESERVED = {"target", "partial_success"}

        def _disclosure_for_kwargs(block: dict) -> dict:
            return {k: v for k, v in block.items() if k not in _TOP_LEVEL_RESERVED}

        def _disclosure_for_summary(block: dict) -> dict:
            # Summary already carries source/target as separate fields too,
            # but the disclosure's ``target`` is the "<src -> tgt>" descriptor
            # and is safe to keep there as a self-describing label. We only
            # strip ``partial_success`` (re-computed with combined-OR).
            return {k: v for k, v in block.items() if k != "partial_success"}

        # W1249: ``find_symbol_id_with_tier`` returns ``(ids, tier)`` where
        # tier is one of {"symbol", "fuzzy", "unresolved"} -- the exact same
        # vocabulary the old ``_detect_resolution_tier`` re-query helper
        # computed. We capture it once here and reuse it across the
        # resolved + asymmetric-unresolved + both-resolved branches below.
        def _endpoint(value):
            from roam.commands.resolve import _parse_file_hint
            from roam.languages.registry import get_language_for_file

            hint, symbol = _parse_file_hint(value)
            if not hint or not get_language_for_file(hint):
                return find_symbol_id_with_tier(conn, value)
            # A scoped request never widens to another file or a substring.
            rows = conn.execute(
                "SELECT s.id FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE f.path = ? AND (s.name = ? OR s.qualified_name = ?) ORDER BY s.id",
                (hint.replace("\\", "/"), symbol, symbol),
            ).fetchall()
            return [row[0] for row in rows], "symbol" if rows else "unresolved"

        src_ids, src_tier = _endpoint(source)
        if not src_ids:
            # W1248 Pattern-2 variant-D: unresolved source. Surface the same
            # disclosure shape as the resolved path so MCP consumers don't have
            # to special-case the failure envelope.
            unresolved_block = resolution_disclosure("unresolved", target=f"{source} -> {target}")
            unresolved_block["src_resolution"] = "unresolved"
            unresolved_block["tgt_resolution"] = "unknown"
            if json_mode:
                click.echo(
                    to_json(
                        json_envelope(
                            "trace",
                            summary={
                                "verdict": f"symbol not found: '{source}'",
                                "error": "symbol_not_found",
                                "partial_success": True,
                                **_disclosure_for_summary(unresolved_block),
                            },
                            source=source,
                            target=target,
                            hint=symbol_not_found_hint(source),
                            partial_success=True,
                            **_disclosure_for_kwargs(unresolved_block),
                        )
                    )
                )
                raise SystemExit(1)
            click.echo(symbol_not_found_hint(source))
            raise SystemExit(1)

        tgt_ids, tgt_tier = _endpoint(target)
        if not tgt_ids:
            unresolved_block = resolution_disclosure("unresolved", target=f"{source} -> {target}")
            # Source resolved (else we'd have returned above) so ``src_tier``
            # is already populated from the W1249 tiered helper; surface it
            # so the envelope honestly reports the asymmetric outcome.
            unresolved_block["src_resolution"] = src_tier
            unresolved_block["tgt_resolution"] = "unresolved"
            if json_mode:
                click.echo(
                    to_json(
                        json_envelope(
                            "trace",
                            summary={
                                "verdict": f"symbol not found: '{target}'",
                                "error": "symbol_not_found",
                                "partial_success": True,
                                **_disclosure_for_summary(unresolved_block),
                            },
                            source=source,
                            target=target,
                            hint=symbol_not_found_hint(target),
                            partial_success=True,
                            **_disclosure_for_kwargs(unresolved_block),
                        )
                    )
                )
                raise SystemExit(1)
            click.echo(symbol_not_found_hint(target))
            raise SystemExit(1)

        # W1248 / W1249 Pattern-2 variant-D: both targets resolved. The
        # W1249 tiered helper already stamped ``src_tier`` / ``tgt_tier``
        # at the lookup sites above, so the envelope can disclose whether
        # the resolver landed on the exact-match rung or the LIKE-fallback
        # rung for either side without re-querying. The most-degraded
        # outcome wins for the top-level disclosure; per-target tiers are
        # surfaced via src_resolution / tgt_resolution extension fields.
        # ``find_symbol_id`` returns up to 50 fuzzy matches and cmd_trace
        # iterates all combinations — the disclosure makes that blow-up
        # visible without gating it (W1248 mandate: annotate, don't gate).
        combined_tier = _combine_resolution(src_tier, tgt_tier)
        resolution_block = resolution_disclosure(combined_tier, target=f"{source} -> {target}")
        resolution_block["src_resolution"] = src_tier
        resolution_block["tgt_resolution"] = tgt_tier
        # W1248 drive-by: surface the fuzzy LIMIT-50 ceiling when the resolver
        # hit it, so agents can choose to refine the query rather than wade
        # through up to 2500 (50 x 50) path-combinations downstream.
        _LIKE_LIMIT = 50
        if src_tier == "fuzzy" and len(src_ids) >= _LIKE_LIMIT:
            resolution_block["src_max_results_hit"] = True
        if tgt_tier == "fuzzy" and len(tgt_ids) >= _LIKE_LIMIT:
            resolution_block["tgt_max_results_hit"] = True
        verdict_suffix = _verdict_fuzzy_suffix(src_tier, tgt_tier)

        # W607-EQ -- substrate-boundary plumbing for cmd_trace.
        # ``_run_check_eq`` wraps each substrate helper so an uncaught
        # raise in any one boundary degrades to a sensible empty-floor
        # default AND surfaces a marker in ``_w607eq_warnings_out``
        # rather than crashing the trace command outright. cmd_trace is
        # the k-shortest-paths pathfinding command (Yen's exhaustive +
        # bounded BFS), sibling to cmd_closure (W607-EM, transitive
        # closure), cmd_cut (W607-EI, minimum edge cuts), and
        # cmd_simulate (W607-EF, counterfactual transforms) in the
        # structural-analysis / pathfinding family. A raise inside
        # ``build_symbol_graph``, the path-enumeration loops
        # (``find_k_paths`` / ``_find_bounded_paths``), the per-path
        # annotation (``_build_hops`` / ``_detect_hubs`` /
        # ``_classify_coupling`` / ``_path_quality``), or any downstream
        # verdict / envelope composer used to crash the trace command
        # outright. Marker family
        # ``trace_<phase>_failed:<exc_class>:<detail>``. Substrates
        # wrapped:
        #
        #   * resolve_source_target_symbols -- captures the already-
        #                                resolved (src_ids, tgt_ids,
        #                                tier-block) for downstream
        #                                disclosure consistency.
        #   * build_dependency_graph -- networkx graph from DB.
        #   * compute_k_shortest_paths -- the k-paths enumeration over
        #                                all (sid, tid) combinations.
        #   * extract_path_metrics   -- per-path hops + hubs + coupling
        #                                + quality annotations.
        #   * compose_verdict        -- LAW 6 single-line floor.
        #   * compose_facts          -- agent_contract.facts list.
        #   * compose_next_commands  -- agent_contract.next_commands.
        #   * serialize_envelope     -- JSON envelope emission.
        #   * format_text_output     -- text path-table emission.
        #
        # W978 7-discipline applied: (1) f-string verdict floor uses
        # literal zero-count text -- no Name references, (2) default=...
        # carries plain literals, (3) no json.dumps(default=str) needed
        # (no datetimes), (4) ``trace_*`` prefix is unique (collision-
        # checked by cross-prefix-discipline test), (5) len() at
        # kwarg-bind is gated by the envelope fallback, (6) len() /
        # if x: on a poisoned object only runs after the empty-floor
        # guard, (7) no dict.get(key, expensive_default) calls -- all
        # defaults are immutable literals.
        _w607eq_warnings_out: list[str] = []

        def _run_check_eq(phase, fn, *args, default=None, **kwargs):
            """Run one substrate helper with W607-EQ marker emission.

            On a clean call the result is returned as-is. On an uncaught
            exception, surface a
            ``trace_<phase>_failed:<exc_class>:<detail>`` marker via
            ``_w607eq_warnings_out`` and return *default* -- the
            envelope still emits cleanly with the remaining substrates.
            """
            try:
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 -- top-level disclosure
                _w607eq_warnings_out.append(f"trace_{phase}_failed:{type(exc).__name__}:{exc}")
                return default

        # W607-EQ: ``resolve_source_target_symbols`` substrate -- the
        # source + target id lists are already resolved (with tier
        # disclosure) by the find_symbol_id_with_tier calls above. The
        # substrate captures the resolved bundle so a raise here would
        # degrade to empty id lists; in practice this is a near-no-op
        # but keeps the substrate count uniform with sibling commands.
        def _resolve_source_target_symbols():
            return (list(src_ids), list(tgt_ids), src_tier, tgt_tier)

        resolved_bundle = _run_check_eq(
            "resolve_source_target_symbols",
            _resolve_source_target_symbols,
            default=([], [], "symbol", "symbol"),
        )
        if resolved_bundle is None:
            resolved_bundle = ([], [], "symbol", "symbol")
        _safe_src_ids, _safe_tgt_ids, _safe_src_tier, _safe_tgt_tier = resolved_bundle
        if not isinstance(_safe_src_ids, list):
            _safe_src_ids = []
        if not isinstance(_safe_tgt_ids, list):
            _safe_tgt_ids = []

        # W607-EQ: ``build_dependency_graph`` substrate -- DB -> networkx
        # graph. A raise here degrades to None which the downstream
        # path-enumeration substrate handles by returning the empty
        # path list.
        G = _run_check_eq(
            "build_dependency_graph",
            build_symbol_graph,
            conn,
            default=None,
        )

        # W607-EQ: ``compute_k_shortest_paths`` substrate -- the path
        # enumeration loop. A raise inside find_k_paths / the bounded
        # DFS degrades to an empty
        # unique-paths list so the downstream "no path" path kicks in.
        def _compute_k_shortest_paths():
            if G is None:
                return []
            # A file import alone says nothing about which two symbols
            # depend on each other. Require a directed symbol edge per step.
            all_paths_local: list = []
            for sid in _safe_src_ids:
                for tid in _safe_tgt_ids:
                    if sid == tid:
                        continue
                    if exhaustive:
                        paths_local = find_k_paths(G, sid, tid, k=k_paths, directed_only=True)
                    else:
                        paths_local = _find_bounded_paths(G, sid, tid, max_hops=max_hops, k=k_paths)
                    for p_local in paths_local:
                        all_paths_local.append(p_local)

            seen_local: set = set()
            unique_paths_local: list = []
            for p_local in all_paths_local:
                key_local = tuple(p_local)
                if key_local not in seen_local:
                    seen_local.add(key_local)
                    unique_paths_local.append(p_local)
            unique_paths_local.sort(key=len)
            return unique_paths_local[:k_paths]

        unique_paths = _run_check_eq(
            "compute_k_shortest_paths",
            _compute_k_shortest_paths,
            default=[],
        )
        if not isinstance(unique_paths, list):
            unique_paths = []

        if not unique_paths:
            # Distinguish "bounded search exhausted hop budget" from "definitive
            # no path under exhaustive search". The bounded case is a partial
            # result (a longer path may exist); the exhaustive case is final.
            if exhaustive:
                no_path_state = "no_path"
                no_path_verdict = f"no path found between {source} and {target} (exhaustive indexed search)"
                partial = False
            else:
                no_path_state = "no_path_within_hops"
                no_path_verdict = (
                    f"no path between {source} and {target} within --max-hops={max_hops}; "
                    f"increase --max-hops or pass --exhaustive"
                )
                partial = True
            # W1248 — combined-OR partial_success: fuzzy resolution on either
            # target degrades the verdict regardless of whether a path was
            # found, so OR it with the no-path partial flag. The verdict
            # suffix mirrors the same signal for text-only consumers.
            no_path_verdict = f"{no_path_verdict}{verdict_suffix}"
            partial = partial or combined_tier != "symbol"
            # W607-EQ: a substrate failure earlier (e.g. graph build or
            # path enumeration) also collapses to the "no_path" branch;
            # mirror the disclosure into both envelope locations so MCP
            # consumers see the marker regardless of which surface they
            # read, and flip partial_success on the degraded path.
            if _w607eq_warnings_out:
                partial = True
            if json_mode:
                no_path_summary: dict = {
                    "verdict": no_path_verdict,
                    "hops": 0,
                    "hops_definition": "path_node_count",
                    "edge_count": None,
                    "paths": 0,
                    "state": no_path_state,
                    "partial_success": partial,
                    "max_hops": max_hops,
                    "exhaustive": exhaustive,
                    # W1248 — Pattern-2 variant-D disclosure. The
                    # helper's own partial_success is suppressed
                    # here because we OR-combine it with the
                    # no-path partial flag above.
                    **_disclosure_for_summary(resolution_block),
                }
                no_path_kwargs: dict = dict(
                    summary=no_path_summary,
                    source=source,
                    target=target,
                    path=None,
                    edge_count=None,
                    paths=[],
                    coupling_summary="no directed path observed in the indexed search",
                    state=no_path_state,
                    partial_success=partial,
                    **_disclosure_for_kwargs(resolution_block),
                )
                if _w607eq_warnings_out:
                    no_path_summary["warnings_out"] = list(_w607eq_warnings_out)
                    no_path_kwargs["warnings_out"] = list(_w607eq_warnings_out)
                click.echo(to_json(json_envelope("trace", **no_path_kwargs)))
            else:
                echo_text_warnings(_w607eq_warnings_out)
                click.echo(f"VERDICT: {no_path_verdict}\n")
                click.echo(f"No dependency path between '{source}' and '{target}'.")
                if exhaustive:
                    click.echo("The indexed graph can miss dependencies through shared data or runtime dispatch.")
                else:
                    click.echo(
                        f"Bounded search exhausted at --max-hops={max_hops}. "
                        "Re-run with a larger --max-hops or pass --exhaustive."
                    )
            return

        # W607-EQ: ``extract_path_metrics`` substrate -- per-path hops +
        # hubs + coupling + quality annotation. A raise inside
        # ``_build_hops`` / ``_detect_hubs`` / ``_classify_coupling`` /
        # ``_path_quality`` / ``format_path`` degrades to an empty
        # annotated_paths list which the downstream "no annotated
        # paths" guard treats as a degraded no-path verdict.
        def _extract_path_metrics():
            annotated_paths_local: list = []
            for path_ids_local in unique_paths:
                annotated_local = format_path(path_ids_local, conn)
                hops_local = _build_hops(path_ids_local, annotated_local, G)
                hubs_local = _detect_hubs(path_ids_local, G)
                coupling_local = _classify_coupling(hops_local)
                quality_local = _path_quality(hops_local, hubs_local)

                # Mark hub nodes in hops
                hub_ids_local = {h[0] for h in hubs_local}
                hub_degrees_local = {h[0]: h[1] for h in hubs_local}
                for i_local, node_id_local in enumerate(path_ids_local):
                    if node_id_local in hub_ids_local:
                        hops_local[i_local]["is_hub"] = True
                        hops_local[i_local]["hub_degree"] = hub_degrees_local[node_id_local]

                annotated_paths_local.append(
                    {
                        "path_ids": path_ids_local,
                        "hops": hops_local,
                        "coupling": coupling_local,
                        "quality": round(quality_local, 2),
                        "hub_count": len(hubs_local),
                    }
                )

            # Sort by quality (desc), then length (asc)
            annotated_paths_local.sort(key=lambda ap: (-ap["quality"], len(ap["hops"])))
            return annotated_paths_local[:k_paths]

        annotated_paths = _run_check_eq(
            "extract_path_metrics",
            _extract_path_metrics,
            default=[],
        )
        if not isinstance(annotated_paths, list):
            annotated_paths = []

        # Coupling summary: strongest coupling across ALL paths (not just best-quality).
        # A hub-mediated call chain may rank lower on quality but still reveals
        # that runtime coupling exists — the summary should reflect that.
        _COUPLING_RANK = {
            "strong (direct call chain)": 4,
            "moderate (mixed call + import)": 3,
            "weak (via imports/template)": 2,
            "structural (file import)": 1,
        }
        coupling_summary = max(
            (ap["coupling"] for ap in annotated_paths),
            key=lambda c: _COUPLING_RANK.get(c, 0),
            default="none",
        )

        # W607-EQ: when ``extract_path_metrics`` degrades to an empty
        # list, we still owe the caller a coherent envelope. The first
        # path is referenced below as ``first`` / ``first_txt``; build a
        # safe-floor placeholder so the verdict composer + envelope can
        # bind without IndexError.
        if annotated_paths:
            first_hops = annotated_paths[0].get("hops", []) or []
        else:
            first_hops = []

        # W607-EQ: ``compose_verdict`` substrate -- LAW 6 single-line
        # trace floor. A raise degrades to the literal zero-count floor
        # string -- the W811/W817 Pattern-2 guard: never collapse to a
        # SAFE/passed verdict on the degraded path.
        def _compose_verdict():
            return (
                f"trace: {_edge_label(first_hops)} {source}->{target}, "
                f"{len(annotated_paths)} path"
                f"{'s' if len(annotated_paths) != 1 else ''} found, "
                f"{coupling_summary}{verdict_suffix}" + ("" if exhaustive else f" (--max-hops={max_hops})")
            )

        trace_verdict = _run_check_eq(
            "compose_verdict",
            _compose_verdict,
            default=f"trace: 0 hops {source}->{target}, 0 paths found, none",
        )
        if not isinstance(trace_verdict, str) or not trace_verdict:
            trace_verdict = f"trace: 0 hops {source}->{target}, 0 paths found, none"

        # W607-EQ: ``compose_facts`` substrate -- agent_contract.facts
        # list. A raise degrades to a single verdict-only fact so LAW 6
        # verdict-first invariant holds.
        def _compose_facts():
            return [
                trace_verdict,
                f"{len(annotated_paths)} paths",
                _edge_label(first_hops),
                f"coupling: {coupling_summary}",
            ]

        facts = _run_check_eq("compose_facts", _compose_facts, default=[trace_verdict])
        if facts is None:
            facts = [trace_verdict]

        # W607-EQ: ``compose_next_commands`` substrate -- conditional
        # advisory next-step suggestions. A raise degrades to an empty
        # list so the agent_contract still composes.
        def _compose_next_commands():
            cmds: list[str] = []
            if annotated_paths:
                cmds.append(f"roam impact {source}")
                cmds.append(f"roam impact {target}")
            return cmds

        next_commands = _run_check_eq(
            "compose_next_commands",
            _compose_next_commands,
            default=[],
        )
        if next_commands is None:
            next_commands = []

        is_partial = combined_tier != "symbol"
        # W607-EQ: any substrate marker forces partial_success on the
        # final envelope -- Pattern-2 silent-fallback guard.
        if _w607eq_warnings_out:
            is_partial = True

        if json_mode:
            # Backward-compatible: "path" = first path's hops, "hops" = first path hop count
            # W607-EQ: ``serialize_envelope`` substrate -- json_envelope
            # construction + click.echo emission. The wrap protects
            # against crashes inside the formatter call so the marker
            # surfaces and the function returns cleanly.
            envelope_summary: dict = {
                "verdict": trace_verdict,
                "hops": len(first_hops),
                "hops_definition": "path_node_count",
                "edge_count": _edge_count(first_hops),
                "paths": len(annotated_paths),
                "coupling": coupling_summary,
                "state": "ok" if annotated_paths else "no_path",
                "max_hops": max_hops,
                "exhaustive": exhaustive,
                "partial_success": is_partial,
                # W1248 — merge disclosure (omit duplicate
                # partial_success; computed above).
                **_disclosure_for_summary(resolution_block),
            }
            envelope_kwargs: dict = dict(
                summary=envelope_summary,
                source=source,
                target=target,
                hops=len(first_hops),
                hops_definition="path_node_count",
                edge_count=_edge_count(first_hops),
                path=first_hops if annotated_paths else None,
                coupling_summary=coupling_summary,
                state="ok" if annotated_paths else "no_path",
                partial_success=is_partial,
                paths=[
                    {
                        "hops": len(ap.get("hops", [])),
                        "edge_count": _edge_count(ap.get("hops")),
                        "coupling": ap.get("coupling", ""),
                        "quality": ap.get("quality", 0.0),
                        "hub_count": ap.get("hub_count", 0),
                        "path": ap.get("hops", []),
                    }
                    for ap in annotated_paths
                ],
                agent_contract={
                    "facts": facts,
                    "risks": [],
                    "next_commands": next_commands,
                    "confidence": None,
                },
                **_disclosure_for_kwargs(resolution_block),
            )
            # W607-EQ: mirror substrate markers into BOTH the top-level
            # envelope ``warnings_out`` AND ``summary.warnings_out`` so
            # MCP consumers see disclosure regardless of which surface
            # they read.
            if _w607eq_warnings_out:
                envelope_summary["warnings_out"] = list(_w607eq_warnings_out)
                envelope_kwargs["warnings_out"] = list(_w607eq_warnings_out)

            def _serialize_envelope():
                click.echo(to_json(json_envelope("trace", **envelope_kwargs)))

            _run_check_eq("serialize_envelope", _serialize_envelope, default=None)
            return

        # --- Text output ---
        # W607-EQ: ``format_text_output`` substrate -- the human-readable
        # text emission path. A raise inside the path loop (e.g. a
        # malformed hop dict) degrades to a verdict-only emission so the
        # user still sees the LAW 6 floor.
        def _format_text_output():
            click.echo(f"VERDICT: {trace_verdict}\n")

            if not annotated_paths:
                click.echo("(no paths to display)")
                click.echo(f"\nCoupling: {coupling_summary}")
                return

            if len(annotated_paths) == 1:
                ap = annotated_paths[0]
                hub_note = f", {ap['hub_count']} hub{'s' if ap['hub_count'] != 1 else ''}" if ap["hub_count"] else ""
                click.echo(f"Path ({_edge_label(ap['hops'])}, quality={ap['quality']}, {ap['coupling']}{hub_note}):")
                _print_path(ap["hops"])
            else:
                for idx, ap in enumerate(annotated_paths, 1):
                    hub_note = (
                        f", {ap['hub_count']} hub{'s' if ap['hub_count'] != 1 else ''}" if ap["hub_count"] else ""
                    )
                    click.echo(
                        f"\n=== Path {idx} of {len(annotated_paths)} "
                        f"({_edge_label(ap['hops'])}, quality={ap['quality']}, "
                        f"{ap['coupling']}{hub_note}) ==="
                    )
                    _print_path(ap["hops"])

            click.echo(f"\nCoupling: {coupling_summary}")

        _run_check_eq("format_text_output", _format_text_output, default=None)
        echo_text_warnings(_w607eq_warnings_out)


def _print_path(hops):
    """Print a single path in the text format."""
    for i, hop in enumerate(hops):
        if i == 0:
            click.echo(f"    {abbrev_kind(hop['kind'])}  {hop['name']}  {hop['location']}")
        else:
            edge = hop.get("edge_kind", "")
            edge_label = f"--{edge}-->" if edge else "->"
            click.echo(f"  {edge_label}  {abbrev_kind(hop['kind'])}  {hop['name']}  {hop['location']}")
        if hop.get("is_hub"):
            click.echo(f"           ^ hub (degree {hop['hub_degree']})")
