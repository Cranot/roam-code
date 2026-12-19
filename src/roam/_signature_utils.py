"""Shared signature-string parsing helpers.

A leaf module (no roam-internal imports) hosting helpers that parse
``def foo(a, b=1, *args)``-style signature strings stored on
``symbols.signature``. Multiple analysis layers (taint, dataflow rules,
…) need the same depth-tracking parse, and divergent copies have caused
cross-layer metric drift in the past — see CLAUDE.md "Cross-command
metric divergence" + the `_parse_param_names` clone cluster on
roam-code itself (sim=0.984, taint.py + rules/dataflow.py).

Kept as a top-level module (`roam._signature_utils`) rather than under
`roam.analysis` or `roam.rules` so neither package owns the dependency
direction.
"""

from __future__ import annotations

# Parameter names that are NEVER user-meaningful — instance/class
# receivers (``self``/``cls``/``this``) and the conventional ignored
# placeholder ``_``. Callers that want a wider ignore set should filter
# the returned list themselves rather than mutating this constant.
_IGNORED_PARAM_NAMES = frozenset({"_", "self", "cls", "this"})

# Bare separators that sit in the parameter list without naming a
# parameter: ``*`` (keyword-only marker) and ``/`` (positional-only
# marker). Neither may leak through as a phantom parameter name —
# downstream layers report every returned name as a real parameter
# (unused-param / dead-param-chain findings), so a leaked ``/`` becomes
# a false finding against a parameter that does not exist.
_SEPARATOR_TOKENS = frozenset({"*", "/"})

_QUOTE_CHARS = frozenset({"'", '"', "`"})


def _quote_at(text: str, i: int) -> str | None:
    """Return the string delimiter starting at ``text[i]``, if any.

    Recognises single/double/backtick quotes plus Python triple quotes,
    so commas and brackets inside a default value such as ``"a,b"`` or
    ``")"`` are never mistaken for parameter-list structure.
    """
    ch = text[i]
    if ch not in _QUOTE_CHARS:
        return None
    if ch in "'\"" and text.startswith(ch * 3, i):
        return ch * 3
    if ch == "'" and _is_rust_lifetime(text, i):
        return None
    return ch


def _is_rust_lifetime(text: str, i: int) -> bool:
    """True when the apostrophe at ``text[i]`` opens a Rust lifetime.

    ``&'a str`` / ``Foo<'static, T>``: the apostrophe follows a reference
    or generic opening and a bare identifier with no closing quote.
    Treating it as a string start hid every parameter after it
    (``fn f(label: &'a str, count: usize)`` lost ``count``). A closing
    quote right after the identifier (``'a'``, ``','``) is a character
    literal, and a quote after ``=`` is a string default; both stay
    string-aware.
    """
    j = i - 1
    while j >= 0 and text[j].isspace():
        j -= 1
    if j < 0 or text[j] not in "&<":
        return False
    k = i + 1
    if k >= len(text) or not (text[k].isalpha() or text[k] == "_"):
        return False
    while k < len(text) and (text[k].isalnum() or text[k] == "_"):
        k += 1
    return k >= len(text) or text[k] != "'"


def _extract_param_list(signature: str) -> str | None:
    """Return the text inside the first parenthesised group, or ``None``.

    The closing paren is found by depth-tracking (string-aware), not by
    stopping at the first ``)``: a default such as ``opts=(1, 2)`` or
    ``cb=make(1, 2)`` contains its own closing paren, and truncating
    there silently dropped every parameter after it.
    """
    start = signature.find("(")
    if start == -1:
        return None
    depth = 0
    quote: str | None = None
    i = start
    while i < len(signature):
        ch = signature[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if signature.startswith(quote, i):
                i += len(quote)
                quote = None
                continue
            i += 1
            continue
        delimiter = _quote_at(signature, i)
        if delimiter is not None:
            quote = delimiter
            i += len(delimiter)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return signature[start + 1 : i]
        i += 1
    # Unbalanced signature (truncated store): fall back to the remainder
    # rather than discarding parameters that are plainly present.
    return signature[start + 1 :]


def _lambda_header_follows(text: str, i: int) -> bool:
    """True when text after ``lambda`` can start its parameter header.

    A parameter name, ``*args``/``**kwargs``, ``/``, or the colon of a
    parameter-less lambda. A comma or closing paren right after the
    keyword means ``lambda`` was an ordinary identifier (a JavaScript
    parameter name or a default referencing a variable), not a Python
    lambda expression.
    """
    while i < len(text) and text[i].isspace():
        i += 1
    if i >= len(text):
        return False
    ch = text[i]
    return ch.isalpha() or ch in "_*/:"


def _split_top_level_commas(params_str: str) -> list[str]:
    """Split on commas that separate parameters, not commas inside a value.

    Bracket depth (``()[]{}``), generic angle depth (``Map<int, str>``)
    and string literals all shield inner commas. Angle brackets are
    tracked separately and clamped at zero so a comparison or shift in
    a default (``a=1>0``, ``a=x>>1``) cannot drive the depth negative
    and swallow the parameters that follow; ``<<`` / ``<=`` are never
    treated as a generic opening.
    """
    parts: list[str] = []
    current: list[str] = []
    bracket_depth = 0
    angle_depth = 0
    lambda_headers = 0  # lambdas whose parameter list has not hit ``:``
    quote: str | None = None
    prev_nonspace = ""
    prev_token = ""
    i = 0
    while i < len(params_str):
        ch = params_str[i]
        if quote is not None:
            current.append(ch)
            if ch == "\\" and i + 1 < len(params_str):
                current.append(params_str[i + 1])
                i += 2
                continue
            if params_str.startswith(quote, i):
                current.extend(quote[1:])
                i += len(quote)
                prev_nonspace = quote[-1]
                prev_token = ""
                quote = None
                continue
            i += 1
            continue
        delimiter = _quote_at(params_str, i)
        if delimiter is not None:
            quote = delimiter
            current.append(delimiter)
            i += len(delimiter)
            continue
        if (
            bracket_depth == 0
            and angle_depth == 0
            and prev_nonspace in ("=", ":")
            and params_str.startswith("lambda", i)
            and (i == 0 or not (params_str[i - 1].isalnum() or params_str[i - 1] == "_"))
            and (i + 6 >= len(params_str) or not (params_str[i + 6].isalnum() or params_str[i + 6] == "_"))
            and _lambda_header_follows(params_str, i + 6)
        ):
            # Commas in a lambda default's own parameter list
            # (``cb=lambda x, y=1: x + y``) do not separate the outer
            # parameters; they are shielded until the header's colon.
            # The ``=``/``:`` context plus a plausible header start keep a
            # JavaScript parameter merely named ``lambda``
            # (``function f(lambda, payload)``, ``x = lambda``) from
            # opening a header and swallowing the outer comma.
            lambda_headers += 1
        elif ch == ":" and lambda_headers and bracket_depth == 0 and angle_depth == 0:
            lambda_headers -= 1
        if ch in "([{":
            bracket_depth += 1
        elif ch in ")]}":
            bracket_depth = max(0, bracket_depth - 1)
        elif ch == "<":
            following = params_str[i + 1] if i + 1 < len(params_str) else ""
            # A generic opening follows an identifier (``Map<``, ``Foo1<``);
            # a comparison follows a value (``a=1<2``). The trailing token
            # distinguishes them: a pure number is never a generic name.
            identifier_before = any(c.isalpha() or c == "_" for c in prev_token)
            if following not in "<=" and (identifier_before or prev_nonspace in ">]"):
                angle_depth += 1
        elif ch == ">" and angle_depth > 0:
            angle_depth -= 1
        elif ch == "," and bracket_depth == 0 and angle_depth == 0 and lambda_headers == 0:
            parts.append("".join(current).strip())
            current = []
            prev_nonspace = ""
            prev_token = ""
            i += 1
            continue
        current.append(ch)
        if not ch.isspace():
            prev_nonspace = ch
            prev_token = prev_token + ch if (ch.isalnum() or ch == "_") else ""
        i += 1
    if current:
        parts.append("".join(current).strip())
    return parts


def parse_param_names(signature: str | None) -> list[str]:
    """Extract concrete parameter names from a signature string.

    Handles nested generics / default values / ``*args``/``**kwargs``
    markers / type annotations. The parser tracks bracket depth so that
    a parameter like ``cb: Callable[[int, str], None]`` is treated as a
    single comma-separated entry rather than three, and it is
    string-aware so defaults like ``name="a,b"`` or ``opts=(1, 2)``
    neither invent phantom parameters nor hide the real parameters
    that follow them. Bare ``*`` / ``/`` separators are dropped, as
    are the ``...`` rest marker and the ``?`` optional marker
    (``...rest``, ``a?: string``).

    Returns ``[]`` for ``None`` / empty / unparseable signatures.
    """
    if not signature:
        return []
    params_str = _extract_param_list(signature)
    if params_str is None or not params_str.strip():
        return []

    names: list[str] = []
    for part in _split_top_level_commas(params_str):
        token = part.strip()
        if not token or token in _SEPARATOR_TOKENS:
            continue
        while token.startswith("*"):
            token = token[1:].lstrip()
        if token.startswith("..."):
            token = token[3:].lstrip()
        token = token.split(":", 1)[0].split("=", 1)[0].strip().rstrip("?").strip()
        if token and token not in _IGNORED_PARAM_NAMES and token not in _SEPARATOR_TOKENS:
            names.append(token)
    return names
