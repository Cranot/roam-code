"""Detector version stamps for drift detection (Audit A6).

The detector registry in :mod:`roam.catalog.detectors` is function-based —
each detector is a ``(task_id, way_id, detect_fn)`` tuple rather than a
subclass of a common ABC. That makes the "stamp VERSION on the class"
pattern used by :class:`roam.bridges.base.LanguageBridge` and
:class:`roam.languages.base.LanguageExtractor` a poor fit.

This module is the alternative: a flat mapping from ``task_id`` to a
SemVer-flavoured version string. When a detector's matching predicate
changes meaningfully (e.g. the nested-lookup tightening in migration 51
that added the ``loop_eq_with_dependent_write`` signal), bump the entry
here. The manifest captures the full map under ``component_versions``
so downstream consumers can spot that a finding emitted on day N was
produced by a different predicate than the one running on day N+1.

Bumping discipline (same as VERSION on the ABCs):

* Initial release of a detector lands at ``"1.0.0"``.
* Bump the patch when the predicate changes but the finding semantics
  are stable (e.g. tightening to reduce false-positives).
* Bump the minor when the detector starts emitting findings on cases it
  previously missed (recall improvement).
* Bump the major when the finding *shape* changes — new evidence keys,
  different ``confidence`` calibration, renamed ``detected_way``.

Detectors not listed default to :data:`DEFAULT_VERSION` (``"1.0.0"``).
"""

from __future__ import annotations

DEFAULT_VERSION: str = "1.0.0"

# Per-detector version overrides, keyed by ``task_id`` (the first element
# of each registry tuple). Most detectors are still at ``1.0.0`` so the
# explicit map is small — listing every detector here would be noise.
# Bumping a value below makes the change visible to the manifest writer
# and any future ``roam doctor`` drift check.
DETECTOR_VERSION_OVERRIDES: dict[str, str] = {
    # Require source-local evidence before recommending a Python loop alternative.
    "accumulation": "2.0.0",
    "max-min": "2.0.0",
    "unique": "2.0.0",
    "groupby": "2.0.0",
    "manual-gcd": "2.0.0",
    "string-reverse": "2.0.0",
    "sorting": "2.0.0",
    "string-concat": "2.0.0",
    "quadratic-string": "2.0.0",
    "py-manual-counter": "2.0.0",
    "py-quadratic-list-concat": "2.0.0",
    "py-sort-in-loop": "2.0.0",
    "py-deepcopy-in-loop": "2.0.0",
    "py-frame-concat-in-loop": "2.0.0",
    "list-prepend": "2.0.0",  # Python front insertion reviews use exact loop sites
    "py-pop0-queue": "2.0.0",  # receiver and growth evidence, review only
    "broad-except-swallow": "1.1.0",
    # Review-only findings separate workload priority from confidence.
    "busy-wait": "1.1.0",  # check Python sleep sites and clock bounds in their own loops
    "loop-invariant-call": "3.2.0",  # preserve independent bytearray channels mutated through a list
    "sort-to-select": "4.0.0",  # Python rankings also identify the producer and subscript
    "io-in-loop": "4.0.0",  # Python loop call locations and explicit symbol_start fallback
    "loop-lookup": "1.1.1",  # apply JS receiver checks to all indexed variants, including .mts and .cts
    # Scope the five JS idioms to executable script blocks in components.
    "js-shift-in-loop": "1.0.1",
    "js-concat-reassign-in-loop": "1.0.1",
    "js-push-then-sort-in-loop": "1.0.1",
    "js-json-deepclone": "2.1.0",  # one observed same-file Vue caller when the input binding is established
    "js-delete-in-loop": "1.0.1",
    "branching-recursion": "2.0.0",  # require repeatable states and shareable results
    "manual-power": "3.0.0",
    "spread-accumulator": "1.0.1",
    "serial-await-loop": "3.0.0",  # preserve ordering and failure semantics in review guidance
    # nested-lookup tightened in migration 51 (added the
    # loop_eq_with_dependent_write predicate to cut a ~85% FP rate on
    # PHP streaming-CSV / matrix-render code). Pre-W21 indexes built
    # with the looser predicate still carry the old findings; consumers
    # comparing manifests can spot the bump and trigger re-detection.
    "nested-lookup": "2.1.0",  # nested equality only, retain combined lookups
    # dangerous-eval tightened (2026-05-20) to suppress the RegExp.exec()
    # union FP: dotted `<receiver>.exec(` is the safe JS/TS regex API (kept
    # firing only for `child_process`/`cp` shell-exec receivers), and
    # `function exec(`/`def exec(` declaration lines are definitions, not
    # dynamic-exec call sites. Precision-only patch bump (zero TP loss).
    "dangerous-eval": "1.1.0",
    # list-membership tightened (2026-07-11, revise of parked #32): the
    # name-substring + nested-loop-compare predicate now also requires
    # the membership SHAPE — a strict-equality comparison (==/===/eq/is;
    # never !=/!==/<>/`is not`) in a boolean-returning / early-exit
    # position (`if a == b: return True|break` or `return a == b`).
    # Filter (`!=` + append), dispatch (`==` + continue/handle) and
    # identity-guard loops no longer qualify. Precision-only tightening;
    # no schema change (shape is read from source at detect time).
    "membership": "1.1.0",
}


def detector_version(task_id: str) -> str:
    """Return the version string for the detector keyed by *task_id*.

    Falls back to :data:`DEFAULT_VERSION` when no override is registered.
    """
    return DETECTOR_VERSION_OVERRIDES.get(task_id, DEFAULT_VERSION)
