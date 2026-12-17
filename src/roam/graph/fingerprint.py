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
