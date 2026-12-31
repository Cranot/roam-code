"""Shared ``**``-aware glob matcher.

A leaf module (no roam-internal imports) hosting the glob-with-``**``
matcher that ``roam.rules.engine`` and ``roam.policy.graph_clauses``
both need. Kept top-level so neither package owns the dependency
direction — the ``policy → rules.engine`` cycle hedge previously
documented at ``policy/graph_clauses.py:_matches_glob`` was real (real
import edge: ``rules/engine.py`` lazily imports ``policy.graph_clauses``)
but the duplication was nevertheless cargo-culted across other call
sites (clone cluster sim=0.852 on roam-code itself, W856 detector).
This module breaks the symmetry: both packages depend on a leaf, not on
each other.

Semantics (two branches, split on whether the pattern contains ``**``):
- With ``**``: ``**`` matches zero or more directory components
  (including across ``/`` boundaries); ``*`` matches within a single
  path segment (no ``/``); ``?`` matches a single non-``/`` character.
- Without ``**``: the pattern is delegated to ``fnmatch.fnmatch``,
  where ``*`` and ``?`` DO cross ``/`` boundaries (``*.py`` matches
  ``a/b/c.py``). This looser fallback is deliberate and pinned by
  ``tests/test_glob_match.py``.
- Backslashes in both file path and pattern are normalised to forward
  slashes before matching, so Windows-style paths pass through cleanly.
- Empty pattern returns ``False`` — callers that want "no pattern means
  match everything" should test for the empty case themselves.

``{a,b,c}`` brace alternation (shipped 2026-07-27, same defect class as the
``**`` scope hole above, one metacharacter over): expanded as a pure
textual preprocessing step, BEFORE either branch runs. ``*.{ts,tsx}``
becomes the two patterns ``*.ts`` / ``*.tsx``, each matched exactly as
before — a file matches if ANY expansion matches. This means ``*``/``?``/
``**`` semantics are untouched; only brace groups are new. Previously
`{`/`}`/`,` were escaped as literal regex/fnmatch characters, so a brace
pattern only ever matched a filename containing a literal ``{`` — i.e.
never, on any real path. See ``_expand_braces`` for the edge-case
decisions (nesting, single item, empty alternative, unmatched ``{``,
``/`` inside a brace).

The canonical implementation is named ``_matches_glob``; the public
``matches_glob`` alias is kept so existing imports
(``from roam._glob_match import matches_glob[ as _matches_glob]``)
continue to work. The aliased production call sites in
``rules/engine.py`` and ``policy/graph_clauses.py`` resolve to the
private implementation in the static symbol graph, avoiding a false
positive dead-export report on the public name.
"""

from __future__ import annotations

import fnmatch
from functools import lru_cache

def _find_matching_brace(pat: str, start: int) -> int:
    """Return the index of the ``}`` matching the ``{`` at ``start``.

    Depth-counts so nested groups (``{a,{b,c}}``) resolve to the OUTER
    close, not the first ``}`` encountered. Returns -1 if unmatched — the
    caller's job to decide what an unmatched brace means (see
    ``_expand_braces``: it means "literal character", not an error).
    """
    depth = 0
    i = start
    n = len(pat)
    while i < n:
        if pat[i] == "{":
            depth += 1
        elif pat[i] == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_top_level_commas(s: str) -> list[str]:
    """Split ``s`` on commas that are not inside a nested ``{...}`` group."""
    parts: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in s:
        if ch == "{":
            depth += 1
            buf.append(ch)
        elif ch == "}":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


_MAX_BRACE_EXPANSIONS = 1024


@lru_cache(maxsize=512)
def _expand_braces(pat: str) -> tuple[str, ...]:
    """Expand ``{a,b}``-style alternation into concrete pattern strings.

    Pure textual preprocessing, independent of ``*``/``?``/``**`` — those
    are interpreted downstream, per expansion, exactly as before. Decisions
    for the awkward cases (deliberately explicit, not left to the regex):

    - Nested braces (``{a,{b,c}}``): expand outside-in, recursively —
      yields ``a``, ``b``, ``c``.
    - Single-item brace (``{ts}``): one alternative, so it collapses to
      the literal text ``ts`` — equivalent to not having braces at all.
    - Empty alternative (``{ts,}``): a legal branch matching zero
      characters, so it expands to ``ts`` AND `` (empty) — lets a rule
      author write "optional suffix" patterns like ``file{.bak,}``.
    - Literal unmatched ``{`` (no matching ``}`` anywhere in the string):
      treated as an ordinary literal character, not an alternation and
      not an error — the whole (sub)pattern passes through unexpanded and
      is matched byte-for-byte by the existing engines, which already
      escape ``{`` as literal. This preserves old behaviour exactly for
      the malformed case instead of guessing at author intent.
    - ``/`` inside a brace alternative (``{api/v1,api/v2}/*.ts``): not
      special-cased — a comma-delimited alternative is just literal text
      like any other, may itself contain ``/`` or further wildcards, and
      is spliced back into the surrounding pattern before the normal
      matcher runs.
    - Resource bound: expansion is iterative and capped at
      ``_MAX_BRACE_EXPANSIONS`` concrete patterns. A pattern such as
      ``{a,b}`` repeated 30 times would otherwise materialise over a
      billion strings from a repo-supplied rule/policy pattern; over
      the cap the pattern expands to nothing (matches nothing) instead
      of exhausting memory.
    """
    patterns = [pat]
    while True:
        expanded_any = False
        out: list[str] = []
        seen: set[str] = set()
        for current in patterns:
            i = current.find("{")
            close = _find_matching_brace(current, i) if i != -1 else -1
            if close == -1:
                candidates = [current]
            else:
                expanded_any = True
                prefix, inner, suffix = current[:i], current[i + 1 : close], current[close + 1 :]
                candidates = [prefix + alt + suffix for alt in _split_top_level_commas(inner)]
            for candidate in candidates:
                if candidate not in seen:
                    seen.add(candidate)
                    out.append(candidate)
                    if len(out) > _MAX_BRACE_EXPANSIONS:
                        return ()
        patterns = out
        if not expanded_any:
            return tuple(patterns)


def _doublestar_match(norm: str, pat: str) -> bool:
    """Match a ``**`` pattern by NFA simulation instead of regex.

    The previous translation (``**`` -> ``.*``) backtracks
    catastrophically on patterns such as ``**a**a**a...b`` against a
    long non-matching path — a repo-supplied rule/policy pattern could
    hang the matcher. Thompson-style simulation over the same token
    semantics (``*`` = ``[^/]*``, ``?`` = ``[^/]``, ``**/`` =
    ``(?:.+/)?``, ``**`` = ``.*``, everything else literal) runs in
    time proportional to ``len(path) * len(pattern)``.
    """
    # Build an epsilon-NFA. Transitions are (predicate, target) where
    # predicate is None for epsilon, the sentinels below are the
    # character classes of the old regex (``[^/]`` for ``*``/``?`` and
    # ``.`` — any character except newline — for ``**``), and any other
    # string matches that exact character.
    not_slash = object()
    dot = object()
    dot_not_slash = object()
    transitions: list[list[tuple[object, int]]] = [[]]

    def new_state() -> int:
        transitions.append([])
        return len(transitions) - 1

    def add(source: int, predicate: object, target: int) -> None:
        transitions[source].append((predicate, target))

    current = 0
    i = 0
    while i < len(pat):
        c = pat[i]
        nxt = new_state()
        if c == "?":
            add(current, not_slash, nxt)
            i += 1
        elif c == "*" and i + 1 < len(pat) and pat[i + 1] == "*":
            if i + 2 < len(pat) and pat[i + 2] == "/":
                # (?:.+/)? — empty, or one-or-more dot chars followed by
                # a final "/". The .+ must consume at least one char
                # before that final slash, so a lone "/" does not match
                # (``src/**/file.py`` rejects ``src//file.py``), while
                # ``//`` and ``a/`` do. ``in_prefix`` = inside the .+;
                # ``after_slash`` = just consumed the final slash and may
                # exit, or keep consuming as a longer .+ ending later.
                add(current, None, nxt)
                in_prefix = new_state()
                after_slash = new_state()
                add(current, dot, in_prefix)
                add(in_prefix, dot_not_slash, in_prefix)
                add(in_prefix, "/", in_prefix)
                add(in_prefix, "/", after_slash)
                add(after_slash, None, nxt)
                add(after_slash, dot_not_slash, in_prefix)
                add(after_slash, "/", after_slash)
                i += 3
            else:
                add(current, None, nxt)
                add(current, dot, current)
                i += 2
        elif c == "*":
            add(current, None, nxt)
            add(current, not_slash, current)
            i += 1
        else:
            add(current, c, nxt)
            i += 1
        current = nxt
    accept = current

    def closure(states: set[int]) -> set[int]:
        stack = list(states)
        while stack:
            state = stack.pop()
            for predicate, target in transitions[state]:
                if predicate is None and target not in states:
                    states.add(target)
                    stack.append(target)
        return states

    states = closure({0})
    for char in norm:
        following: set[int] = set()
        for state in states:
            for predicate, target in transitions[state]:
                if (
                    predicate == char
                    or (predicate is not_slash and char != "/")
                    or (predicate is dot and char != "\n")
                    or (predicate is dot_not_slash and char not in "/\n")
                ):
                    following.add(target)
        if not following:
            return False
        states = closure(following)
    return accept in states


def _matches_glob(file_path: str, pattern: str) -> bool:
    """Glob match supporting ``**`` for directory wildcards and ``{a,b}`` alternation."""
    norm = (file_path or "").replace("\\", "/")
    pat = (pattern or "").replace("\\", "/")
    if not pat:
        return False
    # Brace expansion is a preprocessing step: each expansion is matched by
    # the exact same **-or-fnmatch logic as an un-braced pattern, so */?/**
    # semantics are untouched. A path matches if ANY expansion matches.
    for expanded in _expand_braces(pat):
        if "**" not in expanded:
            if fnmatch.fnmatch(norm, expanded):
                return True
            continue
        if _doublestar_match(norm, expanded):
            return True
    return False


# Public alias kept for existing ``from roam._glob_match import matches_glob``
# import sites in ``rules/engine.py`` and ``policy/graph_clauses.py``.
matches_glob = _matches_glob
