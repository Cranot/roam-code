"""Topological layer detection and violation finding."""

from __future__ import annotations

import sqlite3
from threading import Lock
from weakref import WeakKeyDictionary

import networkx as nx

from roam.db.connection import batched_in

# One live graph at most, released when its last owner drops it.
_last_layers = WeakKeyDictionary()
_layer_lock = Lock()


def detect_layers(G: nx.DiGraph) -> dict[int, int]:
    """Assign a layer number to every node using longest-path from sources.

    * Nodes with no incoming edges get layer 0.
    * Each other node's layer = max(layer of predecessors) + 1.
    * Cycles are handled by first condensing the graph into a DAG of SCCs.

    Returns ``{node_id: layer_number}``.
    """
    if len(G) == 0:
        return {}

    # Commands in one process often receive the same builder graph. Its
    # identity alone cannot establish that its edges have stayed the same.
    # Layering depends only on the directed topology, including isolates.
    # Restrict retention to ordinary integer-ID graphs. A view can change
    # with its parent and arbitrary node objects could keep a graph alive.
    if type(G) is not nx.DiGraph or hasattr(G, "_graph") or any(type(n) is not int for n in G):
        return _compute_layers(G)

    topology = tuple((node, *targets) for node, targets in G.adjacency())
    with _layer_lock:
        cached = _last_layers.get(G)
    if cached is not None and cached[0] == topology:
        return cached[1].copy()

    layers = _compute_layers(G)
    # Only a successful computation may replace the prior result. Callers
    # own their returned dict, so a filter or annotation cannot pollute it.
    with _layer_lock:
        _last_layers.clear()
        _last_layers[G] = (topology, layers.copy())
    return layers


def _compute_layers(G: nx.DiGraph) -> dict[int, int]:
    """The generation of an SCC is its longest distance from any source."""
    condensation = nx.condensation(G)
    mapping = condensation.graph["mapping"]
    levels = {
        component: level
        for level, generation in enumerate(nx.topological_generations(condensation))
        for component in generation
    }
    return {node: levels[mapping[node]] for node in G}


def find_violations(G: nx.DiGraph, layers: dict[int, int]) -> list[dict]:
    """Find edges that go *upward* from a higher layer to a lower layer.

    In a healthy layered architecture, dependencies should flow downward
    (layer N depends on layer N-1 or lower).  An edge from a node at
    layer L_src to a node at layer L_tgt where L_tgt < L_src is a
    potential violation (a lower layer depending on a higher one).

    Each violation includes a ``severity`` weight proportional to the
    layer distance jumped.  Crossing many layers (e.g., L7 → L1) is
    architecturally worse than a single-layer skip (L2 → L1).

    Returns a list of dicts::

        [{"source": id, "target": id, "source_layer": int, "target_layer": int,
          "layer_distance": int, "severity": float}]
    """
    violations: list[dict] = []
    max_layer = max(layers.values(), default=0) or 1
    for src, tgt in G.edges:
        src_layer = layers.get(src)
        tgt_layer = layers.get(tgt)
        if src_layer is None or tgt_layer is None:
            continue
        if src_layer > tgt_layer:
            distance = src_layer - tgt_layer
            # Severity normalized by max possible distance, so it's in [0, 1]
            severity = round(distance / max_layer, 3)
            violations.append(
                {
                    "source": src,
                    "target": tgt,
                    "source_layer": src_layer,
                    "target_layer": tgt_layer,
                    "layer_distance": distance,
                    "severity": severity,
                }
            )
    # Sort for deterministic output (severity desc, then by source/target ID)
    violations.sort(key=lambda v: (-v["severity"], v["source"], v["target"]))
    return violations


def format_layers(layers: dict[int, int], conn: sqlite3.Connection) -> list[dict]:
    """Annotate layer assignments with symbol metadata.

    Returns a list of dicts sorted by layer::

        [
            {
                "layer": 0,
                "symbols": [
                    {"id": 1, "name": "foo", "kind": "function", "file_path": "..."},
                    ...
                ],
            },
            ...
        ]
    """
    if not layers:
        return []

    # Use the shared batched_in() helper instead of hand-rolling placeholder
    # batching — keeps the SQLite 999-param ceiling logic single-sourced and
    # matches the pattern in cycles.py:format_cycles.
    all_ids = list(layers.keys())
    rows = batched_in(
        conn,
        "SELECT s.id, s.name, s.kind, f.path AS file_path "
        "FROM symbols s JOIN files f ON s.file_id = f.id "
        "WHERE s.id IN ({ph})",
        all_ids,
    )
    lookup: dict[int, dict] = {}
    for sid, name, kind, fpath in rows:
        lookup[sid] = {"id": sid, "name": name, "kind": kind, "file_path": fpath}

    # Group by layer
    layer_groups: dict[int, list[dict]] = {}
    for node_id, layer in layers.items():
        if node_id not in lookup:
            continue
        layer_groups.setdefault(layer, []).append(lookup[node_id])

    result = []
    for layer_num in sorted(layer_groups):
        symbols = sorted(layer_groups[layer_num], key=lambda s: s["name"])
        result.append({"layer": layer_num, "symbols": symbols})
    return result
