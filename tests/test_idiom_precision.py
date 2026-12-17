"""Precision guards for the python-idiom detectors (2026-06-05 deep-verify
dogfood). Three detectors self-flagged or over-matched when run on their own /
real source; these pin the fixes so the `roam verify --deep` patterns surface
stays high-signal.
"""

from __future__ import annotations

import ast
import re

from roam.catalog.python_idioms import (
    _LAMBDA_IN_LOOP_RE,
    _match_in_doc_or_comment,
    _strip_strings_and_comments,
)


def _first_matches(source):
    from roam.catalog.python_idioms import first_match_lookups

    return list(first_match_lookups(ast.parse(source)))


def test_first_match_lookups_repeated_pairs_and_projections():
    source = """\
def render(rows, edges):
    for (a, b), meta in sorted(edges.items()):
        α = next(r for r in rows if r["id"] == a)
        β = next((r.label for r in rows if b == r.id), None)
    return [(next(g["label"] for g in rows if g["id"] == a),
             next(g["label"] for g in rows if g["id"] == b))
            for (a, b), meta in sorted(edges.items())]
"""
    assert _first_matches(source) == [
        (3, 14, "rows", "id", "raises"),
        (4, 14, "rows", "id", "default"),
        (5, 14, "rows", "id", "raises"),
        (6, 14, "rows", "id", "raises"),
    ]
    assert _first_matches("def f(keys, rows):\n    return [next(r for r in rows if r.code == k.code) for k in keys]")


def test_first_match_lookups_require_stable_collection_and_dependent_key():
    hit = "next((r for r in rows if r.id == key), None)"
    loop = "for key in keys:\n    row = " + hit
    for source in (
        "row = " + hit,
        "next = custom\n" + loop,
        "from elsewhere import other as next\n" + loop,
        "def f(next):\n    for key in keys:\n        row = " + hit,
        "def f():\n    for key in keys:\n        row = " + hit + "\n    next = custom",
        loop.replace("row = ", "def later(): return "),
        loop.replace("row = ", "row = lambda: "),
        loop.replace("row = ", "rows = by_key[key]\n    row = "),
        loop.replace("row = ", "key = fixed\n    row = "),
        loop + "\n    rows.append(row)",
        loop + "\n    rows[0].id = key",
        loop + "\n    break",
        "[" + hit + " for key in rows]",
        loop.replace("key in keys", "key in rows"),
        loop.replace("r in rows", "r in key"),
        loop.replace("r.id == key", "r.id == constant"),
        loop.replace("r.id == key", "r.id == key and r.active"),
        loop.replace("r.id == key", "r.id != key"),
        loop.replace("r.id == key", "key == key"),
        loop.replace("r in rows", "key in rows"),
        "for key in keys:\n    pass\nelse:\n    row = " + hit,
    ):
        assert not _first_matches(source), source


def test_match_in_doc_or_comment():
    """The shared helper that keeps RAW-text detectors (logger-fstring,
    regex-alt-join) from flagging their OWN documentation."""
    code = (
        "real = 1\n"
        '    # logger.info(f"a={a}") full-line comment\n'
        "def f():\n"
        '    """docstring mentions re.compile("|".join(xs))."""\n'
        "    return real\n"
    )
    assert _match_in_doc_or_comment(code, code.index("logger.info")) is True  # full-line comment
    assert _match_in_doc_or_comment(code, code.index("re.compile")) is True  # in docstring
    assert _match_in_doc_or_comment(code, code.index("real = 1")) is False  # real code


def _lambda_in_loop_flags(code: str) -> list[str]:
    """Mirror detect_lambda_in_loop's match + capture check on raw code."""
    t = _strip_strings_and_comments(code)
    out = []
    for m in _LAMBDA_IN_LOOP_RE.finditer(t):
        var = m.group(1)
        le = t.find("\n", m.end())
        tail = t[m.end() : (le if le != -1 else len(t))]
        if re.search(rf"\b{re.escape(var)}\b", tail):
            out.append(var)
    return out


def test_lambda_in_loop_skips_non_capturing():
    # SAFE: a sort-key lambda after an unrelated loop never captures `nb`.
    safe = "    for nb in adj:\n        pass\n    xs.sort(key=lambda c: -len(c))\n"
    assert _lambda_in_loop_flags(safe) == []
    # REAL late-binding bug: the lambda captures the loop var `i`.
    bug = "    for i in range(3):\n        cbs.append(lambda: f(i))\n"
    assert _lambda_in_loop_flags(bug) == ["i"]


# ---- applicability gate (content-driven detector selection) ----


def test_applicable_idiom_detectors_is_content_driven():
    """Only detectors whose trigger token is present run; generic ones always
    run. Makes the deep-verify sweep fire just the checks the change can trip."""
    from roam.catalog.python_idioms import DEFAULT_PYTHON_IDIOM_DETECTORS, applicable_idiom_detectors

    ids = lambda txt: {t for t, _w, _f in applicable_idiom_detectors(txt)}
    plain = ids("def f(x):\n    return x + 1\n")
    assert "py-pandas-iterrows" not in plain  # no pandas → skipped
    assert "py-django-n1" not in plain  # no django → skipped
    assert "py-regex-alt-join" not in plain  # no re.compile → skipped
    # generic (no trigger) detectors always run
    assert "py-mutable-default-arg" in plain
    # content-present → detector included
    assert "py-regex-alt-join" in ids("p = re.compile(x)")
    assert "py-django-n1" not in ids("User.objects.filter(x)")
    assert "py-fastapi-depends" not in ids("Depends(get_user)")
    assert "py-lambda-in-loop" in ids("g = lambda y: y")
    # plain code runs strictly fewer detectors than the default registry
    assert len(plain) < len(DEFAULT_PYTHON_IDIOM_DETECTORS)


def test_measured_bad_idioms_are_opt_in_not_default():
    """Measured-bad stranger-repo detectors stay sold-surface opt-in."""
    from roam.catalog.python_idioms import (
        DEFAULT_PYTHON_IDIOM_DETECTORS,
        EXPERIMENTAL_PYTHON_IDIOM_DETECTOR_NAMES,
        PYTHON_IDIOM_DETECTORS,
    )

    default_names = {fn.__name__ for _task, _way, fn in DEFAULT_PYTHON_IDIOM_DETECTORS}
    all_names = {fn.__name__ for _task, _way, fn in PYTHON_IDIOM_DETECTORS}

    assert EXPERIMENTAL_PYTHON_IDIOM_DETECTOR_NAMES == {
        "detect_django_n1",
        "detect_fastapi_depends",
    }
    assert EXPERIMENTAL_PYTHON_IDIOM_DETECTOR_NAMES.isdisjoint(default_names)
    assert EXPERIMENTAL_PYTHON_IDIOM_DETECTOR_NAMES <= all_names


# ---- loop-body performance idioms (2026-06-11 wave) ----


def _hits(regex, code):
    from roam.catalog.python_idioms import _strip_strings_and_comments as strip

    return list(regex.finditer(strip(code)))


def test_manual_counter_in_loop():
    from roam.catalog.python_idioms import _MANUAL_COUNTER_IN_LOOP_RE as R

    bug = "    for x in xs:\n        counts[x] = counts.get(x, 0) + 1\n"
    assert _hits(R, bug)
    # different dict on the right side — not the counting idiom
    safe = "    for x in xs:\n        counts[x] = other.get(x, 0) + 1\n"
    assert not _hits(R, safe)
    # outside any loop — single increment is fine
    safe2 = "    counts[x] = counts.get(x, 0) + 1\n"
    assert not _hits(R, safe2)


def test_quadratic_list_concat_in_loop():
    from roam.catalog.python_idioms import _LIST_REASSIGN_CONCAT_IN_LOOP_RE as R

    bug = "    for x in xs:\n        acc = acc + [x]\n"
    assert _hits(R, bug)
    safe = "    for x in xs:\n        acc = other + [x]\n"  # not self-concat
    assert not _hits(R, safe)
    safe2 = "    acc = acc + [x]\n"  # outside a loop
    assert not _hits(R, safe2)


def test_append_then_sort_in_loop():
    from roam.catalog.python_idioms import _APPEND_THEN_SORT_IN_LOOP_RE as R

    bug = "    for x in xs:\n        acc.append(x)\n        acc.sort()\n"
    assert _hits(R, bug)
    bug2 = "    for x in xs:\n        acc.append(x)\n        top = sorted(acc)[:3]\n"
    assert _hits(R, bug2)
    # sorting a DIFFERENT, per-iteration collection is legitimate
    safe = "    for g in groups:\n        acc.append(g)\n        ordered = sorted(g.items())\n"
    assert not _hits(R, safe)


def test_pop0_in_loop():
    from unittest.mock import patch

    from roam.catalog import python_idioms as idioms

    source = """
def build():
    bins = {1: [], 2: []}
    return bins

def choose():
    bins = build()
    while bins:
        chosen = 1
        # LONG
        emit(bins[chosen].pop(0))

class Graph:
    def children(self, node):
        if not node:
            return []
        return [n for n in node.children]

    def walk(self, node):
        q = self.children(node)
        while q:
            item = q.pop(0)
            q.extend(self.children(item))

def plain(xs):
    queue = list(xs)
    for x in xs:
        emit(queue.pop (
            0
        ))

def decoys(xs, mapping: dict):
    q = []
    d = {0: 42}
    while xs:
        d.pop(0)
        mapping.pop(0)
        q.pop()
        def inner():
            return q.pop(0)
    else:
        q.pop(0)
    q.pop(0)

def replaced():
    bins = build()
    bins[1] = {0: "not a list"}
    while bins:
        bins[1].pop(0)

def unknown(xs):
    q = []
    q = {0: 42}
    for i in xs:
        q.pop(0)
""".replace("LONG", "x" * 400)
    with (
        patch.object(idioms, "_python_files", return_value=[(1, "app.py")]),
        patch.object(idioms, "_file_text", return_value=source),
        patch.object(idioms, "_line_to_symbol", return_value=[(1, 1, 99, "func")]),
    ):
        hits = idioms.detect_pop0_in_loop(None)
    assert [h["location"] for h in hits] == ["app.py:11", "app.py:22", "app.py:28"]
    queues = {h["evidence"]["queue"]["receiver"]: h["evidence"]["queue"] for h in hits}
    assert queues["bins[chosen]"]["origin"] == "list_bucket"
    assert queues["q"]["growth_observed"] is True
    assert all(h["review_only"] and h["detector_version"] for h in hits)
    applicable = idioms.applicable_idiom_detectors("queue.pop (\n 0)")
    assert any(task == "py-pop0-queue" for task, _, _ in applicable)


def test_queue_growth_belongs_to_the_removal_loop():
    import ast

    from roam.catalog.python_idioms import _queue_sites

    tree = ast.parse("""
def trim(rows):
    section = []
    for row in rows:
        section.append(row)
    while section and not section[0]:
        section.pop(0)
    return section
""")
    ((_, evidence),) = _queue_sites(tree)
    assert evidence["growth_observed"] is False
    assert evidence["inspects_front"] is True


def test_deepcopy_in_loop():
    from roam.catalog.python_idioms import _DEEPCOPY_IN_LOOP_RE as R

    bug = "    for x in xs:\n        y = deepcopy(template)\n"
    assert _hits(R, bug)
    safe = "    y = deepcopy(template)\n    for x in xs:\n        pass\n"
    assert not _hits(R, safe)


def test_frame_concat_in_loop():
    from roam.catalog.python_idioms import _FRAME_CONCAT_IN_LOOP_RE as R

    bug = "    for chunk in chunks:\n        df = pd.concat([df, chunk])\n"
    assert _hits(R, bug)
    bug2 = "    for a in arrays:\n        out = np.vstack([out, a])\n"
    assert _hits(R, bug2)
    safe = "    df = pd.concat(parts)\n"  # single concat after collecting
    assert not _hits(R, safe)


def test_new_perf_idioms_are_registered_with_triggers():
    """Registry + applicability-gate wiring for the six new detectors."""
    from roam.catalog.python_idioms import _IDIOM_TRIGGERS, PYTHON_IDIOM_DETECTORS

    new = {
        "py-manual-counter",
        "py-quadratic-list-concat",
        "py-sort-in-loop",
        "py-pop0-queue",
        "py-deepcopy-in-loop",
        "py-frame-concat-in-loop",
    }
    registered = {t for t, _w, _f in PYTHON_IDIOM_DETECTORS}
    assert new <= registered
    assert new <= set(_IDIOM_TRIGGERS), "every new detector must carry a trigger gate"


def test_backref_regexes_do_not_match_mid_identifier():
    """Dogfood FP (2026-06-11): ``new_path = path + [x]`` matched the
    quadratic-concat regex because the scan started mid-identifier (the
    substring ``path = path + [`` inside ``new_path = …``). All three
    backreference regexes now anchor the captured name."""
    from roam.catalog.python_idioms import (
        _LIST_REASSIGN_CONCAT_IN_LOOP_RE,
        _MANUAL_COUNTER_IN_LOOP_RE,
    )

    # path-building BFS: a NEW list per branch is correct, not quadratic
    safe = "    for n in adj:\n        new_path = path + [n]\n"
    assert not _hits(_LIST_REASSIGN_CONCAT_IN_LOOP_RE, safe)
    # suffix-named dicts must not cross-match via substring containment
    safe2 = "    for x in xs:\n        my_counts[x] = other_counts.get(x, 0) + 1\n"
    assert not _hits(_MANUAL_COUNTER_IN_LOOP_RE, safe2)
    # the genuine patterns still match
    bug = "    for x in xs:\n        acc = acc + [x]\n"
    assert _hits(_LIST_REASSIGN_CONCAT_IN_LOOP_RE, bug)
    bug2 = "    for x in xs:\n        counts[x] = counts.get(x, 0) + 1\n"
    assert _hits(_MANUAL_COUNTER_IN_LOOP_RE, bug2)


def test_loop_idioms_require_trigger_inside_loop_body():
    """Dogfood FP round 2 (2026-06-11): the loop-window regexes also matched
    triggers AFTER the loop (e.g. append-in-loop + ONE sort after = the
    correct idiom). The shared helper now compares trigger-line indentation
    with the loop header; pin it end-to-end through a detector run."""
    import sqlite3

    from roam.catalog.python_idioms import (
        detect_append_then_sort_in_loop,
        detect_manual_counter_in_loop,
        set_idiom_scope,
    )

    # In-memory project: one file with a post-loop sort (SAFE) and one
    # genuine in-loop sort (BUG).
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, language TEXT)")
    conn.execute(
        "CREATE TABLE symbols (id INTEGER PRIMARY KEY, file_id INTEGER, name TEXT,"
        " kind TEXT, line_start INTEGER, line_end INTEGER)"
    )
    code = (
        "def safe(xs):\n"
        "    acc = []\n"
        "    for x in xs:\n"
        "        acc.append(x)\n"
        "    acc.sort()\n"  # post-loop: correct idiom
        "    return acc\n"
        "\n"
        "def bug(xs):\n"
        "    acc = []\n"
        "    for x in xs:\n"
        "        acc.append(x)\n"
        "        acc.sort()\n"  # in-loop: O(n^2 log n)
        "    return acc\n"
    )
    import os
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "mod.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(code)
        conn.execute("INSERT INTO files VALUES (1, ?, ?)", (path, "python"))
        conn.execute("INSERT INTO symbols VALUES (1, 1, ?, ?, 1, 6)", ("safe", "function"))
        conn.execute("INSERT INTO symbols VALUES (2, 1, ?, ?, 8, 13)", ("bug", "function"))
        set_idiom_scope(None)
        findings = detect_append_then_sort_in_loop(conn)
        names = {f["symbol_name"] for f in findings}
        assert "bug" in names, "in-loop sort must still be caught"
        assert "safe" not in names, "post-loop sort must NOT be flagged"
        assert detect_manual_counter_in_loop(conn) == []
