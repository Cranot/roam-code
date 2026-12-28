"""Gitignore-compatible pattern matching for .roamignore and CODEOWNERS.

Supports the full gitignore spec:
- ``*`` matches anything except ``/``
- ``**`` matches anything including ``/``
- ``?`` matches any single character except ``/``
- ``[abc]`` / ``[!abc]`` / ``[^abc]`` character classes
- Leading ``/`` anchors to repo root
- Trailing ``/`` matches directories (prefix match)
- ``!pattern`` negation (un-excludes)
- Pattern with ``/`` in middle is implicitly anchored
- Pattern without ``/`` matches basename anywhere
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import lru_cache
from itertools import groupby
from operator import itemgetter


@lru_cache(maxsize=512)
def _compile_pattern(pattern: str) -> tuple[re.Pattern[str], bool]:
    """Compile a gitignore-style pattern to a regex.

    Returns (compiled_regex, is_basename_match).
    ``is_basename_match`` is True when the pattern has no slash and should
    match against basename anywhere in the tree.
    """
    raw = pattern

    # Trailing / means directory match (prefix + anything under)
    dir_only = raw.endswith("/")
    if dir_only:
        raw = raw.rstrip("/")

    # Leading / means anchored to root
    anchored = raw.startswith("/")
    if anchored:
        raw = raw[1:]

    # If pattern contains a / (after stripping leading /), it's implicitly anchored
    basename_match = not anchored and "/" not in raw

    # Convert gitignore glob to regex.
    # Collect parts in a list and ``"".join`` at the end — building a
    # string with ``+=`` inside a loop is O(n²) for n pattern segments.
    # Each part is (kind, fragment); kind is "lit" (one literal character),
    # "quest" (?), "class" ([...]) or "other" (variable-width, e.g. *).
    # The kind lets identical fixed-width fragments be collapsed into a
    # counted repetition when the body is assembled below.
    parts: list[tuple[str, str]] = []
    i = 0
    plen = len(raw)
    # closing[j] = index of the ']' a character-class scan starting at j
    # would stop at (skipping backslash-escaped members), or None if the
    # scan runs off the end. Built right-to-left in O(plen) on first use,
    # so each '[' resolves in O(1). The previous code consumed an
    # unterminated class to the end of the pattern and then crashed
    # compiling it, so it was not itself quadratic; precomputing avoids
    # introducing a quadratic rescan — searching for a closer from each
    # now-literal '[' — while making unterminated brackets literal.
    closing: list[int | None] | None = None
    while i < plen:
        c = raw[i]
        if c == "*" and i + 1 < plen and raw[i + 1] == "*":
            # ** — recursive match
            end = i + 2
            # Absorb trailing / after **: a/**/ → a/ or a/x/y/
            if end < plen and raw[end] == "/":
                end += 1
            if end >= plen:
                # ** at end of pattern: match anything remaining
                parts.append(("other", ".*"))
            else:
                parts.append(("other", "(.*/)?"))
            i = end
        elif c == "*":
            parts.append(("other", "[^/]*"))
            i += 1
        elif c == "?":
            parts.append(("quest", "[^/]"))
            i += 1
        elif c == "\\" and i + 1 < plen:
            # Backslash escapes the next character (\\#, \\!, \\*, ...),
            # so a file literally named "#notes.md" can be named in a pattern.
            parts.append(("lit", re.escape(raw[i + 1])))
            i += 2
        elif c == "[":
            # Character class: [!...] and [^...] both negate. A ']'
            # immediately after '[', '[!' or '[^' is a literal member, not
            # the closer, and a backslash-escaped character ([\]], [\^])
            # is a literal member too, so the closing scan must skip
            # escapes. An unterminated class (a stray '[' in .roamignore
            # or a --glob) is a literal '[', never a regex compile crash.
            j = i + 1
            negated = j < plen and raw[j] in "!^"
            if negated:
                j += 1
            start = j
            if j < plen and raw[j] == "]":
                j += 1
            if closing is None:
                if "]" not in raw:
                    closing = []  # no class can close; every '[' is literal
                else:
                    closing = [None] * (plen + 1)
                    for idx in range(plen - 1, -1, -1):
                        if raw[idx] == "]":
                            closing[idx] = idx
                        elif raw[idx] == "\\" and idx + 1 < plen:
                            closing[idx] = closing[idx + 2]
                        else:
                            closing[idx] = closing[idx + 1]
            found = closing[j] if closing else None
            if found is None:
                parts.append(("lit", re.escape("[")))
                i += 1
                continue
            j = found
            tokens: list[tuple[str, bool]] = []
            k = start
            while k < j:
                if raw[k] == "\\" and k + 1 < j:
                    tokens.append((raw[k + 1], True))
                    k += 2
                else:
                    tokens.append((raw[k], False))
                    k += 1
            cls_parts = ["[^" if negated else "["]
            for pos, (char, escaped) in enumerate(tokens):
                if (
                    char == "-"
                    and not escaped
                    and 0 < pos < len(tokens) - 1
                    and tokens[pos - 1][0] <= tokens[pos + 1][0]
                ):
                    cls_parts.append("-")  # a valid range, e.g. a-z
                else:
                    cls_parts.append(re.escape(char))
            if negated:
                cls_parts.append("/")  # like '?', a class never matches '/'
            cls_parts.append("]")
            parts.append(("class", "".join(cls_parts)))
            i = j + 1
        elif c == ".":
            parts.append(("lit", r"\."))
            i += 1
        else:
            parts.append(("lit", re.escape(c)))
            i += 1

    # Collapse each run of identical fixed-width fragments into one
    # counted repetition. Without this, a pattern that repeats one
    # fragment — "[[[[…" (unterminated '[' literals), "????",
    # "[a][a]…" — generates a regex with a fragment per repetition
    # ("\\[\\[\\[…", "[^/][^/]…"), so the generated regex and the work
    # re.compile does on it grow with the repetition count a
    # repository-controlled .roamignore chooses. A run becomes a single
    # fragment plus its count ("\\[{30000}"), so a consecutive run of
    # identical fragments no longer grows the generated regex with its
    # repetition count. Alternating fragments (e.g. "[!" repeated) do
    # not collapse, so the generated regex can still be O(plen) and
    # compiling it still scans O(plen); scanning the pattern itself is
    # likewise O(plen). Variable-width fragments ("other": *, **) are
    # never collapsed.
    body_parts: list[str] = []
    for (kind, fragment), run in groupby(parts):
        count = sum(1 for _ in run)
        if count == 1 or kind == "other":
            body_parts.append(fragment * count)
        elif kind == "class":
            body_parts.append(f"(?:{fragment}){{{count}}}")
        else:  # "lit" / "quest": single regex atoms
            body_parts.append(f"{fragment}{{{count}}}")
    body = "".join(body_parts)
    if dir_only:
        # Directory pattern: match the dir itself or anything underneath
        if basename_match:
            # Unanchored directory: match anywhere
            regex = f"(^|.*/){body}(/.*)?$"
        else:
            regex = f"^{body}(/.*)?$"
    elif basename_match:
        # No slash in pattern: match against any path component (basename)
        regex = f"(^|.*/){body}$"
    else:
        # Anchored or has slash: match from root
        regex = f"^{body}$"

    return re.compile(regex), basename_match


def matches_gitignore(rel_path: str, pattern: str) -> bool:
    """Check if *rel_path* matches a single gitignore-style *pattern*.

    *rel_path* must use forward slashes and be relative to the repo root.
    """
    rel_path = rel_path.replace("\\", "/")
    compiled, _basename = _compile_pattern(pattern)
    return bool(compiled.search(rel_path))


def compile_exclude_patterns(patterns: list[str]) -> Callable[[str], bool]:
    """Prepare a matcher for a batch of paths. The last matching rule wins."""
    compiled_rules = []
    for pattern in reversed(patterns):
        if not pattern or pattern.startswith("#") or pattern == "!":
            continue
        excluded = not pattern.startswith("!")
        glob = pattern if excluded else pattern[1:]
        compiled, basename = _compile_pattern(glob)
        # Directory rules and globs that can consume a slash need the full path.
        name_only = basename and not glob.endswith("/") and "[" not in glob and "**" not in glob
        compiled_rules.append((name_only, excluded, compiled))

    rules = []
    for (name_only, excluded), group in groupby(compiled_rules, key=itemgetter(0, 1)):
        patterns_in_group = [compiled for _, _, compiled in group]
        if name_only and len(patterns_in_group) > 1:
            # Built-in suffix rules usually share the same decision. Search
            # their alternatives together without crossing a negation.
            compiled = re.compile("|".join(f"(?:{regex.pattern})" for regex in patterns_in_group))
            rules.append((compiled.match, name_only, excluded))
        else:
            rules.extend(
                (regex.match if name_only else regex.search, name_only, excluded) for regex in patterns_in_group
            )

    def matches(rel_path: str) -> bool:
        path = rel_path.replace("\\", "/")
        name = path.rsplit("/", 1)[-1]
        for search, basename, excluded in rules:
            if search(name if basename else path):
                return excluded
        return False

    return matches


def matches_exclude_patterns(rel_path: str, patterns: list[str]) -> bool:
    """Check a single path against ordered gitignore-style exclusion rules."""
    return compile_exclude_patterns(patterns)(rel_path)
