"""Tests for the JS/TS idiom-detector pack (``roam.catalog.js_idioms``).

Mirrors ``tests/test_idiom_precision.py``: regex-level positive AND negative
cases per detector, registry/trigger wiring, and an end-to-end run against an
in-memory index pointing at a real temp ``.js`` file.
"""

from __future__ import annotations

import pytest

from roam.catalog.js_idioms import (
    _CONCAT_REASSIGN_IN_LOOP_RE,
    _DELETE_IN_LOOP_RE,
    _JSON_DEEPCLONE_RE,
    _PUSH_THEN_SORT_IN_LOOP_RE,
    _SHIFT_IN_LOOP_RE,
    _strip_js_strings_and_comments,
)


def _hits(regex, code):
    return list(regex.finditer(_strip_js_strings_and_comments(code)))


@pytest.mark.parametrize(
    ("language", "text", "basis"),
    [
        ("javascript", "const s = 'x:y';\n  s.split(':')[0]", "const_string_literal"),
        ("typescript", r"function head(s: string) { return s.split('\n')[0] }", "string_parameter"),
        ("tsx", 'const head = (s: string) => s.split(" · ")[0]', "string_parameter"),
        ("vue", '<script lang="ts">/* α */ const f = (s: string) => s.split("/")[0]</script>', "string_parameter"),
        ("svelte", '<script>const s = "x"; s.split("::")[0]</script>', "const_string_literal"),
        (
            "typescript",
            "function tokens(): string[] { return ['x:y'] }\n"
            "const rows = tokens();\nfor (const s of rows) console.log(s.split(':')[0])",
            "string_array_return",
        ),
    ],
)
def test_first_field_sites_preserve_source_bytes(language, text, basis):
    import hashlib

    from roam.catalog.js_idioms import first_field_sites

    before = text[: text.index("s.split")]
    literal = text.split("s.split(", 1)[1].split(")", 1)[0].encode()
    assert list(first_field_sites(text, language)) == [
        (
            before.count("\n") + 1,
            len(before.rsplit("\n", 1)[-1].encode()) + 1,
            "s",
            basis,
            hashlib.sha256(literal).hexdigest(),
        )
    ]


@pytest.mark.parametrize(
    "expression",
    [
        "s.split()[0]",
        "s.split('')[0]",
        "s.split('\\\n')[0]",
        "s.split(/:/)[0]",
        "s.split(sep)[0]",
        "s.split(':', 1)[0]",
        "s.split(':')[1]",
        "s.split(':')[0] = 4",
        "delete s.split(':')[0]",
        "s.split(':')[0]++",
        "s.split(':')[i]",
        "s?.split(':')[0]",
        "s.split?.(':')[0]",
        "s.split(':')?.[0]",
        "s['split'](':')[0]",
        "obj.s.split(':')[0]",
        "s = other; s.split(':')[0]",
        "({s} = other); s.split(':')[0]",
        "items.map(s => s.split(':')[0])",
        "{ const s = tokenizer; s.split(':')[0] }",
        "const example = \"s.split(':')[0]\"",
    ],
)
def test_first_field_sites_require_direct_stable_string_access(expression):
    from roam.catalog.js_idioms import first_field_sites

    assert not list(first_field_sites(f"function f(s: string) {{ {expression} }}", "typescript"))


@pytest.mark.parametrize(
    "text",
    [
        "function f(s) { return s.split(':')[0] }",
        "function f(s: Tokenizer) { return s.split(':')[0] }",
        "function f(s: string | Tokenizer) { return s.split(':')[0] }",
        "const s = { split() { return [1] } }; s.split(':')[0]",
        "const rows = load(); for (const s of rows) s.split(':')[0]",
        "function load(): Token[] { return [] } const rows = load(); for (const s of rows) s.split(':')[0]",
        "function load(): string[] { return [] } const rows = load(); rows[0] = obj; for (const s of rows) s.split(':')[0]",
    ],
)
def test_first_field_sites_skip_unknown_or_custom_receivers(text):
    from roam.catalog.js_idioms import first_field_sites

    assert not list(first_field_sites(text, "typescript"))


@pytest.mark.parametrize("body", ["s = custom; s.split(':')[0]", "with (obj) { s.split(':')[0] }"])
def test_first_field_sites_reject_unstable_literal_binding(body):
    from roam.catalog.js_idioms import first_field_sites

    assert not list(first_field_sites(f"const s = 'x:y'; {body}", "javascript"))


def test_first_field_sites_check_only_parseable_inline_scripts():
    from roam.catalog.js_idioms import first_field_sites

    assert not list(first_field_sites("<template>{{ s.split(':')[0] }}</template>", "vue"))
    with pytest.raises(ValueError, match="syntax"):
        list(first_field_sites("const s = 'a'; s.split(':')[0", "javascript"))


# ---- stripping --------------------------------------------------------------


def test_strip_js_strings_and_comments_is_length_preserving():
    code = 'const a = "x.shift()";\n// b.shift() in a comment\nconst c = `multi\nline ${tpl}`;\n/* block\ncomment */\nreal();\n'
    stripped = _strip_js_strings_and_comments(code)
    assert len(stripped) == len(code)
    assert stripped.count("\n") == code.count("\n")
    assert "shift" not in stripped  # both string + comment content blanked
    assert "tpl" not in stripped  # template literal blanked (multiline)
    assert "comment" not in stripped  # block comment blanked
    assert "real()" in stripped  # real code survives


# ---- per-detector regex positives / negatives -------------------------------


def test_shift_in_loop():
    bug = "  while (q.length) {\n    const item = q.shift();\n  }\n"
    assert _hits(_SHIFT_IN_LOOP_RE, bug)
    # shift OUTSIDE any loop — one-off dequeue is fine
    safe = "  const item = q.shift();\n"
    assert not _hits(_SHIFT_IN_LOOP_RE, safe)
    # shift inside a comment must not fire (stripped)
    safe2 = "  while (q.length) {\n    // q.shift() would be O(n)\n    use(q);\n  }\n"
    assert not _hits(_SHIFT_IN_LOOP_RE, safe2)


def test_concat_reassign_in_loop():
    bug = "  for (const x of xs) {\n    acc = acc.concat([x]);\n  }\n"
    assert _hits(_CONCAT_REASSIGN_IN_LOOP_RE, bug)
    # concat from a DIFFERENT variable — not the self-rebuild idiom
    safe = "  for (const x of xs) {\n    acc = other.concat([x]);\n  }\n"
    assert not _hits(_CONCAT_REASSIGN_IN_LOOP_RE, safe)
    # outside a loop
    safe2 = "  acc = acc.concat([x]);\n"
    assert not _hits(_CONCAT_REASSIGN_IN_LOOP_RE, safe2)
    # mid-identifier scan start must not cross-match (newAcc = acc.concat)
    safe3 = "  for (const x of xs) {\n    newAcc = acc.concat([x]);\n  }\n"
    assert not _hits(_CONCAT_REASSIGN_IN_LOOP_RE, safe3)


def test_push_then_sort_in_loop():
    bug = "  for (const x of xs) {\n    acc.push(x);\n    acc.sort();\n  }\n"
    assert _hits(_PUSH_THEN_SORT_IN_LOOP_RE, bug)
    # sort AFTER the loop (dedented to the header's level) — the CORRECT
    # idiom; the indent guard in the shared scan helper rejects it. At the
    # regex level the window still matches, so assert via the guard logic.
    safe = "  for (const x of xs) {\n    acc.push(x);\n  }\n  acc.sort();\n"
    for m in _PUSH_THEN_SORT_IN_LOOP_RE.finditer(_strip_js_strings_and_comments(safe)):
        text = _strip_js_strings_and_comments(safe)
        header_indent = len(m.group("ind") or "")
        line_start = text.rfind("\n", 0, m.end() - 1) + 1
        trigger_line = text[line_start : m.end()]
        trigger_indent = len(trigger_line) - len(trigger_line.lstrip(" \t"))
        assert trigger_indent <= header_indent, "post-loop sort must be rejected by the indent guard"
    # sorting a DIFFERENT array — not the accumulator-resort idiom
    safe2 = "  for (const x of xs) {\n    acc.push(x);\n    other.sort();\n  }\n"
    assert not _hits(_PUSH_THEN_SORT_IN_LOOP_RE, safe2)


def test_json_deepclone():
    assert _hits(_JSON_DEEPCLONE_RE, "const copy = JSON.parse(JSON.stringify(obj));\n")
    # whitespace/newline between the calls still matches
    assert _hits(_JSON_DEEPCLONE_RE, "const copy = JSON.parse(\n  JSON.stringify(obj)\n);\n")
    # inside a comment — stripped, must not fire
    assert not _hits(_JSON_DEEPCLONE_RE, "// const copy = JSON.parse(JSON.stringify(obj));\n")
    # inside a string — stripped, must not fire
    assert not _hits(_JSON_DEEPCLONE_RE, 'const tip = "JSON.parse(JSON.stringify(x)) is slow";\n')
    # parse alone is fine
    assert not _hits(_JSON_DEEPCLONE_RE, "const v = JSON.parse(raw);\n")


def test_delete_in_loop():
    bug = "  for (const k of keys) {\n    delete obj[k];\n  }\n"
    assert _hits(_DELETE_IN_LOOP_RE, bug)
    bug2 = "  while (busy) {\n    delete cache.entry;\n  }\n"
    assert _hits(_DELETE_IN_LOOP_RE, bug2)
    # delete OUTSIDE a loop — one-off teardown is fine
    safe = "  delete obj[k];\n"
    assert not _hits(_DELETE_IN_LOOP_RE, safe)
    # map.delete(k) is a method call, not the delete operator
    safe2 = "  for (const k of keys) {\n    cache.delete(k);\n  }\n"
    assert not _hits(_DELETE_IN_LOOP_RE, safe2)


# ---- registry + applicability gate -------------------------------------------


def test_js_idioms_are_registered_with_triggers():
    from roam.catalog.js_idioms import JS_IDIOM_DETECTORS, JS_IDIOM_TRIGGERS

    expected = {
        "js-shift-in-loop",
        "js-concat-reassign-in-loop",
        "js-push-then-sort-in-loop",
        "js-json-deepclone",
        "js-delete-in-loop",
    }
    registered = {t for t, _w, _f in JS_IDIOM_DETECTORS}
    assert registered == expected
    assert expected <= set(JS_IDIOM_TRIGGERS), "every JS detector must carry a trigger gate"
    for task_id, _way, fn in JS_IDIOM_DETECTORS:
        assert callable(fn), task_id


def test_applicable_js_idiom_detectors_is_content_driven():
    from roam.catalog.js_idioms import applicable_js_idiom_detectors

    ids = lambda txt: {t for t, _w, _f in applicable_js_idiom_detectors(txt)}
    plain = ids("function f(x) {\n  return x + 1;\n}\n")
    assert plain == set()  # every JS detector has a trigger; none present
    assert "js-shift-in-loop" in ids("q.shift()")
    assert "js-json-deepclone" in ids("JSON.parse(JSON.stringify(x))")
    assert "js-concat-reassign-in-loop" in ids("a = a.concat(b)")
    assert "js-push-then-sort-in-loop" in ids("a.sort()")
    assert "js-delete-in-loop" in ids("delete obj.k")


def test_js_scope_setter_is_named_for_js_and_independent_from_python():
    from roam.catalog import js_idioms, python_idioms

    assert not hasattr(js_idioms, "set_idiom_scope")

    python_idioms.set_idiom_scope(None)
    js_idioms.set_js_idiom_scope(None)
    try:
        js_idioms.set_js_idiom_scope({101})
        assert js_idioms._SCOPE_FILE_IDS == {101}
        assert python_idioms._SCOPE_FILE_IDS is None

        python_idioms.set_idiom_scope({202})
        assert js_idioms._SCOPE_FILE_IDS == {101}
        assert python_idioms._SCOPE_FILE_IDS == {202}
    finally:
        js_idioms.set_js_idiom_scope(None)
        python_idioms.set_idiom_scope(None)


def test_js_pack_is_on_the_runtime_and_cli_surface():
    """The three detectors.py integration sites: runtime generator + surface."""
    from roam.catalog.detectors import _iter_registered_detectors, list_detector_surface
    from roam.languages import JS_FAMILY_LANGUAGES

    runtime_ids = {t for t, _w, _f in _iter_registered_detectors()}
    assert "js-shift-in-loop" in runtime_ids
    assert "js-json-deepclone" in runtime_ids

    js_entries = [e for e in list_detector_surface() if e.get("source") == "js_idioms"]
    assert len(js_entries) == 5
    for e in js_entries:
        assert e["languages"] == JS_FAMILY_LANGUAGES
        assert e["version"]  # detector_version falls back to DEFAULT_VERSION


def test_js_cli_discovery_matches_indexed_languages(project_factory, monkeypatch):
    import json

    from click.testing import CliRunner

    from roam.cli import cli
    from roam.languages import JS_FAMILY_LANGUAGES

    code = "function duplicate(row) {\n  return JSON.parse(\n    JSON.stringify(row));\n}\n"
    project = project_factory(
        {
            "src/example.js": code,
            "src/module.mts": code,
            "src/panel.tsx": code,
            "src/App.vue": f'<script lang="ts">\n{code}</script>\n',
            "src/Page.svelte": f"<script>\n{code}</script>\n",
            "src/Comment.vue": "<!-- JSON.parse(JSON.stringify(row)) --><template>Guide</template>",
            "src/Hint.svelte": "<style>/* helper */</style><!-- JSON.parse(JSON.stringify(row)) -->",
            "src/other.py": "def duplicate(row):\n    return JSON.parse(JSON.stringify(row))\n",
            "src/other.php": "<?php function duplicate() { return 'JSON.parse(JSON.stringify(row))'; }",
        }
    )
    monkeypatch.chdir(project)

    def run(*args):
        result = CliRunner().invoke(cli, ["--budget", "0", "--json", "algo", *args])
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert not data["summary"].get("partial_success")
        return data

    report = run("--task", "js-json-deepclone", "--limit", "0")
    hits = report["findings"]
    assert sorted(hit["language"] for hit in hits) == ["javascript", "svelte", "tsx", "typescript", "vue"]
    assert "review" in report["summary"]["verdict"].lower()
    for hit in hits:
        assert hit["review_only"]
        assert "quadratic" not in hit["reason"]
        assert "structuredClone" in hit["tip"] and "DataCloneError" in hit["tip"]
        assert hit["tip"] in hit["evidence_path"]
        assert "modern equivalent" not in hit["fix"]
    text = CliRunner().invoke(cli, ["algo", "--task", "js-json-deepclone"])
    assert text.exit_code == 0, text.output
    assert "DataCloneError" in text.output and "Fix:" not in text.output
    by_task = {entry["task_id"]: set(entry["languages"]) for entry in run("--list-detectors")["detectors"]}
    (task,) = run("--list-tasks", "--task", "js-json-deepclone")["tasks"]
    assert by_task["js-json-deepclone"] == set(task["languages"]) == set(JS_FAMILY_LANGUAGES)
    assert by_task["serial-await-loop"] == by_task["useeffect-missing-deps"] == set(JS_FAMILY_LANGUAGES)
    assert by_task["async-blocking-sleep"] == {"python"}
    from roam.languages.registry import get_language_for_file, get_supported_languages

    # Detector metadata must join to indexed identifiers. JSX is also a
    # legacy files.language label. The C# grammar spelling is not one.
    indexed = set(get_supported_languages()) | {"jsx"}
    assert get_language_for_file("Program.cs") in by_task["io-in-loop"]
    assert set().union(*by_task.values()) <= indexed


def test_clone_review_reaches_vue_input_without_guessing_from_dot_value(project_factory, monkeypatch):
    import json

    from click.testing import CliRunner

    from roam.cli import cli

    wrapper = "const copy = <T extends object>(value: T) => JSON.parse(JSON.stringify(value)) as T\n"
    sample = (
        "import {ref as box} from 'vue'\n" + wrapper + "function state() {\n"
        "  const stored = box(load()) as Ref<Row>\n"
        "  return {stored, reset: () => {}}\n"
        "}\n"
        "function render() {\n"
        "  const holder = state()\n"
        "  const {stored} = holder\n"
        "  return () => copy(stored.value)\n"
        "}\n"
    )
    direct = (
        '<template>π</template>\n<script setup lang="ts">\n'
        "import {reactive as track} from 'vue'\n" + wrapper + "const row = track({code: 1})\n"
        "const snapshot = copy(row)\n"
        "</script>"
    )
    project = project_factory(
        {
            "state.ts": sample,
            "Panel.vue": direct,
            "plain.js": "import {ref} from 'vue'\nconst copy = x => JSON.parse(JSON.stringify(x))\n"
            "const state = ref(load())\ncopy(state.value)\n",
            "foreign.ts": sample.replace("'vue'", "'./other'"),
            "type.ts": sample.replace("import {ref", "import {type ref"),
            "shadow.ts": sample.replace("render()", "render(copy: Clone)"),
            "helper.ts": sample.replace("state() {", "state(box: Loader) {"),
            "unrelated.ts": sample.replace("copy(stored.value)", "other(stored.value)"),
            "different.ts": sample.replace("stringify(value)", "stringify(config)"),
            "guard.ts": sample.replace(
                "  return {stored,", "  if (missing()) return {stored: fallback}\n  return {stored,"
            ),
            "changed.ts": sample.replace("  const {stored}", "  holder.stored = mock\n  const {stored}"),
            "switched.ts": sample.replace("  const holder = state()", "  state = other\n  const holder = state()"),
            "duplicate.ts": sample.replace("  return {stored,", "  return {stored, ['stored']: fallback,"),
            "sameStatement.ts": sample.replace("  const {stored}", "  const swap = (holder.stored = mock), {stored}"),
            "async.ts": sample.replace("function state()", "async function state()"),
            "unrelatedValue.ts": sample.replace("copy(stored.value)", "copy(stored)"),
            "unknown.ts": sample.replace(
                "render() {\n  const holder = state()", "render(holder: ReturnType<typeof state>) {"
            ),
            "local.ts": sample.replace("() => copy(stored.value)", "(stored: Input) => copy(stored.value)"),
            "lookalike.ts": sample.replace("import {ref", "import {shallowRef"),
            "custom.ts": "import JSON from './custom'\n" + sample,
        }
    )
    monkeypatch.chdir(project)
    args = ["algo", "--task", "js-json-deepclone", "--limit", "0"]
    result = CliRunner().invoke(cli, ["--budget", "0", "--json", *args])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert not report["summary"].get("partial_success")
    hits = {hit["location"]: hit for hit in report["findings"]}
    assert len(hits) == 20
    observed = {
        loc: hit["evidence"]["vue_copy_input"] for loc, hit in hits.items() if "vue_copy_input" in hit["evidence"]
    }
    assert set(observed) == {"state.ts:2", "Panel.vue:4", "plain.js:2"}
    assert observed["state.ts:2"] == {
        "wrapper": "copy",
        "argument": "stored.value",
        "call_line": 10,
        "factory": "state",
        "api": "ref",
        "origin_line": 4,
    }
    assert observed["Panel.vue:4"] == {
        "wrapper": "copy",
        "argument": "row",
        "call_line": 6,
        "api": "reactive",
        "origin_line": 5,
    }
    assert observed["plain.js:2"]["call_line"] == 4
    for loc, site in observed.items():
        assert hits[loc]["review_only"]
        assert hits[loc]["tip"] in hits[loc]["evidence_path"]
        assert f"copy({site['argument']})" in hits[loc]["tip"]
    text = CliRunner().invoke(cli, args)
    assert text.exit_code == 0, text.output
    assert "copy(stored.value) at line 10" in text.output
    assert "copy(row) at line 6" in text.output


def test_js_runtime_gates_expensive_work_per_file(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    from roam.catalog import js_idioms as js
    from roam.languages import JS_FAMILY_LANGUAGES

    counts = {"strip": 0, "symbols": 0}
    strip = js._strip_js_strings_and_comments
    symbols = js._line_to_symbol

    def count_strip(text):
        counts["strip"] += 1
        return strip(text)

    def count_symbols(conn, file_id):
        counts["symbols"] += 1
        return symbols(conn, file_id)

    monkeypatch.setattr(js, "_strip_js_strings_and_comments", count_strip)
    monkeypatch.setattr(js, "_line_to_symbol", count_symbols)
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, language TEXT)")
        conn.execute(
            "CREATE TABLE symbols (id INTEGER, file_id INTEGER, name TEXT, line_start INTEGER, line_end INTEGER)"
        )
        for i, lang in enumerate(JS_FAMILY_LANGUAGES, 1):
            path = tmp_path / f"source-{i}"
            path.write_text("function f() { return 1 }\n")
            conn.execute("INSERT INTO files VALUES (?, ?, ?)", (i, str(path), lang))
        path = tmp_path / "source.js"
        path.write_text(
            "function f(x) {\n  // arr.shift()\n  return JSON.parse(/* comment */\n    JSON.stringify(x))\n}\n"
        )
        conn.execute("INSERT INTO files VALUES (100, ?, 'javascript')", (str(path),))
        conn.execute("INSERT INTO symbols VALUES (1, 100, 'f', 1, 5)")
        hits = [hit for _, _, detect in js.JS_IDIOM_DETECTORS for hit in detect(conn)]
        assert [(hit["task_id"], hit["location"]) for hit in hits] == [("js-json-deepclone", f"{path}:3")]
        assert counts == {"strip": 2, "symbols": 1}


# ---- end-to-end against a real temp .js file ---------------------------------


_JS_FIXTURE = """\
function bugShift(q) {
  while (q.length) {
    const item = q.shift();
    use(item);
  }
}

function safeShift(q) {
  const first = q.shift();
  return first;
}

function bugConcat(xs) {
  let acc = [];
  for (const x of xs) {
    acc = acc.concat([x]);
  }
  return acc;
}

function safeConcat(xs, other) {
  let acc = [];
  for (const x of xs) {
    acc = other.concat([x]);
  }
  return acc;
}

function bugPushSort(xs) {
  const acc = [];
  for (const x of xs) {
    acc.push(x);
    acc.sort();
  }
  return acc;
}

function safePushSort(xs) {
  const acc = [];
  for (const x of xs) {
    acc.push(x);
  }
  acc.sort();
  return acc;
}

function bugClone(obj) {
  return JSON.parse(JSON.stringify(obj));
}

function safeClone(obj) {
  // JSON.parse(JSON.stringify(obj)) would drop functions
  return structuredClone(obj);
}

function bugDelete(obj, keys) {
  for (const k of keys) {
    delete obj[k];
  }
}

function safeDelete(obj, k) {
  delete obj[k];
}
"""

# (name, line_start, line_end) — 1-based, matching the fixture above.
_FIXTURE_SYMBOLS = [
    ("bugShift", 1, 6),
    ("safeShift", 8, 11),
    ("bugConcat", 13, 19),
    ("safeConcat", 21, 27),
    ("bugPushSort", 29, 36),
    ("safePushSort", 38, 45),
    ("bugClone", 47, 49),
    ("safeClone", 51, 54),
    ("bugDelete", 56, 60),
    ("safeDelete", 62, 64),
]


def _e2e_flake_diagnostics(conn, js_path, caught_warnings) -> str:
    """State dump appended to e2e assertion failures so a CI flake
    self-identifies: did the fixture file actually READ (parse), was the
    text the fixture's or something stale, and what was the scope?

    Motivated by the 2026-07 CI flake (``detect_js_shift_in_loop: expected
    {bugShift}, got set()``): the failure output alone could not distinguish
    a wrong-answer bug from a silently-broken setup. Root cause was
    ``_FILE_TEXT_CACHE`` aliasing across recycled connection ids — the
    "STALE TEXT" branch below would have named it from the CI log.
    """
    from roam.catalog import js_idioms
    from roam.catalog.python_idioms import _file_text

    text = _file_text(conn, 1)
    if text is None:
        parsed = "READ FAILED (_file_text -> None; fixture never parsed)"
    elif text == _JS_FIXTURE:
        parsed = f"read OK ({len(text)} chars, matches fixture)"
    else:
        parsed = f"STALE TEXT ({len(text)} chars, does NOT match fixture — cache aliasing?)"
    return (
        f"\n[flake diagnostics] fixture file: {parsed}"
        f" | on disk: exists={js_path.exists()}"
        f" | js scope _SCOPE_FILE_IDS={js_idioms._SCOPE_FILE_IDS!r}"
        f" | warnings during detection={[str(w.message) for w in caught_warnings]!r}"
    )


def test_js_detectors_end_to_end(tmp_path):
    """Each detector finds exactly its bug symbol; safe siblings stay clean."""
    import sqlite3
    import warnings

    from roam.catalog.js_idioms import (
        detect_js_concat_reassign_in_loop,
        detect_js_delete_in_loop,
        detect_js_json_deepclone,
        detect_js_push_then_sort_in_loop,
        detect_js_shift_in_loop,
        set_js_idiom_scope,
    )
    from roam.catalog.python_idioms import _clear_file_text_cache, _file_text

    js_path = tmp_path / "app.js"
    js_path.write_text(_JS_FIXTURE, encoding="utf-8")

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, language TEXT)")
    conn.execute(
        "CREATE TABLE symbols (id INTEGER PRIMARY KEY, file_id INTEGER, name TEXT,"
        " kind TEXT, line_start INTEGER, line_end INTEGER)"
    )
    conn.execute("INSERT INTO files VALUES (1, ?, ?)", (str(js_path), "javascript"))
    for i, (name, start, end) in enumerate(_FIXTURE_SYMBOLS, start=1):
        conn.execute("INSERT INTO symbols VALUES (?, 1, ?, 'function', ?, ?)", (i, name, start, end))

    set_js_idiom_scope(None)  # reset any leaked scope from another test
    _clear_file_text_cache()  # hermetic: no other test's cached text can serve this conn
    try:
        # Preflight: the fixture must actually read back before any detector
        # runs, so a setup/read failure fails HERE with its own name instead
        # of masquerading as "detector found nothing" (the got-set() flake).
        preflight = _file_text(conn, 1)
        assert preflight == _JS_FIXTURE, "e2e precondition failed: fixture did not read back — " + (
            "_file_text returned None (read FAILED)"
            if preflight is None
            else f"got {len(preflight)} unexpected chars (stale/aliased text?)"
        )

        cases = [
            (detect_js_shift_in_loop, "bugShift"),
            (detect_js_concat_reassign_in_loop, "bugConcat"),
            (detect_js_push_then_sort_in_loop, "bugPushSort"),
            (detect_js_json_deepclone, "bugClone"),
            (detect_js_delete_in_loop, "bugDelete"),
        ]
        for detect_fn, expected in cases:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                findings = detect_fn(conn)
            names = {f["symbol_name"] for f in findings}
            assert names == {expected}, (
                f"{detect_fn.__name__}: expected {{{expected!r}}}, got {names}"
                + _e2e_flake_diagnostics(conn, js_path, caught)
            )

        # scope narrowing: an empty scope yields no findings; reset restores
        set_js_idiom_scope(set())
        try:
            assert detect_js_shift_in_loop(conn) == []
        finally:
            set_js_idiom_scope(None)
        assert {f["symbol_name"] for f in detect_js_shift_in_loop(conn)} == {"bugShift"}
    finally:
        set_js_idiom_scope(None)  # never leak scope into a later test, even on failure
        conn.close()


def test_js_detectors_warn_loudly_when_an_indexed_file_cannot_be_read(tmp_path):
    """Loud-fallback ratchet: an indexed JS file whose source can't be READ
    must emit a RuntimeWarning instead of silently contributing zero findings
    (a read failure masquerading as "no findings" is exactly the got-set()
    flake shape). Return type stays a plain (empty) findings list."""
    import sqlite3

    from roam.catalog.js_idioms import detect_js_shift_in_loop, set_js_idiom_scope

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, language TEXT)")
    conn.execute(
        "CREATE TABLE symbols (id INTEGER PRIMARY KEY, file_id INTEGER, name TEXT,"
        " kind TEXT, line_start INTEGER, line_end INTEGER)"
    )
    conn.execute("INSERT INTO files VALUES (1, ?, 'javascript')", (str(tmp_path / "does-not-exist.js"),))
    set_js_idiom_scope(None)
    try:
        with pytest.warns(RuntimeWarning, match="could not be read"):
            findings = detect_js_shift_in_loop(conn)
        assert findings == []
    finally:
        set_js_idiom_scope(None)
        conn.close()


def test_file_text_cache_survives_recycled_connection_ids(tmp_path):
    """Regression for the 2026-07 CI flake: ``_FILE_TEXT_CACHE`` was keyed by
    ``(id(conn), file_id)``; CPython recycles a dead connection's address, so
    a NEW connection whose ``id()`` collided with a dead one was silently
    served the DEAD connection's cached text — the JS e2e test then scanned a
    python-idiom test's PYTHON source and found nothing (``got set()``).
    Force the id collision and pin that the fresh connection reads ITS OWN
    file."""
    import gc
    import sqlite3

    from roam.catalog.python_idioms import _file_text

    py_path = tmp_path / "a.py"
    py_path.write_text("PYTHON_TEXT = 1\n", encoding="utf-8")
    js_path = tmp_path / "b.js"
    js_path.write_text("const JS_TEXT = 1;\n", encoding="utf-8")

    def _mk(path, language):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, language TEXT)")
        conn.execute("INSERT INTO files VALUES (1, ?, ?)", (str(path), language))
        return conn

    conn_a = _mk(py_path, "python")
    assert _file_text(conn_a, 1) == "PYTHON_TEXT = 1\n"  # populates the cache
    dead_id = id(conn_a)
    conn_a.close()
    del conn_a
    gc.collect()

    held = []
    conn_b = None
    try:
        for _ in range(2000):
            candidate = _mk(js_path, "javascript")
            if id(candidate) == dead_id:
                conn_b = candidate  # landed on the recycled address
                break
            held.append(candidate)  # hold the ref so the allocator moves on
        if conn_b is None:
            pytest.skip("allocator never recycled the connection id (cannot exercise the alias)")
        assert _file_text(conn_b, 1) == "const JS_TEXT = 1;\n", (
            "recycled conn id was served another connection's stale cached text"
        )
    finally:
        for c in held:
            c.close()
        if conn_b is not None:
            conn_b.close()


def test_js_files_covers_the_language_variants(tmp_path):
    """``_js_files`` must include javascript/jsx/typescript/tsx AND vue/svelte
    rows (SFCs included after the 2026-06-11 Vue3 dogfood)."""
    import sqlite3

    from roam.catalog.js_idioms import _js_files, set_js_idiom_scope

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, language TEXT)")
    rows = [
        (1, "a.js", "javascript"),
        (2, "b.jsx", "jsx"),
        (3, "c.ts", "typescript"),
        (4, "d.tsx", "tsx"),
        (5, "e.py", "python"),
        (6, "f.css", "css"),
        (7, "g.vue", "vue"),
        (8, "h.svelte", "svelte"),
    ]
    conn.executemany("INSERT INTO files VALUES (?, ?, ?)", rows)
    set_js_idiom_scope(None)
    ids = {fid for fid, _p in _js_files(conn)}
    assert ids == {1, 2, 3, 4, 7, 8}
