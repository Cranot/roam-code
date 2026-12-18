"""JavaScript/TypeScript-specific anti-pattern detectors.

The sibling of ``src/roam/catalog/python_idioms.py`` for the JS/TS family
(javascript / jsx / typescript / tsx / vue / svelte). The universal catalog in
``detectors.py`` covers language-agnostic algorithm patterns; this module
adds JS-canonical performance footguns that would muddy the registry there.

Each detector returns the same finding-dict shape as the Python idiom
detectors (built via :func:`python_idioms._idiom_finding`), so they plug
into the same ``roam algo`` / calibration / display plumbing.

Initial detectors (loop-body performance idioms + one global):

1. **``arr.shift()`` in a loop** — every dequeue shifts the whole array
   (O(n) per dequeue, O(n^2) drain). Use an index pointer or a real queue.
2. **``acc = acc.concat(...)`` in a loop** — rebuilds the array every
   pass (quadratic). ``acc.push(...items)`` mutates in place.
3. **``arr.push(...)`` then ``arr.sort(...)`` in the same loop body** —
   re-sorts the accumulator every pass (O(n^2 log n)).
4. **``JSON.parse(JSON.stringify(x))``** can be an intentional JSON
   snapshot. Check the caller's data contract before changing it.
5. **``delete obj.key`` / ``delete obj[key]`` in a loop** — V8/JSC
   hidden-class deoptimization in hot paths.

Detection model
---------------
Line-anchored regex over string/comment-stripped source text, exactly like
the Python pack. The loop-window prefix (``_JS_LOOP_PREFIX``) matches a
``for``/``while`` header and a bounded body window; the shared scan helper
then applies an **indent guard**: the trigger line must be indented deeper
than the loop header. This is a heuristic that assumes conventionally
formatted JS (body indented under the header) — minified or single-line
code is invisible to it, which is the right trade-off for a precision-first
sweep.

Like the Python sibling's ``append-then-sort`` detector, the
``push-then-sort`` window cannot tell a persistent accumulator from a
collection rebuilt fresh each outer iteration (sorting a per-iteration
array once is legitimate) — hence its MEDIUM confidence.
"""

from __future__ import annotations

import re
import sqlite3
import warnings
from functools import partial

# Language-agnostic plumbing shared with the Python pack: disk-read cache,
# symbol attribution, and the finding-dict constructor.
from roam.catalog.python_idioms import (
    _enclosing_symbol,
    _file_text,
    _idiom_finding,
    _line_to_symbol,
    _separator_digest,
    _set_idiom_scope_value,
)
from roam.languages import JS_FAMILY_LANGUAGES

__all__ = [
    "JS_IDIOM_DETECTORS",
    "JS_IDIOM_TRIGGERS",
    "applicable_js_idiom_detectors",
    "first_field_sites",
    "first_match_lookups",
    "set_js_idiom_scope",
    "detect_js_shift_in_loop",
    "detect_js_concat_reassign_in_loop",
    "detect_js_push_then_sort_in_loop",
    "detect_js_json_deepclone",
    "detect_js_delete_in_loop",
]

# ---------------------------------------------------------------------------
# File selection + call-scoped filter (mirrors python_idioms)
# ---------------------------------------------------------------------------

# Call-scoped file filter — the JS pack keeps its OWN module global (it cannot
# share python_idioms' since that pack's scope is applied independently), but
# the mechanism is identical: ``run_detectors`` applies/resets both setters.
_SCOPE_FILE_IDS: set[int] | None = None

set_js_idiom_scope = partial(_set_idiom_scope_value, globals())


def _js_files(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    """Return ``(file_id, path)`` for every JS/TS-family file in the index
    (or only the files in the active ``_SCOPE_FILE_IDS`` when a scope is set)."""
    placeholders = ",".join("?" for _ in JS_FAMILY_LANGUAGES)
    rows = conn.execute(
        f"SELECT id, path FROM files WHERE language IN ({placeholders})",
        JS_FAMILY_LANGUAGES,
    ).fetchall()
    out = [(int(r[0]), r[1]) for r in rows]
    if _SCOPE_FILE_IDS is not None:
        out = [(fid, p) for fid, p in out if fid in _SCOPE_FILE_IDS]
    return out


def _lookup_path(node) -> tuple[str, ...]:
    """Only plain identifiers and fixed property reads, never calls or dynamic subscripts."""
    parts = []
    while node is not None and node.type == "member_expression":
        prop = node.child_by_field_name("property")
        if prop is None or prop.type != "property_identifier" or node.child_by_field_name("optional_chain"):
            return ()
        parts.append(prop.text.decode())
        node = node.child_by_field_name("object")
    if node is None or node.type != "identifier":
        return ()
    return (node.text.decode(), *reversed(parts))


def _arrow_binding(arrow) -> str | None:
    if arrow.type != "arrow_function" or arrow.has_error or arrow.children[0].type == "async":
        return None
    param = arrow.child_by_field_name("parameter")
    if param is None:
        params = arrow.child_by_field_name("parameters")
        if params is None or len(params.named_children) != 1:
            return None
        param = params.named_children[0]
        if param.type == "required_parameter" and param.child_by_field_name("value") is None:
            param = param.child_by_field_name("pattern")
    return param.text.decode() if param is not None and param.type == "identifier" else None


def _iteration_binding(call):
    """Return the immediate repeating owner and its bound value, stopping at callback boundaries."""
    from roam.index.complexity import _FUNCTION_NODES, _LOOP_NODES

    node = call
    while node.parent is not None:
        owner = node.parent
        if owner.type in _LOOP_NODES:
            if owner.type == "for_in_statement" and node == owner.child_by_field_name("body"):
                op = owner.child_by_field_name("operator")
                binding = owner.child_by_field_name("left")
                if op is not None and op.type == "of" and binding is not None and binding.type == "identifier":
                    return owner, binding.text.decode()
            break
        if owner.type in _FUNCTION_NODES:
            args = owner.parent
            if args is None or args.type != "arguments" or args.named_children != [owner]:
                break
            method = args.parent.child_by_field_name("function")
            prop = method.child_by_field_name("property") if method is not None else None
            if prop is not None and prop.text in {b"map", b"flatMap", b"forEach", b"filter"}:
                return owner, _arrow_binding(owner)
            break
        node = owner
    return None, None


def _match_field(call, key: str) -> str | None:
    args = call.child_by_field_name("arguments")
    if args is None or len(args.named_children) != 1:
        return None
    predicate = args.named_children[0]
    row = _arrow_binding(predicate)
    if not row or row == key:
        return None
    body = predicate.child_by_field_name("body")
    op = body.child_by_field_name("operator") if body is not None else None
    if body is None or body.type != "binary_expression" or op is None or op.type != "===":
        return None
    left = _lookup_path(body.child_by_field_name("left"))
    right = _lookup_path(body.child_by_field_name("right"))
    for field, needle in ((left, right), (right, left)):
        if len(field) == 2 and field[0] == row and needle and needle[0] == key:
            return field[1]
    return None


def _scripts_with_method(text, language, method, label):
    from roam.languages.js_imports import script_regions_with_offsets
    from roam.parser_pack import get_parser

    if language not in JS_FAMILY_LANGUAGES or method not in text:
        return
    source = text.encode("utf-8")
    pattern = re.compile(rb"\b" + method.encode() + rb"\b")
    for script, grammar, row_offset, start, _ in script_regions_with_offsets(source, language):
        if grammar == "external":
            continue
        if grammar == "unsupported":
            raise ValueError("Unsupported component script language")
        if not pattern.search(script):
            continue
        root = get_parser(grammar).parse(script).root_node
        if root.has_error:
            raise ValueError(f"Incomplete {label} script syntax")
        first_column = start - source.rfind(b"\n", 0, start) - 1
        yield script, root, row_offset, first_column, pattern.finditer(script)


def first_match_lookups(text: str, language: str):
    """Yield strict first-match sites per outer key, retaining raw source line and byte column.

    These are source hints. A stable spelling cannot prove an Array receiver,
    rule out aliases or establish that a callback runs more than once.
    """
    from roam.index.complexity import _loop_written_names

    for script, root, row_offset, first_column, tokens in _scripts_with_method(text, language, "find", "first-match"):
        written = {}
        for token in tokens:
            prop = root.descendant_for_byte_range(token.start(), token.end())
            if prop is None or prop.type != "property_identifier" or prop.text != b"find":
                continue
            member = prop.parent
            call = member.parent
            if call is None or call.type != "call_expression" or member != call.child_by_field_name("function"):
                continue
            receiver = _lookup_path(member)
            if len(receiver) < 2:
                continue
            owner, key = _iteration_binding(call)
            if owner is None or not key or receiver[0] == key:
                continue
            field = _match_field(call, key)
            if not field:
                continue
            if owner not in written:
                written[owner] = _loop_written_names(owner, script)
            if receiver[0] in written[owner] or key in written[owner]:
                continue
            row, col = call.start_point
            if row == 0:
                col += first_column
            yield row + row_offset + 1, col + 1, ".".join(receiver[:-1]), field, "undefined"


def _stable_bindings(script):
    """Cache per-binding write checks, including destructuring."""
    from roam.languages.javascript_lang import JavaScriptExtractor

    extractor = JavaScriptExtractor()
    extractor._binding_cache = {}
    checked = {}

    def binding(node):
        name = node.text.decode()
        bound = extractor._lexical_binding(node, name, script)
        if bound is None:
            return None
        decl = bound.declaration
        key = (decl, name)
        if key not in checked:
            owner = decl if decl.type == "for_in_statement" else decl.parent
            while owner is not None and owner.type not in extractor._BINDING_SCOPES:
                owner = owner.parent
            checked[key] = owner is not None and not extractor._writes_to_parameter(owner, decl, name, script)
        return decl if checked[key] else None

    return binding


def _string_basis(receiver, binding, script):
    """Require a literal or explicit TS evidence in the nearest lexical binding."""
    node = receiver.parent
    while node is not None:
        if node.type == "with_statement":
            return None
        node = node.parent
    decl = binding(receiver)
    if decl is None:
        return None
    if _const_decl(decl) and decl.end_byte <= receiver.start_byte:
        value = decl.child_by_field_name("value")
        if decl.child_by_field_name("name").type == "identifier" and value is not None and value.type == "string":
            return "const_string_literal"
    if decl.type == "required_parameter" and decl.child_by_field_name("value") is None:
        annotation = decl.child_by_field_name("type")
        if (
            decl.child_by_field_name("pattern").type == "identifier"
            and annotation is not None
            and re.fullmatch(rb":\s*string", annotation.text)
        ):
            return "string_parameter"
    if (
        decl.type != "for_in_statement"
        or decl.child_by_field_name("kind") is None
        or decl.child_by_field_name("kind").type != "const"
    ):
        return None
    # One hop only: const rows = localFn(); for (const token of rows) ...
    # Skip intervening uses, including aliases and mutation of the returned array.
    rows = decl.child_by_field_name("right")
    if rows.type != "identifier" or decl.child_by_field_name("operator").type != "of":
        return None
    if decl.child_by_field_name("left").type != "identifier" or rows.text == receiver.text:
        return None
    init = binding(rows)
    if not _const_decl(init) or init.end_byte > decl.start_byte:
        return None
    if init.child_by_field_name("name").type != "identifier":
        return None
    uses = re.compile(rb"(?<![\w$])" + re.escape(rows.text) + rb"(?![\w$])")
    if uses.search(script, init.end_byte, decl.start_byte) or uses.search(decl.child_by_field_name("body").text):
        return None
    call = init.child_by_field_name("value")
    fn = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
    if fn is None or fn.type != "identifier" or len(call.children) != 2 or call.children[-1].type != "arguments":
        return None
    factory = binding(fn)
    if factory is None or factory.type != "function_declaration":
        return None
    annotation = factory.child_by_field_name("return_type")
    if (
        factory.children[0].type == "function"
        and annotation is not None
        and re.fullmatch(rb":\s*string\s*\[\s*\]", annotation.text)
    ):
        return "string_array_return"
    return None


def first_field_sites(text: str, language: str):
    """Yield direct string.split(literal)[0] candidates with 1-based line and byte column.

    The final field identifies the literal's exact spelling, including quotes and escapes.
    Type annotations are review evidence. Runtime values and prototype changes remain unchecked.
    """
    for script, root, offset, first_column, tokens in _scripts_with_method(text, language, "split", "first-field"):
        binding = _stable_bindings(script)
        for token in tokens:
            prop = root.descendant_for_byte_range(token.start(), token.end())
            if prop is None or prop.type != "property_identifier" or prop.text != b"split":
                continue
            member = prop.parent
            call = member.parent
            if len(_lookup_path(member)) != 2 or call is None or call.type != "call_expression":
                continue
            if call.child_by_field_name("function") != member or len(call.children) != 2:
                continue
            access = call.parent
            if access.type != "subscript_expression" or access.child_by_field_name("optional_chain"):
                continue
            index = access.child_by_field_name("index")
            if index is None or index.type != "number" or index.text != b"0":
                continue
            target = access
            while target.parent.type == "parenthesized_expression":
                target = target.parent
            parent = target.parent
            if (
                parent.type in ("update_expression", "array_pattern", "pair_pattern")
                or (parent.type == "unary_expression" and parent.children[0].type == "delete")
                or (
                    parent.type in ("assignment_expression", "augmented_assignment_expression", "for_in_statement")
                    and parent.child_by_field_name("left") == target
                )
            ):
                continue
            sep = _sole_arg(call)
            if sep is None or sep.type != "string" or len(sep.text) <= 2 or len(sep.text.decode().splitlines()) != 1:
                continue
            receiver = member.child_by_field_name("object")
            basis = _string_basis(receiver, binding, script)
            if basis:
                row, col = call.start_point
                yield (
                    row + offset + 1,
                    col + (first_column if row == 0 else 0) + 1,
                    receiver.text.decode(),
                    basis,
                    _separator_digest(sep.text),
                )


# ---------------------------------------------------------------------------
# String/comment stripping (length-preserving, like the Python pack)
# ---------------------------------------------------------------------------

# One alternation scanned left-to-right so ``"// not a comment"`` and
# ``// "not a string"`` resolve correctly. Template literals and block
# comments may span newlines; quoted strings and line comments cannot.
# Known heuristic gap: regex literals (``/.../``) are not blanked.
_JS_STRIP_RE = re.compile(
    r"`(?:\\.|[^`\\])*`"  # template literal (multiline; ${...} blanked too)
    r"|\"(?:\\.|[^\"\\\n])*\""  # double-quoted string
    r"|'(?:\\.|[^'\\\n])*'"  # single-quoted string
    r"|/\*[\s\S]*?\*/"  # block comment (multiline)
    r"|//[^\n]*",  # line comment
)


def _strip_js_strings_and_comments(text: str) -> str:
    """Replace JS strings + comments with same-length whitespace so the
    detector regexes don't false-match inside string literals or comments.

    Length-preserving (newlines kept) so ``text.count("\\n", 0, match.start())``
    still yields the original line number."""
    if not text:
        return text

    def _blank(match: re.Match) -> str:
        seg = match.group(0)
        if "\n" in seg:
            return "\n".join(" " * len(part) for part in seg.split("\n"))
        return " " * len(seg)

    return _JS_STRIP_RE.sub(_blank, text)


# ---------------------------------------------------------------------------
# Pattern regexes
# ---------------------------------------------------------------------------

# Loop-window prefix: a for/while header line, then a bounded body window.
# Mirrors python_idioms._LOOP_PREFIX; the C-style header keeps its parens.
# The named ``ind`` group feeds the indent guard in _detect_js_loop_idiom —
# a heuristic that works on conventionally formatted JS.
_JS_LOOP_PREFIX = r"^(?P<ind>[ \t]*)(?:for|while)\s*\([^\n]*\)[^\n]*\n[\s\S]{0,300}?"

# queue.shift() in a loop — O(n) per dequeue → index pointer / real queue
_SHIFT_IN_LOOP_RE = re.compile(
    _JS_LOOP_PREFIX + r"(?<![\w.$])(?P<name>\w+)\.shift\(\)",
    re.MULTILINE,
)
# acc = acc.concat(...) → acc.push(...items)  (quadratic rebuild)
_CONCAT_REASSIGN_IN_LOOP_RE = re.compile(
    _JS_LOOP_PREFIX + r"(?<![\w.$])(?P<name>\w+)\s*=\s*(?P=name)\.concat\(",
    re.MULTILINE,
)
# acc.push(...) ... acc.sort(...) in the SAME loop body (sorting a fresh
# per-iteration array is fine; sorting the accumulator every pass is
# O(n^2 log n) → sort ONCE after the loop)
_PUSH_THEN_SORT_IN_LOOP_RE = re.compile(
    _JS_LOOP_PREFIX + r"(?<![\w.$])(?P<name>\w+)\.push\([^\n]*\)[\s\S]{0,200}?(?<![\w.$])(?P=name)\.sort\(",
    re.MULTILINE,
)
# JSON.parse(JSON.stringify(x)) deep clone — anywhere, not loop-scoped
_JSON_DEEPCLONE_RE = re.compile(r"JSON\.parse\(\s*JSON\.stringify\(")
# delete obj.key / delete obj[key] in a loop — hidden-class deopt
_DELETE_IN_LOOP_RE = re.compile(
    _JS_LOOP_PREFIX + r"(?<![\w.$])delete\s+\w+[\[.]",
    re.MULTILINE,
)


# ---------------------------------------------------------------------------
# Shared loop-window scan (indent guard identical to python_idioms)
# ---------------------------------------------------------------------------


def _read_js_source(conn: sqlite3.Connection, file_id: int, path: str, task_id: str) -> tuple[str, str | None] | None:
    """Read one indexed JS/TS file and its script grammar, or ``None`` when
    there is nothing to scan (empty file, or read failure).

    LOUD on read failure (loud-fallback ratchet, mirrors
    ``graph/spectral.py``'s compute-unavailable RuntimeWarning): a file the
    index says exists but whose source can't be read is a broken sweep
    precondition, not an empty result. Silently skipping it made a read
    failure indistinguishable from "no findings" (the ``got set()`` CI-flake
    shape). The empty return is preserved — callers still just skip the file
    — but the lineage is no longer silent.
    """
    text = _file_text(conn, file_id)
    if text is None:
        warnings.warn(
            f"js idiom sweep: indexed file {path!r} (file_id={file_id}) could not be read; "
            "skipping it — findings for this file are ABSENT, not verified-clean",
            category=RuntimeWarning,
            stacklevel=2,
        )
        return None
    # Stripping only replaces text with whitespace. It cannot introduce
    # any of the required contiguous literals in JS_IDIOM_TRIGGERS.
    if not text or not _has_js_trigger(task_id, text):
        return None
    if path.lower().endswith((".vue", ".svelte")):
        from roam.languages.js_imports import component_script_source

        # A first-line component symbol can own a match in an HTML comment
        # or template. Restrict the regex to the same code as the index.
        try:
            body, grammar = component_script_source(text.encode("utf-8"))
        except ValueError as exc:
            warnings.warn(f"js idiom sweep: skipping {path!r}: {exc}", RuntimeWarning, stacklevel=2)
            return None
        if text.lower().count("<script") != 1:
            grammar = None  # Do not infer shared bindings across component blocks.
        text = body.decode("utf-8")
        if not _has_js_trigger(task_id, text):
            return None
    else:
        from roam.languages import get_language_for_file

        grammar = get_language_for_file(path)
    return text, grammar


def _detect_js_loop_idiom(
    conn: sqlite3.Connection,
    regex: re.Pattern[str],
    *,
    task_id: str,
    detected_way: str,
    reason: str,
    fix: str,
    confidence: str,
) -> list[dict]:
    """Shared scan for the JS loop-body idioms above. The reason/fix strings
    may reference ``{name}`` — replaced with the named capture group (the
    accumulator/collection variable) when the regex has one.

    Indent guard: the trigger must sit INSIDE the loop body — the window
    regex alone also matches code AFTER the loop (e.g. push-in-loop + one
    sort after = the correct idiom). The trigger line's indentation must be
    strictly deeper than the loop header's. Heuristic; assumes
    conventionally formatted JS."""
    findings: list[dict] = []
    for file_id, path in _js_files(conn):
        script = _read_js_source(conn, file_id, path, task_id)
        if not script:
            continue
        text = _strip_js_strings_and_comments(script[0])
        for line_no, sym, name in _guarded_window_hits(text, regex, conn, file_id):
            findings.append(
                _idiom_finding(
                    task_id=task_id,
                    detected_way=detected_way,
                    symbol_id=sym[0],
                    symbol_name=sym[1],
                    file_path=path,
                    line_no=line_no,
                    reason=reason.format(name=name),
                    confidence=confidence,
                    fix=fix.format(name=name),
                )
            )
    return findings


def _guarded_window_hits(text: str, regex: re.Pattern[str], conn: sqlite3.Connection, file_id: int):
    """Yield ``(line_no, enclosing_symbol, name)`` for each regex hit that
    passes the indent guard and resolves to an enclosing symbol."""
    sym_index = None
    for match in regex.finditer(text):
        header_indent = len(match.group("ind") or "")
        line_start = text.rfind("\n", 0, match.end() - 1) + 1
        trigger_line = text[line_start : match.end()]
        trigger_indent = len(trigger_line) - len(trigger_line.lstrip(" \t"))
        if trigger_indent <= header_indent:
            continue
        if sym_index is None:
            sym_index = _line_to_symbol(conn, file_id)
        line_no = text.count("\n", 0, match.end()) + 1
        sym = _enclosing_symbol(line_no, sym_index)
        if sym is None:
            continue
        name = match.group("name") if "name" in regex.groupindex else ""
        yield line_no, sym, name


# ---------------------------------------------------------------------------
# Detectors
# ---------------------------------------------------------------------------


def detect_js_shift_in_loop(conn: sqlite3.Connection) -> list[dict]:
    """``arr.shift()`` inside a loop — every dequeue shifts the whole array
    (O(n) per dequeue, O(n^2) to drain). An index pointer keeps O(1)."""
    return _detect_js_loop_idiom(
        conn,
        _SHIFT_IN_LOOP_RE,
        task_id="js-shift-in-loop",
        detected_way="array-as-queue",
        reason="``{name}.shift()`` in a loop shifts every remaining element (O(n) per dequeue)",
        fix="let i = 0; ... {name}[i++]  // index pointer; or use a real queue/deque structure",
        confidence="high",
    )


def detect_js_concat_reassign_in_loop(conn: sqlite3.Connection) -> list[dict]:
    """``acc = acc.concat(...)`` inside a loop — ``concat`` returns a NEW
    array, so the whole accumulator is copied every pass (quadratic)."""
    return _detect_js_loop_idiom(
        conn,
        _CONCAT_REASSIGN_IN_LOOP_RE,
        task_id="js-concat-reassign-in-loop",
        detected_way="concat-reassign",
        reason="``{name} = {name}.concat(...)`` in a loop copies the whole array every iteration (O(n^2))",
        fix="{name}.push(...items)  // mutates in place at O(1) amortized",
        confidence="high",
    )


def detect_js_push_then_sort_in_loop(conn: sqlite3.Connection) -> list[dict]:
    """``arr.push(...)`` then ``arr.sort(...)`` in the same loop body —
    re-sorts the accumulator every pass (O(n^2 log n)).

    Confidence is MEDIUM, not high: like the Python ``append-then-sort``
    sibling, the regex cannot tell a persistent accumulator from an array
    rebuilt fresh each outer iteration (sorting a per-iteration array once
    is legitimate)."""
    return _detect_js_loop_idiom(
        conn,
        _PUSH_THEN_SORT_IN_LOOP_RE,
        task_id="js-push-then-sort-in-loop",
        detected_way="push-then-sort",
        reason="``{name}`` is pushed to AND re-sorted inside the same loop (O(n^2 log n) if it persists across iterations)",
        fix="push inside the loop; ONE {name}.sort(...) after it",
        confidence="medium",
    )


def _const_decl(node):
    return node is not None and node.type == "variable_declarator" and node.parent.children[0].type == "const"


def _sole_arg(call, path=None):
    if call is None or call.type != "call_expression":
        return None
    if path and _lookup_path(call.child_by_field_name("function")) != path:
        return None
    args = call.child_by_field_name("arguments")
    return args.named_children[0] if args is not None and len(args.named_children) == 1 else None


def _factory_field(decl, field, binding):
    """Follow const holder = create(); const {field} = holder to one shorthand return."""
    pattern = decl.child_by_field_name("name")
    value = decl.child_by_field_name("value")
    if len(decl.parent.named_children) != 1 or any(
        n.type != "shorthand_property_identifier_pattern" for n in pattern.named_children
    ):
        return None
    if value is None or value.type != "identifier":
        return None
    holder = binding(value, value.text)
    if not _const_decl(holder) or holder.parent.next_named_sibling != decl.parent:
        return None
    if holder.child_by_field_name("name").type != "identifier" or len(holder.parent.named_children) != 1:
        return None
    call = holder.child_by_field_name("value")
    if call is None or call.type != "call_expression":
        return None
    name = call.child_by_field_name("function")
    if name is None or name.type != "identifier":
        return None
    factory = binding(name, name.text)
    if factory is None or factory.type != "function_declaration" or factory.children[0].type == "async":
        return None
    body = factory.child_by_field_name("body")
    if not body.named_children:
        return None
    result = body.named_children[-1]
    if result.type != "return_statement" or len(result.named_children) != 1:
        return None
    # Alternative returns inside the factory matter. Returns inside callbacks do not.
    stack = body.named_children[:-1]
    while stack:
        node = stack.pop()
        if node.type == "return_statement":
            return None
        if node.type not in {"function_declaration", "function_expression", "arrow_function", "method_definition"}:
            stack.extend(node.named_children)
    obj = result.named_children[0]
    if obj.type != "object":
        return None
    for item in obj.named_children:
        if item.type == "shorthand_property_identifier":
            continue
        key = item.child_by_field_name("key")
        if key is None or key.type != "property_identifier" or key.text == field:
            return None
    if any(item.type == "shorthand_property_identifier" and item.text == field for item in obj.named_children):
        return binding(obj, field), factory
    return None


def _projection_inputs(body, imports, callee):
    """Eager sites and direct computed dependencies, excluding callbacks and conditional arms."""
    from roam.catalog._shared import walk_named

    work = set()
    helper = None
    links = []
    skip = {
        "arrow_function",
        "function_expression",
        "function_declaration",
        "method_definition",
        "if_statement",
        "ternary_expression",
        "binary_expression",
        "class",
        "class_declaration",
    }
    for node in walk_named(body, skip=skip):
        if node.type == "member_expression":
            parts = _lookup_path(node)
            if len(parts) == 2 and parts[1] == "value":
                links.append(parts[0])
        if node.type == "call_expression":
            fn = node.child_by_field_name("function")
            if fn and fn.type == "identifier":
                local = fn.text.decode()
                if callee and local == callee:
                    work.add(fn.start_point.row + 1)
                elif not callee and node == body and local in imports and imports[local][0] != "vue":
                    # A returned imported call can hide the entire traversal.
                    # Require an actual ref input and disclose unknown cost.
                    args = node.child_by_field_name("arguments")
                    if any(
                        arg.type == "member_expression" and _lookup_path(arg)[1:] == ("value",)
                        for arg in args.named_children
                    ):
                        helper = local
            if not callee and fn and fn.type == "member_expression":
                prop = fn.child_by_field_name("property")
                if prop and prop.text in {b"map", b"filter", b"reduce", b"flatMap", b"sort", b"toSorted"}:
                    work.add(prop.start_point.row + 1)
    # A local declaration can shadow a top-level computed ref.
    locals_ = {
        n.text.decode()
        for n in walk_named(body)
        if n.type == "identifier"
        and n.parent.type == "variable_declarator"
        and n.parent.child_by_field_name("name") == n
    }
    if helper and not work:
        work.add(body.start_point.row + 1)
    else:
        helper = None
    return sorted(work), [link for link in links if link not in locals_], helper


def _visible_bindings(template):
    """Read paired visibility/data props on the same tag. v-show still mounts children."""
    from roam.catalog._shared import walk_named

    def plain(text):
        return text.removeprefix("props.") if re.fullmatch(r"(?:props\.)?[$\w]+", text) else None

    guards = {}
    scopes = {}
    for node in walk_named(template):
        if node.type not in {"start_tag", "self_closing_tag"}:
            continue
        attrs = {}
        for attr in node.named_children:
            if attr.type != "directive_attribute":
                continue
            key, _, raw = attr.text.decode().partition("=")
            attrs[key.strip()] = (raw.strip().strip("\"'").strip(), attr.start_point.row + 1)
        if "v-if" in attrs:
            terms = [plain(t.strip()) for t in attrs["v-if"][0].split("&&")]
            if all(terms):
                guards[node.parent] = set(terms)
        scopes[node.parent] = {
            word
            for k, (v, _) in attrs.items()
            if k.startswith(("v-for", "v-slot", "#"))
            for word in re.findall(r"[$\w]+", v)
        }
        key = next(
            (
                k
                for k in attrs
                if k in {":visible", "v-bind:visible", "v-model:visible", ":open", "v-bind:open", "v-model:open"}
            ),
            None,
        )
        visible, line = attrs.get(key, ("", None))
        gate = plain(visible)
        guarded = False
        shadowed = set()
        parent = node.parent
        while parent:
            guarded |= gate in guards.get(parent, ())
            shadowed.update(scopes.get(parent, ()))
            parent = parent.parent
        for binding, (value, site) in attrs.items():
            if binding != key and binding.startswith((":", "v-bind:")) and re.fullmatch(r"[$\w]+", value):
                if value not in shadowed and gate not in shadowed:
                    yield value, gate, line, site, guarded


def visible_projection_work(root, source, template, callee=None):
    """Trace template props through computed refs. These getters run on demand."""
    from collections import defaultdict

    from roam.catalog._shared import walk_named
    from roam.languages.javascript_lang import JavaScriptExtractor

    imports = JavaScriptExtractor()._module_import_bindings(root, source)
    computed = {local for local, binding in imports.items() if binding == ("vue", "computed")}
    bodies = {}
    for stmt in root.named_children:
        if stmt.type != "lexical_declaration":
            continue
        for decl in stmt.named_children:
            if not _const_decl(decl):
                continue
            name = decl.child_by_field_name("name")
            call = decl.child_by_field_name("value")
            getter = _sole_arg(call)
            if not getter or getter.type != "arrow_function" or name.type != "identifier":
                continue
            if call.child_by_field_name("function").text.decode() not in computed:
                continue
            body = getter.child_by_field_name("body")
            if body is not None:
                bodies[name.text.decode()] = body

    bindings = list(_visible_bindings(template))
    consumers = defaultdict(list)
    for value, gate, _, site, _ in bindings:
        consumers[value].append((site, gate))

    script_reads = defaultdict(set)
    for node in walk_named(root):
        if node.type in {"identifier", "shorthand_property_identifier"} and node.text.decode() in bodies:
            if node.parent.type != "variable_declarator" or node.parent.child_by_field_name("name") != node:
                script_reads[node.text.decode()].add(node.start_point.row + 1)
    projections = {}
    for value, gate, line, site, guarded in bindings:
        if guarded or not gate or value not in bodies:
            continue
        pending = [(value, [value])]
        seen = set()
        while pending:
            name, chain = pending.pop()
            if name in seen or name not in bodies:
                continue
            if len(seen) >= 64:
                raise ValueError("Computed dependency review exceeds 64 refs per binding")
            seen.add(name)
            body = bodies[name]
            if body.type == "statement_block":
                first = next((x for x in body.named_children if x.type != "comment"), None)
                if first and first.type == "if_statement":
                    cond = first.child_by_field_name("condition")
                    branch = first.child_by_field_name("consequence")
                    if branch.type == "statement_block":
                        branch = next((c for c in branch.named_children if c.type != "comment"), None)
                    if (
                        branch
                        and branch.type == "return_statement"
                        and re.fullmatch(rb"return\s*(?:\[\s*\]|null|undefined)?\s*;?", branch.text)
                    ):
                        terms = [t.strip() for t in cond.text.decode()[1:-1].split("||")]
                        if any(re.fullmatch(rf"!\s*(?:props\.)?{re.escape(gate)}(?:\.value)?", t) for t in terms):
                            continue
            if name not in projections:
                projections[name] = _projection_inputs(body, imports, callee)
            work, deps, helper = projections[name]
            pending.extend((dep, [*chain, dep]) for dep in deps if dep in bodies and dep not in seen)
            if not work:
                continue
            uses = {row for row, flag in consumers[value] if flag}
            other = {row for ref in chain for row, flag in consumers[ref] if ref != value or not flag}
            yield {
                "kind": "visible_prop",
                "value": value,
                "basis": "requested_call" if callee else "imported_projection" if helper else "computed_collection",
                "helper": helper or callee,
                "chain": chain,
                "work_lines": work,
                "gate_line": line,
                "binding_line": site,
                "consumer_lines": sorted(uses),
                "other_binding_lines": sorted(other),
                "visibility_count": len({flag for _, flag in consumers[value] if flag}),
                "script_lines": sorted({row for ref in chain for row in script_reads[ref]}),
                "check": ("Inspect helper cost and effects first. " if helper or callee else "")
                + "Check mounting, cached inputs and every consumer. Compare hidden reads, first open and reopen.",
            }


def _vue_copy_inputs(text, grammar):
    """Return one observed caller per direct, single-parameter JSON copy wrapper.

    No inferred runtime types. Track only a named Vue import, immutable
    declarations and at most one explicit same-file factory result.
    """
    from roam.languages.javascript_lang import JavaScriptExtractor
    from roam.languages.js_module_use import _has_type_modifier, _import_bindings, _named
    from roam.parser_pack import DownloadError, LanguageNotFoundError, get_parser

    if grammar not in {"javascript", "typescript", "tsx"} or "vue" not in text:
        return {}
    source = text.encode("utf-8")
    try:
        root = get_parser(grammar).parse(source).root_node
    except (DownloadError, LanguageNotFoundError, LookupError, RuntimeError, ValueError) as exc:
        warnings.warn(f"Vue copy input inspection unavailable: {exc}", RuntimeWarning, stacklevel=2)
        return {}
    if root.has_error:
        return {}
    extractor = JavaScriptExtractor()
    extractor._binding_cache = {}
    imports = extractor._module_import_bindings(root, source)
    if "JSON" in imports:
        return {}
    names = {}
    for stmt in root.named_children:
        if stmt.type != "import_statement" or _has_type_modifier(stmt):
            continue
        clause = _named(stmt, "import_clause")
        for local in _import_bindings(clause) if clause is not None else ():
            module, exported = imports.get(local.decode(), (None, None))
            if module == "vue" and exported in {"ref", "reactive"}:
                names[local] = exported
    if not names:
        return {}

    def binding(node, name):
        found = extractor._lexical_binding(node, name.decode(), source)
        return found.declaration if found else None

    hits = {}
    stack = [root]
    while stack:
        call = stack.pop()
        stack.extend(reversed(call.named_children))
        if call.type != "call_expression":
            continue
        arg = _lookup_path(_sole_arg(call))
        if not arg or (len(arg) != 1 and arg[1:] != ("value",)):
            continue
        fn = call.child_by_field_name("function")
        if fn is None or fn.type != "identifier":
            continue
        wrapper = binding(fn, fn.text)
        if not _const_decl(wrapper) or wrapper.child_by_field_name("name").type != "identifier":
            continue
        arrow = wrapper.child_by_field_name("value")
        param = _arrow_binding(arrow) if arrow is not None else None
        if not param:
            continue
        body = arrow.child_by_field_name("body")
        if body.type == "as_expression":
            body = body.named_children[0]
        copied = _sole_arg(_sole_arg(body, ("JSON", "parse")), ("JSON", "stringify"))
        if _lookup_path(copied) != (param,) or binding(body, b"JSON") or body.start_byte in hits:
            continue
        field = arg[0].encode()
        decl = binding(call, field)
        if not _const_decl(decl):
            continue
        factory = None
        if decl.child_by_field_name("name").type == "object_pattern":
            resolved = _factory_field(decl, field, binding)
            if resolved is None:
                continue
            decl, producer = resolved
            factory = producer.child_by_field_name("name").text.decode()
            if extractor._writes_to_parameter(root, producer, factory, source):
                continue
        if not _const_decl(decl) or decl.child_by_field_name("name").type != "identifier":
            continue
        init = decl.child_by_field_name("value")
        if init is not None and init.type == "as_expression":
            init = init.named_children[0]
        if init is None or init.type != "call_expression":
            continue
        callee = init.child_by_field_name("function")
        if callee is None or callee.type != "identifier" or callee.text not in names or binding(callee, callee.text):
            continue
        api = names[callee.text]
        if (api == "ref") != (len(arg) == 2):
            continue
        hits[body.start_byte] = {
            "wrapper": fn.text.decode(),
            "call_line": call.start_point[0] + 1,
            "argument": ".".join(arg),
            "api": api,
            "origin_line": callee.start_point[0] + 1,
            **({"factory": factory} if factory else {}),
        }
    return hits


def detect_js_json_deepclone(conn: sqlite3.Connection) -> list[dict]:
    """Review JSON round trips. Syntax cannot distinguish serialization from a copy."""
    from roam.catalog.versions import detector_version

    findings: list[dict] = []
    for file_id, path in _js_files(conn):
        script = _read_js_source(conn, file_id, path, "js-json-deepclone")
        if not script:
            continue
        raw, grammar = script
        text = _strip_js_strings_and_comments(raw)
        sym_index = None
        for match in _JSON_DEEPCLONE_RE.finditer(text):
            if sym_index is None:
                sym_index = _line_to_symbol(conn, file_id)
                # Only a direct expression-bodied arrow can supply a wrapper.
                # Avoid parsing large components for ordinary inline copies.
                inputs = _vue_copy_inputs(raw, grammar) if re.search(r"=>\s*JSON\.parse\(", text) else {}
            line_no = text.count("\n", 0, match.start()) + 1
            sym = _enclosing_symbol(line_no, sym_index)
            if sym is None:
                continue
            finding = _idiom_finding(
                task_id="js-json-deepclone",
                detected_way="json-roundtrip-clone",
                symbol_id=sym[0],
                symbol_name=sym[1],
                file_path=path,
                line_no=line_no,
                reason="JSON.parse(JSON.stringify(x)) serializes and reparses data. The JSON shape may be intentional.",
                confidence="medium",
                fix="Compare Dates, missing keys and shared references. Measure the total bytes copied.",
            )
            finding.update(
                review_only=True,
                detector_version=detector_version("js-json-deepclone"),
                tip=(
                    "Keep JSON semantics when required. Test structuredClone on real inputs first. "
                    "Proxies, including nested Vue reactive values, can raise DataCloneError."
                ),
            )
            if inputs and (site := inputs.get(len(raw[: match.start()].encode("utf-8")))):
                finding["evidence"] = {"vue_copy_input": site}
                finding["tip"] += (
                    f" Inspect {site['wrapper']}({site['argument']}) at line {site['call_line']}."
                    f" Check the value from Vue {site['api']} at line {site['origin_line']} for a proxy."
                )
            findings.append(finding)
    return findings


def detect_js_delete_in_loop(conn: sqlite3.Connection) -> list[dict]:
    """``delete obj.key`` / ``delete obj[key]`` inside a loop — forces the
    engine to abandon the object's hidden class (V8 shape deopt), turning
    fast property access into dictionary-mode lookups in a hot path."""
    return _detect_js_loop_idiom(
        conn,
        _DELETE_IN_LOOP_RE,
        task_id="js-delete-in-loop",
        detected_way="delete-in-hot-path",
        reason="``delete`` on an object property inside a loop triggers hidden-class deoptimization in the hot path",
        fix="set the value to undefined, or use a Map (map.delete(k) is shape-stable)",
        confidence="medium",
    )


# ---------------------------------------------------------------------------
# Registry + applicability gate (mirrors python_idioms)
# ---------------------------------------------------------------------------

# Same (task_id, way_id, detect_fn) shape as PYTHON_IDIOM_DETECTORS so
# registration in detectors.py is one import line.
JS_IDIOM_DETECTORS = [
    ("js-shift-in-loop", "array-as-queue", detect_js_shift_in_loop),
    ("js-concat-reassign-in-loop", "concat-reassign", detect_js_concat_reassign_in_loop),
    ("js-push-then-sort-in-loop", "push-then-sort", detect_js_push_then_sort_in_loop),
    ("js-json-deepclone", "json-roundtrip-clone", detect_js_json_deepclone),
    ("js-delete-in-loop", "delete-in-hot-path", detect_js_delete_in_loop),
]

# Cheap applicability gate: a detector whose trigger token can't appear in
# the changed text CANNOT produce a finding, so don't even run it. A
# detector with NO entry here would be always-applicable; every JS detector
# currently carries a trigger.
JS_IDIOM_TRIGGERS: dict[str, tuple[str, ...]] = {
    "js-shift-in-loop": (".shift(",),
    "js-concat-reassign-in-loop": (".concat(",),
    "js-push-then-sort-in-loop": (".sort(",),
    "js-json-deepclone": ("JSON.parse",),
    "js-delete-in-loop": ("delete",),
}


def _has_js_trigger(task_id: str, text: str) -> bool:
    triggers = JS_IDIOM_TRIGGERS.get(task_id)
    return not triggers or any(token in text for token in triggers)


def applicable_js_idiom_detectors(scanned_text: str):
    """Yield ``(task_id, way, fn)`` for the JS detectors that COULD fire on
    ``scanned_text`` — i.e. those whose trigger token is present, plus every
    detector that declares no trigger. Lets a caller skip detectors that
    can't possibly apply to the change."""
    for task_id, way, fn in JS_IDIOM_DETECTORS:
        if _has_js_trigger(task_id, scanned_text):
            yield task_id, way, fn
