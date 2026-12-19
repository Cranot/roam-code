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


_LOOP_TASKS = {
    "py-manual-counter",
    "py-quadratic-list-concat",
    "py-sort-in-loop",
    "py-deepcopy-in-loop",
    "py-frame-concat-in-loop",
}


def _loop_hits(body, *, imports="", parameters="xs"):
    from textwrap import indent
    from unittest.mock import patch

    from roam.catalog import python_idioms as idioms

    source = f"{imports}\ndef scan({parameters}):\n{indent(body, '    ')}\n"
    ast.parse(source)  # malformed examples cannot count as negative controls
    with (
        patch.object(idioms, "_loop_sources", return_value=[(1, "scan.py", source)]),
        patch.object(idioms, "_line_to_symbol", return_value=[(1, 2, 1000, "scan")]),
    ):
        return [hit for task, _, fn in idioms.PYTHON_IDIOM_DETECTORS if task in _LOOP_TASKS for hit in fn(None)]


def test_manual_counter_in_loop():
    before = "counts = {}\nfor x in xs:\n    "
    for key in ["x", "x['kind']"]:
        (hit,) = _loop_hits(before + f"counts[{key}] = counts.get({key}, 0) + 1")
        assert hit["task_id"] == "py-manual-counter"
        assert "missing" in hit["fix"]
    assert not _loop_hits("counts = {}\ncounts[x] = counts.get(x, 0) + 1")
    for expression in (
        "other.get(x, 0) + 1",
        "counts.get(other, 0) + 1",
        "counts.get(x, 0) + 10",
        "counts.get(x, 0) + 1.5",
        "counts.get(x, 0) + 1 - fee",
        "counts.get(x, False) + True",
    ):
        assert not _loop_hits(before + f"counts[x] = {expression}"), expression
    assert not _loop_hits(before + "counts[next(it)] = counts.get(next(it), 0) + 1")
    assert not _loop_hits(before + "counts[x['a']] = counts.get(x['b'], 0) + 1")


def test_quadratic_list_concat_in_loop():
    before = "acc = []\nfor x in xs:\n    "
    (hit,) = _loop_hits(before + "acc=acc+[x]")
    assert hit["task_id"] == "py-quadratic-list-concat"
    assert "alias" in hit["fix"]
    assert not _loop_hits(before + "acc = other + [x]")
    assert not _loop_hits("acc = []\nacc = acc + [x]")
    assert not _loop_hits(before + "acc = []\n    acc = acc + [x]")
    assert not _loop_hits("for acc in xs:\n    acc = acc + [x]")
    assert not _loop_hits("acc = matrix()\nfor x in xs:\n    acc = acc + [x]")


def test_append_then_sort_in_loop():
    before = "acc = []\nfor x in xs:\n    acc.append(x)\n"
    for end in ("acc.sort()", "top = sorted(acc)[:3]"):
        (hit,) = _loop_hits(before + "    " + end)
        assert hit["task_id"] == "py-sort-in-loop"
        assert hit["evidence"]["loop"]["append_line"] == 5
    for end in (
        "    ordered = sorted(x.items())",
        "    top = sorted(acc.values())",
        "    acc.clear()\n    acc.sort()",
        "    return sorted(acc)",
        "    def later():\n        acc.sort()",
        "    fn = lambda: sorted(acc)",
        "else:\n    acc.sort()",
        "if acc:\n    acc.sort()",
        "if acc:\n    return {'items': sorted(acc)}",
        "for item in more:\n    acc.sort()",
    ):
        assert not _loop_hits(before + end), end
    fresh = "for x in xs:\n    acc = []\n    acc.append(x)\n    acc.sort()"
    assert not _loop_hits(fresh)
    assert not _loop_hits("for acc in xs:\n    acc.append(x)\n    acc.sort()")
    assert not _loop_hits("acc = []\nfor x in xs:\n    if x:\n        acc.append(x)\n    else:\n        acc.sort()")
    assert not _loop_hits(before + "    top = sorted(acc)", parameters="xs, sorted")


def test_repeated_work_skips_local_overrides_and_reset_collections():
    assert not _loop_hits(
        "def sorted(items): return items\nacc = []\nfor x in xs:\n    acc.append(x)\n    top = sorted(acc)"
    )
    assert not _loop_hits(
        "def deepcopy(x): return x\nfor x in xs:\n    clone = deepcopy(x)", imports="from copy import deepcopy"
    )
    assert not _loop_hits("acc = []\nfor x in xs:\n    acc[:] = []\n    acc = acc + [x]")


def test_loop_idioms_keep_nested_accumulation_and_alias_imports():
    (hit,) = _loop_hits(
        "for group in xs:\n    acc = []\n    for x in group:\n        acc.append(x)\n        acc.sort()"
    )
    assert hit["evidence"]["loop"]["line"] == 5
    (hit,) = _loop_hits("for x in xs:\n    clone = dup(x)", imports="from copy import deepcopy as dup")
    assert hit["task_id"] == "py-deepcopy-in-loop"
    (hit,) = _loop_hits(
        "for x in xs:\n    df = arrays.vstack([df, x])", imports="import numpy as arrays", parameters="xs, df"
    )
    assert hit["evidence"]["loop"]["operation"] == "numpy.vstack"


def test_python_loop_scan_preserves_skips_and_valid_results(monkeypatch):
    from roam.catalog import python_idioms as idioms

    good = "def f(xs):\n    out = []\n    for x in xs:\n        out = out + [x]\n"
    rows = [
        (1, "readable.py", good),
        (2, "unreadable.py", None),
        (3, "bad.py", good + "if (\n"),
        (4, "unbound.py", good),
        (5, "empty.py", ""),
    ]
    monkeypatch.setattr(idioms, "_idiom_file_rows", lambda *a, **k: [(i, f, "digest") for i, f, _ in rows])
    monkeypatch.setattr(idioms, "_project_root_for_conn", lambda conn: "")
    texts = {f: text for _, f, text in rows}
    monkeypatch.setattr(idioms, "_read_source_text", lambda path, expected_hash: texts[path])
    monkeypatch.setattr(idioms, "_line_to_symbol", lambda conn, fid: [(1, 1, 5, "f")] if fid == 1 else [])
    with idioms.file_text_scan() as reports:
        (hit,) = idioms.detect_list_reassign_concat_in_loop(None)
        assert hit["location"] == "readable.py:4"
        assert reports["python_loop_scans"]["py-quadratic-list-concat"] == {
            "files_selected": 5,
            "candidates": 3,
            "files_checked": 3,
            "unreadable": 1,
            "unparsed": 1,
            "unbound_sites": 1,
            "missing_hashes": 0,
            "stale_files": 0,
        }
        rows.clear()
        assert not idioms.detect_manual_counter_in_loop(None)
        assert reports["python_loop_scans"]["py-manual-counter"]["files_selected"] == 0


def test_python_loop_scan_checks_both_stale_hits_and_stale_negatives(project_factory, cli_runner):
    import os

    from tests.conftest import invoke_cli, parse_json_output

    hit = "def build(xs, arr):\n    out = []\n    for x in xs:\n        out = out + [x]\n    return out\n"
    clean = hit.replace("out +", "arr +")
    project = project_factory({"valid.py": hit, "appeared.py": clean, "disappeared.py": hit})
    task = "py-quadratic-list-concat"

    def run(*paths):
        args = ["algo", "--task", task, "--limit", "0"]
        for path in paths:
            args.extend(["--path", path])
        return parse_json_output(invoke_cli(cli_runner, args, cwd=project, json_mode=True), "algo")

    assert sorted(f["location"] for f in run()["findings"]) == ["disappeared.py:4", "valid.py:4"]
    assert not run("valid.py")["summary"]["partial_success"]
    for name in ("appeared.py", "disappeared.py"):
        path = project / name
        stamp = path.stat()
        old, new = (b"arr +", b"out +") if name == "appeared.py" else (b"out +", b"arr +")
        path.write_bytes(path.read_bytes().replace(old, new))
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    mixed = run()
    assert [f["location"] for f in mixed["findings"]] == ["valid.py:4"]
    assert mixed["summary"]["partial_success"]
    report = mixed["summary"]["python_loop_scans"][task]
    assert (report["files_selected"], report["files_checked"], report["stale_files"]) == (3, 1, 2)
    # The scoped detector can be complete even when Git notices the other
    # two edits and the envelope correctly discloses a stale project index.
    scoped = run("valid.py")
    assert [f["location"] for f in scoped["findings"]] == ["valid.py:4"]
    selected = scoped["summary"]["python_loop_scans"][task]
    assert (selected["files_selected"], selected["files_checked"], selected["stale_files"]) == (1, 1, 0)
    assert not scoped.get("warnings_out")
    assert scoped["summary"]["partial_success"] == (scoped["_meta"]["index_state"] == "stale")
    negative = run("disappeared.py")
    assert negative["summary"]["partial_success"] and not negative["findings"]
    assert negative["summary"]["python_loop_scans"][task]["files_checked"] == 0


def test_loop_hash_scope_batches_and_missing_hashes(monkeypatch):
    import sqlite3
    from contextlib import closing

    from roam.catalog import python_idioms as idioms

    ids = set(range(1, 904))
    monkeypatch.setattr(idioms, "_SCOPE_FILE_IDS", ids)
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, language TEXT, hash TEXT)")
        conn.executemany("INSERT INTO files VALUES (?, ?, 'python', NULL)", [(n, f"{n}.py") for n in range(1, 905)])
        queries = []
        conn.set_trace_callback(queries.append)
        with idioms.file_text_scan() as reports:
            assert not idioms.detect_manual_counter_in_loop(conn)
            stats = reports["python_loop_scans"]["py-manual-counter"]
            assert stats["files_selected"] == stats["missing_hashes"] == 903
            assert stats["files_checked"] == 0
            reads = [q for q in queries if "FROM files" in q]
            assert 1 < len(reads) < len(ids) and all("id IN (" in q and "hash" in q for q in reads)


def test_loop_idioms_cli_evidence_with_distant_operations(project_factory, cli_runner):
    from tests.conftest import invoke_cli, parse_json_output

    source = """import copy
import pandas as pd

async def process(xs, df, columns):
    counts = {}
    acc = []
    pieces = []
    async for x in xs:
        # PAD
        counts[x["kind"]] = counts.get(x["kind"], 0) + 1
        pieces = pieces + [x]
        row = copy.deepcopy(x)
        df = pd.concat([df, row])
        acc.append(x)
        # PAD
        acc.sort(key=rank)
    if acc:
        acc.sort()
    return counts, pieces, df, acc
""".replace("PAD", "x" * 520)
    root = project_factory({"process.py": source})
    for cmd in ("algo", "math"):
        result = invoke_cli(cli_runner, [cmd, "--path", "process.py"], cwd=root, json_mode=True)
        data = parse_json_output(result)
        assert not data["summary"]["partial_success"]
        found = [f for f in data["findings"] if f["task_id"] in _LOOP_TASKS]
        assert {f["task_id"] for f in found} == _LOOP_TASKS
        assert sorted(f["location"] for f in found) == [f"process.py:{i}" for i in [10, 11, 12, 13, 16]]
        for finding in found:
            assert finding["review_only"]
            assert finding["evidence"]["loop"]["line"] == 8
            assert finding["evidence"]["loop"]["receiver"]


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
        patch.object(idioms, "_python_sources", return_value=[(1, "app.py", source)]),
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
    loop = "for x in xs:\n    "
    (hit,) = _loop_hits(loop + "y = deepcopy(template)", imports="from copy import deepcopy")
    assert hit["task_id"] == "py-deepcopy-in-loop"
    assert "independent" in hit["fix"]
    assert not _loop_hits("y = deepcopy(template)\nfor x in xs:\n    pass", imports="from copy import deepcopy")
    assert not _loop_hits(loop + "x.deepcopy(template)")
    assert not _loop_hits(loop + "deepcopy(template)", imports="from custom import deepcopy")
    assert not _loop_hits(loop + "copy.deepcopy(x)", imports="import copy", parameters="xs, copy")
    assert not _loop_hits(loop + "pass\nif xs:\n    copy.deepcopy(x)", imports="import copy")


def test_frame_concat_in_loop():
    loop = "for x in xs:\n    "
    for stmt, imports in [
        ("df = pd.concat([df, x])", "import pandas as pd"),
        ("df = np.vstack([df, x])", "import numpy as np"),
        ("df = np.concatenate((df, x), axis=0)", "import numpy as np"),
    ]:
        (hit,) = _loop_hits(loop + stmt, imports=imports, parameters="xs, df")
        assert hit["task_id"] == "py-frame-concat-in-loop"
    for stmt in (
        "df = pd.concat([df, x])",
        loop + "df = pd.concat([x, other])",
        loop + "df = x\n    df = pd.concat([df, part])",
        loop + "result = pd.concat([df, x])",
    ):
        assert not _loop_hits(stmt, imports="import pandas as pd", parameters="xs, df")
    assert not _loop_hits(loop + "df = pd.concat([df, x])", imports="import other as pd", parameters="xs, df")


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


def test_loop_idioms_require_whole_receiver_names():
    source = """path = []
my_counts = {}
for x in xs:
    new_path = path + [x]
    my_counts[x] = other_counts.get(x, 0) + 1
"""
    assert not _loop_hits(source)


def test_loop_idioms_require_trigger_inside_loop_body():
    """Dogfood FP round 2 (2026-06-11): the loop-window regexes also matched
    triggers AFTER the loop (e.g. append-in-loop + ONE sort after = the
    correct idiom). Check both results through the enclosing-symbol lookup and
    detector execution."""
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
    conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, language TEXT, hash TEXT)")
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
        import hashlib
        from pathlib import Path

        digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        conn.execute("INSERT INTO files VALUES (1, ?, ?, ?)", (path, "python", digest))
        conn.execute("INSERT INTO symbols VALUES (1, 1, ?, ?, 1, 6)", ("safe", "function"))
        conn.execute("INSERT INTO symbols VALUES (2, 1, ?, ?, 8, 13)", ("bug", "function"))
        set_idiom_scope(None)
        findings = detect_append_then_sort_in_loop(conn)
        names = {f["symbol_name"] for f in findings}
        assert "bug" in names, "in-loop sort must still be caught"
        assert "safe" not in names, "post-loop sort must NOT be flagged"
        assert detect_manual_counter_in_loop(conn) == []


def test_mask_reuse_ends_with_the_source_scan():
    import weakref

    from roam.catalog import python_idioms as idioms

    class Source(str):
        pass

    def run():
        source = Source("call('value')  # comment")
        with idioms.file_text_scan():
            masked = _strip_strings_and_comments(source)
            with idioms.file_text_scan():
                assert _strip_strings_and_comments(source) == masked
            assert _strip_strings_and_comments(source) is masked
        return weakref.ref(source)

    ref = run()
    import gc

    gc.collect()
    assert ref() is None


def test_statement_loop_scan_retains_owners_and_skips_expression_trees():
    from roam.catalog.python_idioms import _loop_context

    fn = ast.parse("""
def f(rows):
    for row in rows:
        try:
            while ready(row % 3):
                if row:
                    update(row)
            else:
                recover(row)
        except Exception:
            match row:
                case 1:
                    total += row
        finally:
            def nested():
                return "excluded"
""").body[0]
    full = list(_loop_context(fn))
    assert any(isinstance(node, ast.BinOp) and isinstance(owner, ast.While) for node, owner in full)
    short = list(_loop_context(fn, statements_only=True))
    assert all(not isinstance(node, ast.expr) for node, _ in short)
    assert [(n, owner) for n, owner in short if isinstance(n, ast.stmt)] == [
        (n, owner) for n, owner in full if isinstance(n, ast.stmt)
    ]
    assert [(n.lineno, owner.lineno) for n, owner in short if isinstance(n, ast.AugAssign)] == [(13, 3)]


def test_async_bare_names_preserve_boundaries_and_cross_file_collisions(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    from roam.catalog import python_idioms as idioms

    source = tmp_path / "main.py"
    source.write_text(
        "async def perform_an_operation_for_the_client():\n"
        "    fetch()\n"
        "    obj.fetch()\n"
        "    await fetch()\n"
        "    module_fetch()\n"
        "    asyncio.gather(fetch())\n"
        "    collision()\n"
        "    outer(fetch())\n"
        "    π()\n"
        "    # fetch()\n"
        "    fetch (\n"
        "    )\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(idioms, "_SCOPE_FILE_IDS", {1})
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
            CREATE TABLE files(id, path, language);
            CREATE TABLE symbols(id, name, kind, is_async, file_id, line_start, line_end);
            INSERT INTO symbols VALUES (1, 'main', 'function', 1, 1, 1, 12),
                (2, 'fetch', 'function', 1, 2, 1, 2), (3, 'collision', 'function', 1, 2, 3, 4),
                (4, 'collision', 'method', 0, 3, 1, 2), (5, 'π', 'function', 1, 3, 3, 4);
        """)
        conn.execute("INSERT INTO files VALUES (1, ?, 'python')", (str(source),))
        expected = [f"{source}:{line}" for line in (2, 8, 9, 11)]
        assert [f["location"] for f in idioms.detect_async_not_awaited(conn)] == expected
        # A non-word name from a foreign extractor uses escaped literal matching.
        conn.execute("INSERT INTO symbols VALUES (6, '$fetch', 'method', 1, 4, 1, 2)")
        assert [f["location"] for f in idioms.detect_async_not_awaited(conn)] == expected
