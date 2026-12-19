"""Graph-Isomorphism Transfer: topology fingerprint extraction and comparison."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import sys
from collections import Counter, defaultdict

import networkx as nx

from roam.graph.stats import gini_coefficient as _gini_coefficient


def case_value(value) -> str:
    """Canonical JSON keeps false distinct from 0, and preserves sequence order."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def probe_fingerprints(spec, family):
    """Bind the plan and its ordered inputs. Only stamp a side with every value."""

    def digest(value):
        return hashlib.sha256(case_value(value).encode()).hexdigest()

    inputs = digest([spec, [row["inputs"] for row in family]])
    result = {"inputs": inputs}
    for side in ("reference", "observed"):
        result[side] = digest([inputs, [r[side] for r in family]]) if all(side in r for r in family) else None
    return result


def case_fingerprints(rows):
    """Hash the paired input domain and both output vectors, independent of graph shape."""

    def digest(items):
        return hashlib.sha256(case_value(items).encode()).hexdigest()

    if not rows or any("reference" not in row or "observed" not in row for row in rows):
        return None
    ordered = sorted(rows, key=lambda row: row["id"])
    inputs = digest([[r["id"], r["inputs"]] for r in ordered])
    return {
        "inputs": inputs,
        **{side: digest([inputs, [r[side] for r in ordered]]) for side in ("reference", "observed")},
    }


def _hub_bridge_ratio(G: nx.DiGraph) -> float:
    """Ratio of hub nodes in the graph.

    A hub is defined as a node whose degree exceeds median + 2*MAD
    (Median Absolute Deviation).  This is a robust outlier definition.
    """
    if len(G) < 3:
        return 0.0
    degrees = sorted(G.degree(n) for n in G)
    n = len(degrees)
    median_deg = degrees[n // 2]
    deviations = sorted(abs(d - median_deg) for d in degrees)
    mad = deviations[n // 2]
    threshold = median_deg + 2 * max(mad, 1)
    hub_count = sum(1 for d in degrees if d > threshold)
    return round(hub_count / n, 4) if n > 0 else 0.0


def _dependency_direction(G: nx.DiGraph, layers: dict[int, int]) -> str:
    """Determine whether the dependency graph is top-down or bottom-up.

    Counts edges flowing from lower layers to higher layers (top-down)
    vs. higher to lower (bottom-up).  The majority direction wins.
    """
    down = 0  # lower-layer -> higher-layer (normal dependency direction)
    up = 0  # higher-layer -> lower-layer (reverse)
    for src, tgt in G.edges():
        src_layer = layers.get(src)
        tgt_layer = layers.get(tgt)
        if src_layer is None or tgt_layer is None:
            continue
        if src_layer < tgt_layer:
            down += 1
        elif src_layer > tgt_layer:
            up += 1
    return "top-down" if down >= up else "bottom-up"


def _classify_cluster_pattern(size_pct: float, conductance: float) -> str:
    """Classify a cluster into an architectural pattern label."""
    if size_pct > 40:
        return "monolith"
    if conductance < 0.1:
        return "island"
    if conductance > 0.5:
        return "leaky"
    return "module"


def _fast_cluster_quality(G: nx.DiGraph, cluster_map: dict[int, int]) -> dict:
    """Single-pass, output-identical wrapper around ``clusters._compute_cluster_quality``.

    ``clusters.cluster_quality`` previously computed per-cluster conductance by
    re-iterating ``undirected.edges()`` once per cluster -- O(clusters x edges).
    On roam-code that was ~10.6k clusters x ~49k edges, ~520M pure-Python
    set-membership iterations, costing ~25s+ in a single ``compute_fingerprint``
    call. The canonical implementation now uses the same single-pass accumulator
    as this helper, so both call sites share one correct-and-fast routine.
    """
    from roam.graph.clusters import _compute_cluster_quality

    return _compute_cluster_quality(G, cluster_map)


def compute_fingerprint(conn: sqlite3.Connection, G: nx.DiGraph) -> dict:
    """Extract a topology fingerprint from the indexed graph.

    The fingerprint captures the structural signature of the codebase
    without any source code, enabling cross-repo comparison and
    architectural pattern transfer.

    Parameters
    ----------
    conn : sqlite3.Connection
        Open roam database connection.
    G : nx.DiGraph
        Symbol graph built from the database.

    Returns
    -------
    dict
        Fingerprint with topology, clusters, hub_bridge_ratio,
        pagerank_gini, dependency_direction, and antipatterns sections.
    """
    from roam.graph.clusters import detect_clusters, label_clusters
    from roam.graph.cycles import algebraic_connectivity, find_cycles
    from roam.graph.layers import detect_layers
    from roam.graph.pagerank import compute_pagerank

    n_nodes = len(G)

    # -- Layers --
    layers = detect_layers(G)
    max_layer = max(layers.values(), default=0)
    n_layers = max_layer + 1 if layers else 0

    # Layer distribution (% of nodes per layer)
    layer_counts: dict[int, int] = Counter(layers.values())
    layer_distribution = []
    for i in range(n_layers):
        pct = round(layer_counts.get(i, 0) * 100 / n_nodes, 1) if n_nodes > 0 else 0.0
        layer_distribution.append(pct)

    # -- Algebraic connectivity (Fiedler) --
    fiedler = algebraic_connectivity(G)

    # -- Clusters & modularity --
    # Both ``_fast_cluster_quality`` and ``clusters.cluster_quality`` now
    # delegate to the shared ``clusters._compute_cluster_quality`` helper,
    # so the single-pass correct algorithm lives in one place.
    cluster_map = detect_clusters(G)
    quality = _fast_cluster_quality(G, cluster_map)
    modularity = quality["modularity"]

    # -- Tangle ratio: fraction of nodes in non-trivial SCCs --
    sccs = find_cycles(G, min_size=2)
    tangled_nodes = sum(len(scc) for scc in sccs)
    tangle_ratio = round(tangled_nodes / n_nodes, 4) if n_nodes > 0 else 0.0

    # -- Dependency direction --
    dep_direction = _dependency_direction(G, layers)

    # -- Cluster summaries --
    cluster_labels = label_clusters(cluster_map, conn)
    groups: dict[int, list[int]] = defaultdict(list)
    for nid, cid in cluster_map.items():
        groups[cid].append(nid)

    # Determine which layer each cluster mostly lives in
    cluster_summaries = []
    for cid, members in sorted(groups.items(), key=lambda x: -len(x[1])):
        size_pct = round(len(members) * 100 / n_nodes, 1) if n_nodes > 0 else 0.0
        conductance = quality["per_cluster"].get(cid, 0.0)
        # Most common layer for this cluster
        member_layers = [layers.get(m, 0) for m in members]
        majority_layer = Counter(member_layers).most_common(1)[0][0] if member_layers else 0

        # Roles distribution (kind counts)
        roles: dict[str, int] = Counter()
        for m in members:
            data = G.nodes.get(m, {})
            kind = data.get("kind", "unknown")
            roles[kind] += 1

        pattern = _classify_cluster_pattern(size_pct, conductance)

        cluster_summaries.append(
            {
                "label": cluster_labels.get(cid, f"cluster-{cid}"),
                "layer": majority_layer,
                "size_pct": size_pct,
                "conductance": conductance,
                "roles": dict(roles),
                "pattern": pattern,
            }
        )

    # -- PageRank Gini --
    pr = compute_pagerank(G)
    pagerank_gini = _gini_coefficient(list(pr.values())) if pr else 0.0

    # -- Hub/bridge ratio --
    hb_ratio = _hub_bridge_ratio(G)

    # -- Anti-patterns --
    # God objects: nodes with degree > 2 * average degree
    avg_degree = (sum(G.degree(n) for n in G) / n_nodes) if n_nodes > 0 else 0
    god_threshold = max(avg_degree * 2, 5)
    god_objects = sum(1 for n in G if G.degree(n) > god_threshold)

    # Cyclic clusters: SCCs that span multiple clusters
    cyclic_clusters = 0
    for scc in sccs:
        scc_cluster_ids = {cluster_map.get(n) for n in scc if n in cluster_map}
        scc_cluster_ids.discard(None)
        if len(scc_cluster_ids) > 1:
            cyclic_clusters += 1

    # -- Assemble fingerprint --
    fingerprint = {
        "topology": {
            "layers": n_layers,
            "layer_distribution": layer_distribution,
            "fiedler": fiedler,
            "modularity": modularity,
            "tangle_ratio": tangle_ratio,
        },
        "clusters": cluster_summaries,
        "hub_bridge_ratio": hb_ratio,
        "pagerank_gini": pagerank_gini,
        "dependency_direction": dep_direction,
        "antipatterns": {
            "god_objects": god_objects,
            "cyclic_clusters": cyclic_clusters,
        },
    }
    return fingerprint


# Keep the original normalization scales. They are *not* validity bounds:
# a Fiedler value can exceed 1 and there can be more than 50 high-degree nodes.
_METRIC_SCALES = {
    "layers": 20,
    "modularity": 1,
    "fiedler": 1,
    "tangle_ratio": 1,
    "hub_bridge_ratio": 1,
    "pagerank_gini": 1,
    "god_objects": 50,
    "cyclic_clusters": 20,
}


def fingerprint_metrics(fp: dict) -> dict[str, float]:
    """Read the comparison coordinates of a raw export without imputing missing data."""
    if not isinstance(fp, dict) or not isinstance(fp.get("topology"), dict):
        raise ValueError("Expected a raw topology fingerprint. Save one with roam fingerprint --export fp.json")
    if fp.get("dependency_direction") not in ("top-down", "bottom-up"):
        raise ValueError("Missing or invalid fingerprint dependency_direction")
    topology = fp["topology"]
    counts = fp.get("antipatterns")
    if not isinstance(counts, dict):
        raise ValueError("Missing fingerprint antipatterns")
    metrics = {}
    for name in _METRIC_SCALES:
        if name in {"god_objects", "cyclic_clusters"}:
            value = counts.get(name)
        elif name in {"pagerank_gini", "hub_bridge_ratio"}:
            value = fp.get(name)
        else:
            value = topology.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Missing or nonnumeric fingerprint metric {name}")
        # A graph cannot contain more nodes than an addressable Python container.
        if name in {"layers", "god_objects", "cyclic_clusters"}:
            valid = 0 <= value <= sys.maxsize and int(value) == value
        elif name == "fiedler":
            valid = 0 <= value <= sys.maxsize
        else:
            valid = (-1 if name == "modularity" else 0) <= value <= 1
        if not valid:
            raise ValueError(f"Out-of-range fingerprint metric {name}")
        metrics[name] = float(value)
    return metrics


def compare_fingerprints(fp1: dict, fp2: dict) -> dict:
    """Compare eight topology metrics, preserving the original scaled RMS score.

    A squared-distance share explains the score before clipping. It measures
    the influence of a coordinate, not the share of graph edges that changed.
    """
    left, right = fingerprint_metrics(fp1), fingerprint_metrics(fp2)

    per_metric = {}
    squared_diffs = {}
    for name, scale in _METRIC_SCALES.items():
        v1, v2 = left[name], right[name]
        delta = round(v1 - v2, 6)
        squared_diffs[name] = (abs(delta) / scale) ** 2
        direction = "higher" if delta > 0 else ("lower" if delta < 0 else "same")
        per_metric[name] = {
            "this": v1,
            "other": v2,
            "delta": delta,
            "direction": direction,
        }

    total = sum(squared_diffs.values())
    for name, squared_diff in squared_diffs.items():
        per_metric[name]["squared_distance_share"] = round(squared_diff / total, 6) if total else 0.0
    euclidean = round(math.sqrt(total / len(squared_diffs)), 4)

    # Similarity score: 1 - distance, clamped to [0, 1]
    similarity = round(max(0.0, min(1.0, 1.0 - euclidean)), 4)

    return {
        "similarity": similarity,
        "similarity_clipped": euclidean > 1.0,
        "largest_contributor": max(squared_diffs, key=squared_diffs.get) if total else None,
        "score_definition": "One minus scaled RMS distance over eight topology metrics, clipped at zero. Equal scores do not establish equal behavior.",
        "euclidean_distance": euclidean,
        "per_metric": per_metric,
        "direction_match": fp1.get("dependency_direction") == fp2.get("dependency_direction"),
    }


# Cross-language leads are lexical, independent of the topology score above.
# Retain a line on each side so a reviewer can disprove a plausible match.
_COMMON_TERMS = frozenset(
    """
    false true null none string integer float double boolean bool array object number
    local public private protected function static return class self this thisform
    const async await require from import export default else endif while then case
    switch break continue endcase enddo endfor foreach throw catch finally void
    procedure endproc endfunc parameters lparameters define select with replace into
    values insert update where order group count value data result empty length trim
    alltrim round create cursor table append blank scatter gather fields type name
    text endtext begin endtry typeof undefined endif echo print lower upper found seek skip scan locate otherwise
""".split()
)


def _procedure_terms(statements):
    import re

    terms = {}
    calls = []
    for line, code in statements:
        for token in re.finditer(r"\b[^\W\d_]\w{3,63}\b", code):
            term = token[0].replace("_", "").casefold()
            if len(term) < 4 or term in _COMMON_TERMS or term.isdecimal():
                continue
            terms.setdefault(term, line)
            if re.match(r"\s*\(", code[token.end() : token.end() + 20]) or re.search(
                r"(?i)\bdo\s+$", code[max(0, token.start() - 12) : token.start()]
            ):
                calls.append(term)
    return terms, set(zip(calls, calls[1:]))


def _source_references(comment):
    """Retain explicit filename:line pointers separately from executable terms."""
    import re

    pattern = r"(?i)(?<![\w./\\-])([\w.-]+\.(?:prg|mpr|php|py|js|ts|jsx|tsx|vue))\s*:\s*L?([1-9]\d{0,7})\b"
    for i, line in enumerate(comment.text.decode("utf8").split("\n"), comment.start_point.row + 1):
        for name, number in re.findall(pattern, line):
            yield name.casefold(), int(number), i


def _source_routines(path, raw):
    """Yield locations, statements and references from the supplied bytes."""
    from roam.commands.changed_files import parse_source_with_grammar
    from roam.index.parser import detect_language
    from roam.languages.foxpro_lang import (
        _RE_FUNC,
        FoxProExtractor,
        _checked_memo_methods,
        _decode_source,
        _logical_lines,
    )

    def fox_statements(lines, start):
        # Exclude the declaration, including abbreviated forms, but keep parameters.
        for n, text in enumerate(lines, start):
            if n == start and (match := _RE_FUNC.match(text)):
                text = text[match.end(2) :]
            yield n, text

    suffix = path.suffix.lower()
    if suffix in (".scx", ".vcx"):
        for method, code in _checked_memo_methods(raw, path):
            yield (
                method.qualified_name,
                1,
                None,
                "method_relative",
                fox_statements(code.splitlines(), 1),
                [],
                dict(memo_byte_start=method.memo_byte_start, memo_byte_end_exclusive=method.memo_byte_end_exclusive),
            )
        return
    if suffix in (".prg", ".mpr"):
        lines = _logical_lines(_decode_source(raw))
        for symbol in FoxProExtractor().extract_symbols(None, raw, str(path)):
            if symbol["kind"] in {"function", "method"}:
                start = symbol["line_start"]
                yield (
                    symbol["qualified_name"],
                    start,
                    symbol["line_end"],
                    "physical",
                    fox_statements(lines[start - 1 : symbol["line_end"]], start),
                    [],
                    {},
                )
        return

    language = detect_language(str(path))
    if language not in {"php", "python", "javascript", "typescript", "tsx", "vue"}:
        raise ValueError("unsupported_language")
    if language == "vue":
        from roam.languages.js_imports import script_regions_with_offsets

        if any(region[1] == "external" for region in script_regions_with_offsets(raw, language)):
            raise ValueError("external_script")
    tree, body, _ = parse_source_with_grammar(raw, language)
    if tree is None or tree.root_node.has_error:
        raise ValueError("parse_failed")
    kinds = {
        "function_definition",
        "function_declaration",
        "method_declaration",
        "method_definition",
        "arrow_function",
        "function_expression",
        "generator_function_declaration",
        "generator_function",
    }

    def declaration(n):
        if n.type not in kinds:
            return None
        name = n.child_by_field_name("name")
        if not name and n.parent and n.parent.type == "variable_declarator":
            name = n.parent.child_by_field_name("name")
        if not name and n.parent and n.parent.type == "pair":
            name = n.parent.child_by_field_name("key")
        return name

    def statements(root, references):
        # Exclude nested named functions from the enclosing declaration.
        stack = [root]
        start = root.start_byte
        declared = root.child_by_field_name("name")
        while stack:
            n = stack.pop()
            if n is not root and (
                n == declared
                or n.type in {"comment", "line_comment", "block_comment"}
                or declaration(n)
                or (n.type in {"string", "concatenated_string"} and n.parent.type == "block")
                or (
                    n.type == "expression_statement"
                    and n.named_child_count
                    and n.named_children[0].type in {"string", "concatenated_string"}
                )
            ):
                if n.type in {"comment", "line_comment", "block_comment"}:
                    references.extend(_source_references(n))
                yield start, n.start_byte
                start = n.end_byte
            else:
                stack.extend(reversed(n.named_children))
        yield start, root.end_byte

    def code_lines(root, references):
        line = root.start_point.row + 1
        prev = root.start_byte
        for a, b in statements(root, references):
            line += body.count(b"\n", prev, a)
            for i, chunk in enumerate(body[a:b].decode("utf-8").split("\n"), line):
                yield i, chunk
            line += body.count(b"\n", a, b)
            prev = b

    stack = [(tree.root_node, "")]
    while stack:
        node, prefix = stack.pop()
        if node.type in {"class_declaration", "class_definition", "interface_declaration"}:
            class_name = node.child_by_field_name("name")
            if class_name:
                prefix = class_name.text.decode("utf8") + "."
        name = declaration(node)
        if name:
            references = []
            yield (
                prefix + name.text.decode("utf8"),
                node.start_point.row + 1,
                node.end_point.row + 1,
                "physical",
                code_lines(node, references),
                references,
                {},
            )
        stack.extend((child, prefix) for child in reversed(node.named_children))


def _counterpart_files(root, plan):
    from pathlib import PurePosixPath

    from roam.index.parser import _find_sct_path, _pack_scx_sct

    files = []
    skipped = []
    seen = set()
    sides = {"sources": [], "targets": []}
    remaining = 32 * 1024 * 1024
    for side, items in sides.items():
        paths = plan.get(side)
        ceiling = 128 if side == "sources" else 512
        if not isinstance(paths, list) or not 1 <= len(paths) <= ceiling:
            raise ValueError(f"Supply 1 to {ceiling} paths for {side}")
        for key in paths:
            if (
                not isinstance(key, str)
                or not key
                or len(key) > 1024
                or not key.isprintable()
                or ":" in key
                or "\\" in key
                or PurePosixPath(key).is_absolute()
                or any(p in {"", ".", ".."} for p in key.split("/"))
            ):
                raise ValueError("Use literal relative paths inside the manifest directory")
            path = root / key
            try:
                resolved = path.resolve()
                if not resolved.is_relative_to(root) or resolved in seen:
                    raise ValueError("Supply distinct files under the manifest directory")
                seen.add(resolved)
                if not path.is_file():
                    raise OSError
                size = path.stat().st_size
                paired = path.suffix.lower() in {".scx", ".vcx"}
                if paired:
                    memo = _find_sct_path(path)
                    if memo is None or not memo.resolve().is_relative_to(root) or not memo.is_file():
                        raise OSError
                    size += memo.stat().st_size
                if size > 8 * 1024 * 1024 or size > remaining:
                    raise ValueError("Use at most 8 MiB per file including companions and 32 MiB total")
                raw = path.read_bytes()
                if paired:
                    raw = _pack_scx_sct(path, raw, report=False)
                remaining -= size
                if len(raw) != size + (4 if paired else 0):
                    raise OSError
            except (OSError, RuntimeError):
                skipped.append(dict(side=side, path=key, reason="unreadable"))
                continue
            rows = []
            digest = hashlib.sha256(raw).hexdigest()
            fox = paired or path.suffix.lower() in {".prg", ".mpr"}
            try:
                for name, line, end, basis, statements, references, extra in _source_routines(path, raw):
                    terms, calls = _procedure_terms(statements)
                    info = dict(
                        path=key,
                        name=name,
                        line=line,
                        end_line=end,
                        line_kind=basis,
                        term_lines="statement_start" if fox else "physical",
                        **extra,
                    )
                    rows.append((info, terms, calls, references))
            except (ValueError, RecursionError, IndexError) as exc:
                reason = str(exc) if str(exc) in {"unsupported_language", "external_script"} else "unparsed"
                skipped.append(dict(side=side, path=key, reason=reason))
                continue
            if len(items) + len(rows) > (512 if side == "sources" else 20000):
                raise ValueError("Reduce the panel to 512 source and 20000 target procedures")
            files.append(dict(side=side, path=key, sha256=digest, procedures=len(rows)))
            items.extend(rows)
    return sides["sources"], sides["targets"], files, skipped


def procedure_counterparts(root, plan):
    """Rank evidence by distinct shared terms weighted by inverse target frequency."""
    if not isinstance(plan, dict) or set(plan) - {"limit"} != {"sources", "targets"}:
        raise ValueError("Supply sources, targets and optionally limit")
    limit = plan.get("limit", 3)
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError("Use a limit from 1 to 10")
    sources, targets, files, skipped = _counterpart_files(root, plan)
    postings = defaultdict(list)
    basenames = Counter(p.rsplit("/", 1)[-1].casefold() for p in plan["sources"])
    # Attribute a bare line citation to its unique innermost declaration.
    ranges = defaultdict(list)
    for index, (info, *_rest) in enumerate(sources):
        if info["end_line"]:
            ranges[info["path"].rsplit("/", 1)[-1].casefold()].append((info["line"], info["end_line"], index))
    owners = {}
    citations = defaultdict(list)
    for i, (_, terms, _, refs) in enumerate(targets):
        for basename, number, line in refs:
            if basenames[basename] != 1:
                continue
            key = (basename, number)
            if key not in owners:
                spans = sorted((b - a, j) for a, b, j in ranges[basename] if a <= number <= b)
                owners[key] = spans[0][1] if spans and (len(spans) == 1 or spans[0][0] < spans[1][0]) else None
            if owners[key] is not None:
                citations[owners[key], i].append((number, line))
        for term in terms:
            postings[term].append(i)
    count = len(targets)
    weights = {k: 1 + math.log((count + 1) / (len(v) + 1)) for k, v in postings.items()}
    gaps = not count or any(item["side"] == "targets" for item in skipped)
    procedures = []
    omitted = 0
    visits = 0
    for index, (origin, terms, calls, _) in enumerate(sources):
        matches = defaultdict(list)
        for word in sorted(terms):
            ids = postings.get(word, ())
            visits += len(ids)
            if visits > 2000000:
                raise ValueError("Reduce the panel below two million term matches")
            for idx in ids:
                matches[idx].append(word)
        ranked = []
        pointers = {}
        for i, shared in matches.items():
            if len(shared) < 2:
                continue
            dest, other, sequence, _ = targets[i]
            references = sorted(set(citations.get((index, i), ())))
            pointers[i] = references
            pairs = len(calls & sequence)
            score = round(sum(weights[k] for k in shared) + pairs, 6)
            # A large procedure can share many tokens with an unrelated small one.
            weak = not references and 2 * len(shared) < max(len(terms), len(other))
            ranked.append((not references, weak, -score, dest["path"], dest["line"], i, pairs))
        ranked.sort()
        state = "unknown" if gaps else "none_found"
        if ranked:
            state = "weak_overlap" if ranked[0][1] else "candidate"
            if len(ranked) > 1 and ranked[0][:3] == ranked[1][:3]:
                state = "ambiguous"
        elif not gaps and len(terms) < 2:
            state = "insufficient"
        choices = []
        for _, weak, negative, _, _, i, pairs in ranked[:limit]:
            dest, other, _, _ = targets[i]
            shared = sorted(matches[i], key=lambda k: (-weights[k], k))
            evidence = [
                dict(term=w, source_line=terms[w], target_line=other[w], target_frequency=len(postings[w]))
                for w in shared[:6]
            ]
            choices.append(
                dict(
                    **dest,
                    basis="source_reference" if pointers[i] else "weak_overlap" if weak else "balanced_overlap",
                    target_terms=len(other),
                    weight=-negative,
                    shared_terms=len(shared),
                    ordered_calls=pairs,
                    evidence=evidence,
                    references=[dict(source_line=n, target_line=at) for n, at in pointers[i][:3]],
                    reference_count=len(pointers[i]),
                )
            )
        left = len(ranked) - len(choices)
        omitted += left
        procedures.append(dict(**origin, state=state, source_terms=len(terms), candidates=choices, omitted=left))
    totals = Counter(row["state"] for row in procedures)
    unavailable = not sources or not targets

    def count_label(n, noun):
        return f"{n} {noun}" if n == 1 else f"{n} {noun}s"

    summary = dict(
        verdict=(
            f"{count_label(totals['candidate'], 'lead')}, {count_label(totals['weak_overlap'], 'weak overlap')}, "
            f"{totals['ambiguous']} tied, {totals['insufficient']} with too few terms, "
            f"{totals['none_found']} without a match, {totals['unknown']} unknown across "
            f"{count_label(len(sources), 'procedure')} and {count_label(count, 'target')}. "
            f"{count_label(len(skipped), 'unexamined file')}, {count_label(omitted, 'omitted candidate')}."
        ),
        state="unavailable" if unavailable else "review",
        source_procedures=len(sources),
        target_procedures=count,
        source_files=len(plan["sources"]),
        target_files=len(plan["targets"]),
        unexamined_files=len(skipped),
        candidate=totals["candidate"],
        weak_overlap=totals["weak_overlap"],
        insufficient=totals["insufficient"],
        none_found=totals["none_found"],
        ambiguous=totals["ambiguous"],
        unknown=totals["unknown"],
        omitted_candidates=omitted,
        partial_success=bool(unavailable or skipped or omitted or totals["ambiguous"] or totals["insufficient"]),
    )
    if unavailable:
        summary["verdict"] = "Counterpart comparison unavailable. " + summary["verdict"]
    return dict(
        summary=summary,
        files=files,
        unexamined=skipped,
        procedures=procedures,
        definition="Review leads only. Require two distinct normalized terms. Prioritize a comment pointing into a uniquely named source file and procedure range. Verify the cited revision. Next prefer terms covering at least half of each routine. Weight each shared term by 1 + ln((targets + 1)/(frequency + 1)), plus one per shared adjacent call-name pair. Show six rarest terms. Absence of a lead cannot establish missing behavior.",
    )
