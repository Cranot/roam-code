"""Universal algorithm catalog: task -> ranked solution approaches.

Pure data — no code dependencies.  Each task describes a computational
problem and lists known solution approaches ordered from best (rank 1)
to worst (highest rank).  Detectors in ``detectors.py`` match running
code to the *detected_way* and suggest the top-ranked alternative.
"""

from __future__ import annotations

__all__ = [
    "CATALOG",
    "REVIEW_EXAMPLES",
    "CASE_PROBES",
    "REVIEW_TASKS",
    "get_task",
    "get_way",
    "best_way",
    "get_tip",
]

# The indexed pattern alone cannot justify replacing the implementation.
REVIEW_TASKS = frozenset(
    {
        "serial-await-loop",
        "branching-recursion",
        "sort-to-select",
        "loop-invariant-call",
        "nested-lookup",
        "py-prefix-recount",
        "py-window-count",
        "py-pop0-queue",
        "py-first-result",
        "js-json-deepclone",
        "repeated-lookup",
        "avoid-materialization",
        "accumulation",
        "max-min",
        "groupby",
        "unique",
        "manual-power",
        "manual-gcd",
        "string-reverse",
        "sorting",
        "string-concat",
        "quadratic-string",
    }
)
_JOIN_REVIEW = (
    "Check whether you need existence, the first match or every match. "
    "For all matches, keep ordered buckets per key. z counts emitted pairs."
)
_SORT_REVIEW = (
    "Confirm which ranks are needed. Check ties, empty inputs and whether callers need the sorted collection."
)
_HOIST_REVIEW = (
    "Reuse a result only when inputs and observed state stay fixed, the call has no required effects "
    "and sharing the result preserves behavior."
)
_MEMO_REVIEW = (
    "Check for repeated inputs and skipped effects. Reuse only shareable results while all inputs remain valid."
)
_SUM_REVIEW = "Preserve the initial value, numeric type, rounding stage and evaluation order."
_EXTREMA_REVIEW = "Check empty inputs, tied records and how missing scores or NaNs are handled."
_GROUP_REVIEW = "Check key equality, group order, repeated rows and zero totals."
_UNIQUE_REVIEW = "Check key equality, survivor order and the policy for conflicting payloads."
_POWER_REVIEW = "Check exactness, overflow and the rules for zero and negative exponents."
_GCD_REVIEW = "Check the sign, the result for two zeros and whether the magnitude fits."
_REVERSE_REVIEW = "Choose bytes, code units, code points or grapheme clusters before reversing text."
_SORTING_REVIEW = "Check the built-in sort for stable ties, comparison rules and input mutation."
_BUILD_REVIEW = "Check the seed, visible prefixes, conversions and error timing before joining once."

# Both detectors ask whether repeated appends can be replaced by one final construction.
_BUILD_EXAMPLE = {
    "name": "Build one string or expose intermediate prefixes",
    "cost": (
        "Vary part count and size independently. Measure elapsed time and peak memory including retained parts. "
        "Copying every growing prefix can dominate. A loop alone cannot establish that cost."
    ),
    "question": "Can the caller wait for the final string, and can a bad part stop later reads?",
    "example": "Start with a header. Try no parts, an empty part and a null followed by another read.",
    "observe": (
        "Append strings to the seed in order. When prefixes are requested, emit one after each successful append. "
        "Visits are zero-based read positions. This model rejects null immediately. Collecting all parts before "
        "joining can read beyond the failure."
    ),
    "cases": [
        {"seed": "", "parts": [], "result": "", "visits": []},
        {"seed": "H:", "parts": [], "result": "H:", "visits": []},
        {"seed": "", "parts": ["A", "", "B"], "result": "AB", "visits": [0, 1, 2]},
        {
            "seed": "H:",
            "parts": ["A", "", "B"],
            "prefixes": ["H:A", "H:A", "H:AB"],
            "result": "H:AB",
            "visits": [0, 1, 2],
        },
        {"seed": "H:", "parts": ["A", None, "B"], "prefixes": ["H:A"], "error_at": 1, "visits": [0, 1]},
    ],
}

# Explicit hypotheses. The caller chooses a valid domain and observable.
CASE_PROBES = {
    "reorder": "Move linked fields together. Check whether order carries priority, tie breaking or visible effects.",
    "padding": "Compare plain and space-padded inputs. Verify that surrounding ASCII spaces are insignificant.",
    "transfer": "Move one integer unit between two terms. Check group, scale, limits and per-term rounding.",
    "round_trip": "Append a reversible sequence. Compare the same visible state after pending work has settled.",
    "continuation": "Give two histories the same next steps. Check interim outputs even if the final values agree.",
}

# Small distinguishing examples for a person or agent choosing a method.
# These are inputs to try, never measured results for a scanned project.
REVIEW_EXAMPLES = {
    "string-concat": _BUILD_EXAMPLE,
    "quadratic-string": _BUILD_EXAMPLE,
    "manual-power": {
        "name": "Choose the result type for a power",
        "cost": "Compare multiplication counts and operand sizes. Include conversions and check the result type.",
        "question": "Can the proposed operation represent every result the caller requires?",
        "example": "Compare 3 to the power 34 in integers and binary64. Try a negative base and a negative exponent.",
        "observe": (
            "The exact results are strings representing integers or fractions. The reference returns 1 for "
            "exponent zero, including zero to zero, and refuses zero raised to a negative exponent. "
            "Confirm this domain and error policy with the caller."
        ),
        "cases": [
            {"base": 3, "exponent": 34, "exact": "16677181699666569"},
            {"base": -3, "exponent": 3, "exact": "-27"},
            {"base": -3, "exponent": 4, "exact": "81"},
            {"base": 8, "exponent": 0, "exact": "1"},
            {"base": 0, "exponent": 0, "exact": "1"},
            {"base": 2, "exponent": -3, "exact": "1/8"},
            {"base": 0, "exponent": -1, "error": "division_by_zero"},
        ],
    },
    "manual-gcd": {
        "name": "Check the sign and range of a greatest common divisor",
        "cost": "Compare remainder steps on similar and widely separated magnitudes. Include integer width.",
        "question": "Does the result fit when one argument is the smallest signed integer?",
        "example": "Swap the operands and change signs. Pair the minimum signed 32-bit value with zero.",
        "observe": (
            "The reference returns a nonnegative magnitude and defines gcd(0, 0) as zero. "
            "Check representability before taking an absolute value or converting the result."
        ),
        "cases": [
            {"inputs": [-18, 24], "gcd": 6},
            {"inputs": [-9, -3], "gcd": 3},
            {"inputs": [0, -9], "gcd": 9},
            {"inputs": [0, 0], "gcd": 0},
            {"inputs": [-2147483648, 0], "gcd": 2147483648},
        ],
    },
    "string-reverse": {
        "name": "Reverse text in the intended units",
        "cost": "Include decoding, segmentation and output storage. Compare ASCII and multi-code-point input.",
        "question": "Does one step reverse a byte, a UTF-16 code unit, a Unicode code point or a grapheme cluster?",
        "example": "Reverse ASCII, Greek alpha with a combining accent, and an emoji followed by a letter.",
        "observe": (
            "Clusters are pre-segmented arrays of decimal Unicode code points. Compare by_point with by_cluster. "
            "The validity flags test strict decoding after reversing UTF-8 bytes or UTF-16 units. "
            "Valid text can still move a combining mark to the wrong letter."
        ),
        "cases": [
            {
                "clusters": [[65], [66]],
                "by_point": [66, 65],
                "by_cluster": [66, 65],
                "utf8_valid": True,
                "utf16_valid": True,
            },
            {
                "clusters": [[945, 769], [946]],
                "by_point": [946, 769, 945],
                "by_cluster": [946, 945, 769],
                "utf8_valid": False,
                "utf16_valid": True,
            },
            {
                "clusters": [[128512], [65]],
                "by_point": [65, 128512],
                "by_cluster": [65, 128512],
                "utf8_valid": False,
                "utf16_valid": False,
            },
        ],
    },
    "sorting": {
        "name": "Preserve tie order and the caller's input",
        "cost": "Count comparisons, key evaluations and copies on sorted, shuffled and duplicate-heavy inputs.",
        "question": "Which ordering is required, and may the operation change the original collection?",
        "example": "Sort decimal strings 1, 01, 2, 10 and 2. Keep a second reference to the original collection.",
        "observe": (
            "Numeric and lexical results give zero-based source positions after stable ascending sorts. "
            "Compare record identities at ties and inspect the second reference after the operation."
        ),
        "cases": [
            {"keys": ["1", "01", "2", "10", "2"], "numeric": [0, 1, 2, 4, 3], "lexical": [1, 0, 3, 2, 4]},
            {"keys": ["2", "2"], "numeric": [0, 1], "lexical": [0, 1]},
            {"keys": [], "numeric": [], "lexical": []},
        ],
    },
    "accumulation": {
        "name": "Accumulate before or after rounding",
        "cost": "Compare work per term and accumulator size at the required precision.",
        "question": "Can rounding each term or changing the order of addition change the result?",
        "example": "Round two 0.5 units separately and together. Add 1 between two large cancelling values.",
        "observe": (
            "The round cases use integer tenths rounded to whole units with ties away from zero. "
            "The binary64 cases give decimal strings. Add left to right from 0.0 and compare with exact integer addition. "
            "Choose the caller's rounding rule and check any visible intermediate totals."
        ),
        "cases": [
            {"kind": "round", "tenths": [5, 5], "per_term": 2, "on_total": 1},
            {"kind": "round", "tenths": [-5, -5], "per_term": -2, "on_total": -1},
            {"kind": "round", "tenths": [5, -5], "per_term": 0, "on_total": 0},
            {"kind": "round", "tenths": [4, 4], "per_term": 0, "on_total": 1},
            {
                "kind": "binary64",
                "terms": ["10000000000000000", "1", "-10000000000000000"],
                "left_fold": 0,
                "exact": 1,
            },
            {
                "kind": "binary64",
                "terms": ["10000000000000000", "-10000000000000000", "1"],
                "left_fold": 1,
                "exact": 1,
            },
        ],
    },
    "max-min": {
        "name": "Select an extreme value or its record",
        "cost": "Count comparisons, key evaluations and storage. Check whether a second pass is possible.",
        "question": "Does the caller need a score, the first winning record or the last?",
        "example": "Tie both extremes. Try an empty collection, all negatives and all positives.",
        "observe": (
            "Compare zero-based source positions. Null means no winner in this model. "
            "Check the caller's empty-input policy before choosing a default. Test NaNs separately."
        ),
        "cases": [
            {"scores": [1, 0, 1, 0], "min_first": 1, "min_last": 3, "max_first": 0, "max_last": 2},
            {"scores": [], "min_first": None, "min_last": None, "max_first": None, "max_last": None},
            {"scores": [-3, -1], "min_first": 0, "min_last": 0, "max_first": 1, "max_last": 1},
            {"scores": [3, 1], "min_first": 1, "min_last": 1, "max_first": 0, "max_last": 0},
        ],
    },
    "membership": {
        "name": "Choose a membership rule",
        "question": "Is the accepted set defined by exact values or by prefixes?",
        "example": "Try a listed code, a longer code sharing its prefix, an unrelated code and a blank.",
        "observe": "Record the chosen branch and visible effects. A set lookup can change prefix semantics.",
    },
    "groupby": {
        "name": "Group records before filtering",
        "cost": "Compare peak retained rows for per-key totals, full buckets and runs of adjacent keys.",
        "question": "Should matching rows separated by another key belong to one group?",
        "example": "Cancel the first amount with the last. Repeat a number as text and try a null key.",
        "observe": (
            "These cases group by type and value across the full input, keeping null keys and zero totals. "
            "Compare zero-based row positions within each group. Emit groups in order of first appearance."
        ),
        "cases": [
            {"keys": ["A", "B", "A"], "amounts": [7, 2, -7], "groups": [[0, 2], [1]], "totals": [0, 2]},
            {"keys": [None, "1", 1, 1], "amounts": [5, 7, 2, 2], "groups": [[0], [1], [2, 3]], "totals": [5, 7, 4]},
        ],
    },
    "unique": {
        "name": "Choose a duplicate policy",
        "cost": "Count key comparisons, hashing costs and retained keys at different duplicate rates.",
        "question": "Do duplicate keys identify copies, conflicting records or separate occurrences?",
        "example": "Repeat a key with identical and different payloads. Try 1, true, text 1 and two equal lists.",
        "observe": (
            "Compare keys by type and value. First and last give zero-based survivor positions in input order. "
            "Counts retain multiplicity in first-key order. Conflicts mark payloads differing from the first. "
            "Equal multisets can differ in order. Decide which differences must be reported before removing rows."
        ),
        "cases": [
            {"keys": [5, 5], "payloads": [10, 10], "first": [0], "last": [1], "counts": [2], "conflicts": []},
            {
                "keys": [5, 8, 5],
                "payloads": [10, 40, 20],
                "first": [0, 1],
                "last": [1, 2],
                "counts": [2, 1],
                "conflicts": [2],
            },
            {
                "keys": ["1", 1, True, 1],
                "payloads": [5, 6, 7, 6],
                "first": [0, 1, 2],
                "last": [0, 2, 3],
                "counts": [1, 2, 1],
                "conflicts": [],
            },
            {"keys": [[1], [1]], "payloads": [3, 4], "first": [0], "last": [1], "counts": [2], "conflicts": [1]},
        ],
    },
    "avoid-materialization": {
        "name": "Count a set union or read the first field",
        "cost": "Compare peak allocation and time for short, long, missing and repeated inputs.",
        "question": "Can the caller get the same answer without building a whole set or a list of fields?",
        "example": "Try overlapping and empty sets. Split X::::Y on :: and also try no separator.",
        "observe": (
            "Reuse the intersection size for ordinary sets. Preserve the caller's empty-input policy. "
            "Python split(sep, 1) keeps the remainder. JS split(sep, 1) returns one field. "
            "PHP explode($sep, $s, 2) keeps the remainder. A PHP limit of 1 returns the entire input."
        ),
        "cases": [
            {"kind": "union_size", "a": [], "b": [], "size": 0},
            {"kind": "union_size", "a": [1, 2], "b": [2, 3], "size": 3},
            {"kind": "first_field", "text": "X::::Y", "sep": "::", "first": "X"},
            {"kind": "first_field", "text": "X", "sep": "::", "first": "X"},
            {"kind": "first_field", "text": "aaa", "sep": "aa", "first": ""},
        ],
    },
    "js-json-deepclone": {
        "name": "Copy a value or preserve its JSON representation",
        "cost": "Measure bytes serialized, peak memory and copy count with realistic payloads.",
        "question": "Does the caller need a JSON snapshot or a copy that preserves types and shared references?",
        "example": (
            "Start with {code: 1}. Try a Proxy around it and a proxy inside {row: proxy}. "
            "Also try {d: new Date(0)}, {optional: undefined} and [row, row] using the same object twice."
        ),
        "observe": (
            "Compare JSON.parse(JSON.stringify(x)) with structuredClone(x). Check the error name, "
            "Date type, property presence and whether both elements still refer to the same object. "
            "Vue reactive values can be proxies. Test the actual input, including nested values."
        ),
        "cases": [
            {"input": "plain", "json": {"code": 1}, "structured": {"code": 1}},
            {"input": "date", "json": "1970-01-01T00:00:00.000Z", "structured": "Date"},
            {"input": "undefined", "json": "absent", "structured": "present"},
            {"input": "shared", "json": "distinct", "structured": "shared"},
            {"input": "proxy", "json": {"code": 1}, "structured": "DataCloneError"},
            {"input": "nested-proxy", "json": {"row": {"code": 1}}, "structured": "DataCloneError"},
        ],
    },
    "repeated-lookup": {
        "name": "Repeated key search",
        "cost": "Compare up to n*m probes with index construction, n lookups and all emitted rows. Measure memory.",
        "question": "Does each key require the earliest match or every matching row in input order?",
        "example": "Query a duplicate key twice, a missing key and a numeric key with a text lookalike.",
        "observe": (
            "Compare source positions, missing behavior and the actual equality rule. These examples use typed keys. "
            "Check coercion, mutation and skipped callbacks separately. Run with --task repeated-lookup."
        ),
        "cases": [
            {"keys": ["A", "B", "A"], "queries": ["A", "Z", "A"], "first": [0, None, 0], "all": [[0, 2], [], [0, 2]]},
            {"keys": ["1", 1, "1"], "queries": [1, "1"], "first": [1, 0], "all": [[1], [0, 2]]},
        ],
    },
    "py-first-result": {
        "name": "First result of a shared ranking",
        "cost": "Check actual rows, key evaluations and effects. A short result can still require every input.",
        "question": "Can this caller request one result while other callers keep the complete ranking?",
        "example": "Sort A and B by ascending score. Test ties, empty input and a failing score on a later record.",
        "observe": (
            "Compare first record identity and empty behavior. Keep the same key calls and later errors. "
            "Run this review explicitly with --task py-first-result and include callers and producers in scope."
        ),
        "cases": [
            {"scores": [], "order": [], "visits": []},
            {"scores": [2, 1, 1], "order": [1, 2, 0], "visits": [0, 1, 2]},
            {"scores": [0, None], "error_at": 1, "visits": [0, 1]},
        ],
    },
    "py-window-count": {
        "name": "Count events in moving windows",
        "cost": "Counting every event for every start takes O(n²). With ordered stable integers, both boundaries advance in O(n) after sorting.",
        "question": "Can the lower and upper indices advance without dropping tied starts?",
        "example": "Sort [4, 1, 1, 3]. At width 2 the event at 3 lies on the upper edge for both starts at 1.",
        "observe": (
            "Move the lower index only past values strictly before the start. "
            "Advance the upper index through equal values for a closed endpoint. "
            "Stop before them for a half-open endpoint. Count each duplicate start."
        ),
        "cases": [
            {"events": [4, 1, 1, 3], "width": 2, "closed": [3, 3, 2, 1], "half_open": [2, 2, 2, 1]},
            {"events": [0, 0, 0], "width": 0, "closed": [3, 3, 3], "half_open": [0, 0, 0]},
            {"events": [-1, 0], "width": -1, "closed": [0, 0], "half_open": [0, 0]},
            {"events": [], "width": 5, "closed": [], "half_open": []},
        ],
    },
    "py-prefix-recount": {
        "name": "Line numbers in regex passes",
        "cost": "Counting from zero can read O(matches * text length). A cursor counts at most one pass per pattern.",
        "question": "Can line numbers advance with the matches instead of rescanning every prefix?",
        "example": "Start on line 10. Match a two-line span, then one on line 12. Start a second pattern on line 10.",
        "observe": (
            "Expect 10, 12, 10. Count from the previous start, including newlines inside the match. "
            "Reset per pass. Compare sparse and dense inputs."
        ),
        "cases": [
            {
                "text": "a\r\nb\nc",
                "start_line": 10,
                "passes": [[[0, 4], [5, 6]], [[0, 1]]],
                "expected_lines": [10, 12, 10],
            },
            {"text": "a\nx", "start_line": 3, "passes": [[], [[0, 0], [0, 1], [2, 3]]], "expected_lines": [3, 3, 4]},
        ],
    },
    "py-pop0-queue": {
        "name": "Ordered queue removal",
        "cost": "Draining n items from the front of a list shifts n(n-1)/2 entries. Measure actual queue widths.",
        "question": "Does the queue grow while it drains, and must the caller see the mutations?",
        "example": "Start with A and B. After taking A, add C. Repeat with two distinct records of equal priority.",
        "observe": (
            "Expect A, B, C and stable ties. For a growing private FIFO compare deque.popleft(). "
            "For a private fixed batch compare reversing the ordered list once and popping from its end."
        ),
        "cases": [
            {"initial": ["A", "B"], "append_after_first": ["C"], "expected": ["A", "B", "C"]},
            {"initial": ["A", "B"], "append_after_first": [], "expected": ["A", "B"]},
            {"initial": [], "append_after_first": [], "expected": []},
        ],
    },
    "sort-to-select": {
        "cost": "Compare sorting with one pass. Count key calls and any copying required to preserve the input.",
        "question": "Which record must win when keys tie?",
        "example": "Take the last record of a stable ascending sort. Try scores [1, 0, 1, 0], [0, 1] and no records.",
        "observe": (
            "Compare zero-based source positions. The tied winner is 2. Python max takes 0. "
            "Check empty indexing, late key errors and input mutation separately."
        ),
        "cases": [
            {"scores": [], "error": "IndexError"},
            {"scores": [0, 1], "winner": 1},
            {"scores": [1, 0, 1, 0], "winner": 2},
        ],
    },
    "loop-invariant-call": {
        "cost": "Count calls on paths that reach the expression. Moving it before the loop can introduce new work.",
        "question": "Should the call happen once, on every iteration or only after a guard?",
        "example": "Consume one stream item per true guard. Repeat with no rows and with every row skipped.",
        "observe": "Compare zero-based read positions and values. Check error timing and shared mutable results.",
        "cases": [
            {"guards": [], "stream": [1], "read_at": [], "values": []},
            {"guards": [False], "stream": [1], "read_at": [], "values": []},
            {"guards": [False, True, True], "stream": [1, 2], "read_at": [1, 2], "values": [1, 2]},
        ],
    },
    "nested-lookup": {
        "cost": "Compare n*m comparisons with building buckets and emitting z pairs. Include bucket storage.",
        "question": "Do you need existence, the first match or every matching row?",
        "example": "For each left key emit every matching right row in source order. Try duplicates on both sides.",
        "observe": "Compare zero-based [left, right] positions. Preserve duplicate rows and omit unmatched keys.",
        "cases": [
            {"left": ["A", "B", "A"], "right": ["A", "A"], "pairs": [[0, 0], [0, 1], [2, 0], [2, 1]]},
            {"left": ["B"], "right": ["A"], "pairs": []},
        ],
    },
    "io-in-loop": {
        "cost": "Measure actual round trips, transferred bytes and peak batch size at the receiver.",
        "question": "Does each iteration open a file, call a service or execute a query?",
        "example": "Replay [path, content] events in order. A null content means a failed read that stops the loop.",
        "observe": "Compare attempted reads and returned values. Reusing an earlier read can miss a change.",
        "cases": [
            {"events": [["A", "x"], ["B", "y"], ["A", "z"]], "reads": ["A", "B", "A"], "values": ["x", "y", "z"]},
            {"events": [["A", "x"], ["B", None], ["C", "z"]], "reads": ["A", "B"], "values": ["x"]},
        ],
    },
    "branching-recursion": {
        "cost": "Compare visits with distinct states. Include cache probes, retained values and invalidation.",
        "question": "Do branches revisit the same state and can they share its result?",
        "example": "Replay [node, version] visits. Read versions[version][node] on each cache miss.",
        "observe": "Compare values and evaluations with an empty cache keyed by both fields. Check effects separately.",
        "cases": [
            {
                "versions": [{"A": 1, "B": 2}, {"A": 3}],
                "visits": [["A", 0], ["B", 0], ["A", 0], ["A", 1]],
                "values": [1, 2, 1, 3],
                "evaluations": 3,
            },
        ],
    },
    "serial-await-loop": {
        "cost": "Measure elapsed time, peak concurrency and work started after a failure becomes inevitable.",
        "question": "Does the next operation depend on completion of the previous one?",
        "example": "Run [duration, succeeds] jobs one at a time. Commit each success and stop on the first failure.",
        "observe": "Compare zero-based starts and commits. Launching all jobs can reorder effects or start extra work.",
        "cases": [
            {"jobs": [[3, True], [1, False], [1, True]], "starts": [0, 1], "commits": [0]},
            {"jobs": [[3, True], [1, True]], "starts": [0, 1], "commits": [0, 1]},
        ],
    },
}

CATALOG: dict[str, dict] = {
    "sorting": {
        "name": "Sorting",
        "category": "ordering",
        "kind": "algorithm",
        "ways": [
            {
                "id": "builtin-sort",
                "name": "Built-in sort",
                "time": "Typically O(n log n) comparisons, implementation dependent",
                "space": "Depends on the sort and whether the caller needs a copy",
                "rank": 1,
                "tip": _SORTING_REVIEW,
            },
            {
                "id": "manual-sort",
                "name": "Manual bubble/selection sort",
                "time": "O(n^2)",
                "space": "O(1)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "search-sorted": {
        "name": "Search in sorted data",
        "category": "searching",
        "kind": "algorithm",
        "ways": [
            {
                "id": "binary-search",
                "name": "Binary search",
                "time": "O(log n)",
                "space": "O(1)",
                "rank": 1,
                "tip": "Use bisect / binary_search / Arrays.binarySearch()",
            },
            {
                "id": "linear-scan",
                "name": "Linear scan",
                "time": "O(n)",
                "space": "O(1)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "membership": {
        "name": "Collection membership test",
        "category": "collections",
        "kind": "algorithm",
        "ways": [
            {
                "id": "set-lookup",
                "name": "Set/hash lookup",
                "time": "O(1) amortized",
                "space": "O(n)",
                "rank": 1,
                "tip": "Convert to set for repeated lookups",
            },
            {
                "id": "list-scan",
                "name": "List linear scan",
                "time": "O(n) per lookup",
                "space": "O(1)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "string-concat": {
        "name": "String building",
        "category": "string",
        "kind": "algorithm",
        "ways": [
            {
                "id": "join-builder",
                "name": "Join / StringBuilder",
                "time": "O(parts + output length) for one join of strings",
                "space": "Include retained parts and the final string",
                "rank": 1,
                "tip": _BUILD_REVIEW,
            },
            {
                "id": "loop-concat",
                "name": "Loop concatenation",
                "time": "Depends on how often the runtime copies prior text",
                "space": "Depends on buffer growth and retained prefixes",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "unique": {
        "name": "Deduplication",
        "category": "collections",
        "kind": "algorithm",
        "ways": [
            {
                "id": "set-dedup",
                "name": "Track seen keys while selecting rows",
                "time": "O(n) expected for constant-cost hashing and equality",
                "space": "O(k) seen keys for k distinct keys",
                "rank": 1,
                "tip": _UNIQUE_REVIEW,
            },
            {
                "id": "nested-dedup",
                "name": "Nested loop dedup",
                "time": "O(n^2)",
                "space": "O(n)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "max-min": {
        "name": "Find max/min",
        "category": "searching",
        "kind": "idiom",
        "ways": [
            {
                "id": "builtin-minmax",
                "name": "Single-pass min or max",
                "time": "O(n) comparisons",
                "space": "O(1)",
                "rank": 1,
                "tip": _EXTREMA_REVIEW,
            },
            {
                "id": "manual-loop",
                "name": "Manual tracking loop",
                "time": "O(n)",
                "space": "O(1)",
                "rank": 5,
                "tip": "",
            },
        ],
    },
    "accumulation": {
        "name": "Summation / reduction",
        "category": "math",
        "kind": "idiom",
        "ways": [
            {
                "id": "builtin-sum",
                "name": "Built-in sum/reduce",
                "time": "O(n) reduction steps",
                "space": "O(1) for a single fixed-width accumulator",
                "rank": 1,
                "tip": _SUM_REVIEW,
            },
            {
                "id": "manual-sum",
                "name": "Manual accumulator",
                "time": "O(n) reduction steps",
                "space": "O(1) for a single fixed-width accumulator",
                "rank": 5,
                "tip": "",
            },
        ],
    },
    "fibonacci": {
        "name": "Fibonacci computation",
        "category": "math",
        "kind": "algorithm",
        "ways": [
            {
                "id": "iterative-fib",
                "name": "Iteration or memoization",
                "time": "O(n) additions",
                "space": "O(1) rolling values or O(n) cached values",
                "rank": 1,
                "tip": "Keep two rolling values for one result. Measure retained state when caching repeated requests.",
            },
            {
                "id": "naive-recursive",
                "name": "Naive recursion",
                "time": "O(2^n)",
                "space": "O(n)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "manual-power": {
        "name": "Exponentiation",
        "category": "math",
        "kind": "algorithm",
        "ways": [
            {
                "id": "builtin-pow",
                "name": "Power operation for the required numeric type",
                "time": "Depends on exponent, representation and precision",
                "space": "Include result size for exact integers",
                "rank": 1,
                "tip": _POWER_REVIEW,
            },
            {
                "id": "loop-multiply",
                "name": "Loop multiplication",
                "time": "O(n) multiplications for nonnegative exponent n",
                "space": "Depends on the accumulator width",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "manual-gcd": {
        "name": "GCD computation",
        "category": "math",
        "kind": "idiom",
        "ways": [
            {
                "id": "builtin-gcd",
                "name": "Library GCD or Euclidean loop",
                "time": "O(log n) remainder steps for Euclid on magnitudes up to n >= 2",
                "space": "O(1) fixed-width values for iterative Euclid",
                "rank": 1,
                "tip": _GCD_REVIEW,
            },
            {
                "id": "manual-gcd",
                "name": "Manual loop",
                "time": "Depends on whether the loop uses remainders or repeated subtraction",
                "space": "Depends on integer width",
                "rank": 5,
                "tip": "",
            },
        ],
    },
    "groupby": {
        "name": "Group by key",
        "category": "collections",
        "kind": "idiom",
        "ways": [
            {
                "id": "defaultdict-groupby",
                "name": "Group into ordered buckets per key",
                "time": "O(n) expected for constant-cost hashing and equality",
                "space": "O(n) for all rows or O(k) for k fixed-width totals",
                "rank": 1,
                "tip": _GROUP_REVIEW,
            },
            {
                "id": "manual-check",
                "name": "Manual key-existence check",
                "time": "O(n)",
                "space": "O(n)",
                "rank": 5,
                "tip": "",
            },
        ],
    },
    "avoid-materialization": {
        "name": "Count a set union or read the first field",
        "category": "collections",
        "kind": "algorithm",
        "ways": [
            {
                "id": "use-partial-result",
                "name": "Reuse a count or bound the split",
                "time": "O(1) from known counts or O(n) string scan",
                "space": "O(1) for the count, up to O(n) for string copies",
                "rank": 1,
                "tip": "Check the receiver, separator and empty cases. Measure the actual input distribution.",
            },
            {
                "id": "full-intermediate",
                "name": "Build the union or split all fields",
                "time": "Expected O(n) for ordinary sets or a fixed separator",
                "space": "O(n) temporary storage",
                "rank": 2,
                "tip": "Keep the complete value when another consumer needs it.",
            },
        ],
    },
    "repeated-lookup": {
        "name": "Repeated key search",
        "category": "collections",
        "kind": "algorithm",
        "ways": [
            {
                "id": "key-index",
                "name": "First match or ordered buckets per key",
                "time": "Expected O(m + n + z)",
                "space": "O(m) index",
                "rank": 1,
                "tip": "Check stable data and compatible key equality. Preserve missing keys and duplicate order.",
            },
            {
                "id": "repeated-scan",
                "name": "Scan per requested key",
                "time": "Worst case O(n*m)",
                "space": "O(1) beyond returned rows",
                "rank": 2,
                "tip": "Compare the original scan on small inputs, early hits and changing collections.",
            },
        ],
    },
    "nested-lookup": {
        "name": "Nested loop lookup",
        "category": "collections",
        "kind": "algorithm",
        "ways": [
            {
                "id": "hash-join",
                "name": "Hash-map join",
                "time": "Expected O(n + m + z)",
                "space": "O(m) index",
                "rank": 1,
                "tip": _JOIN_REVIEW,
            },
            {
                "id": "nested-iteration",
                "name": "Nested iteration",
                "time": "O(n*m)",
                "space": "O(1)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "string-reverse": {
        "name": "String reversal",
        "category": "string",
        "kind": "idiom",
        "ways": [
            {
                "id": "builtin-reverse",
                "name": "Reverse the chosen sequence of units",
                "time": "O(n) to reverse n units after segmentation",
                "space": "Depends on segmentation and whether the output is a copy",
                "rank": 1,
                "tip": _REVERSE_REVIEW,
            },
            {
                "id": "manual-reverse",
                "name": "Manual char loop",
                "time": "Depends on decoding and repeated copying",
                "space": "Depends on the output buffer",
                "rank": 5,
                "tip": "",
            },
        ],
    },
    "matrix-mult": {
        "name": "Matrix multiplication",
        "category": "math",
        "kind": "algorithm",
        "ways": [
            {
                "id": "blas-mult",
                "name": "NumPy / BLAS (optimized)",
                "time": "O(n^3)",
                "space": "O(n^2)",
                "rank": 1,
                "tip": "Benchmark matrix multiplication with representative shapes, dtypes and conversion costs.",
            },
            {
                "id": "naive-triple",
                "name": "Naive triple loop",
                "time": "O(n^3)",
                "space": "O(n^2)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "busy-wait": {
        "name": "Polling / busy wait",
        "category": "concurrency",
        "kind": "algorithm",
        "ways": [
            {
                "id": "event-wait",
                "name": "Event / condition variable",
                "time": "O(1) wake",
                "space": "O(1)",
                "rank": 1,
                "tip": "Use threading.Event / asyncio.Event / select() / Promise",
            },
            {
                "id": "sleep-loop",
                "name": "Sleep-in-loop polling",
                "time": "O(k) polls",
                "space": "O(1)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "regex-in-loop": {
        "name": "Regex compilation in loop",
        "category": "string",
        "kind": "algorithm",
        "ways": [
            {
                "id": "precompiled",
                "name": "Pre-compiled regex",
                "time": "O(p + n*m)",
                "space": "O(p)",
                "rank": 1,
                "tip": "Compile once outside the loop: re.compile() / new RegExp() / Pattern.compile()",
            },
            {
                "id": "compile-per-iter",
                "name": "Compile per iteration",
                "time": "O(n*(p+m))",
                "space": "O(p)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "io-in-loop": {
        "name": "I/O candidate in a loop",
        "category": "concurrency",
        "kind": "algorithm",
        "ways": [
            {
                "id": "batch-query",
                "name": "Batch query / bulk I/O",
                "time": "Depends on batch size and service limits",
                "space": "O(n)",
                "rank": 1,
                "tip": "Use WHERE IN (...) / bulk API / batch fetch instead of per-item queries",
            },
            {
                "id": "loop-query",
                "name": "Per-item I/O candidate",
                "time": "Count operations at the receiver",
                "space": "O(1)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "unremoved-event-listener": {
        "name": "addEventListener without paired removeEventListener (memory leak)",
        "category": "concurrency",
        "kind": "idiom",
        "ways": [
            {
                "id": "with-cleanup",
                "name": "useEffect cleanup / removeEventListener",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": "Return a cleanup function from useEffect: `useEffect(() => { window.addEventListener('x', h); return () => window.removeEventListener('x', h); }, [])`. For class components, pair in componentWillUnmount.",
            },
            {
                "id": "no-cleanup",
                "name": "addEventListener with no cleanup",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "dangerous-eval": {
        "name": "Dynamic execution sink (eval / exec / new Function)",
        "category": "error-handling",
        "kind": "idiom",
        "ways": [
            {
                "id": "narrow-or-remove",
                "name": "Use a parser / template / safer dispatch",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": "Prefer ast.literal_eval, JSON.parse, a real template engine, or a switch/dispatch dict over arbitrary-string execution. Tightens CSP; eliminates injection surface.",
            },
            {
                "id": "eval-or-exec",
                "name": "eval / exec / new Function with dynamic input",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "useeffect-missing-deps": {
        "name": "React useEffect without dependency array",
        "category": "concurrency",
        "kind": "idiom",
        "ways": [
            {
                "id": "with-deps",
                "name": "useEffect with explicit dep array",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": "Add the dependency array as the second argument: `useEffect(() => {...}, [deps])`. Use `[]` for mount-only effects.",
            },
            {
                "id": "no-deps-array",
                "name": "useEffect without deps (runs every render)",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "chained-collection-walk": {
        "name": "Chained collection walk (filter+find / map+find / filter+length)",
        "category": "collections",
        "kind": "idiom",
        "ways": [
            {
                "id": "single-pass",
                "name": "Single-pass equivalent (.find / .some / .every)",
                "time": "O(n) with early exit",
                "space": "O(1)",
                "rank": 1,
                "tip": "Combine the predicates: `.find(x => predA(x) && predB(x))` instead of `.filter(predA).find(predB)`. Use `.some()` instead of `.filter().length > 0`.",
            },
            {
                "id": "two-pass-walk",
                "name": "Filter+find / map+find chain",
                "time": "O(n) twice",
                "space": "O(n)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "defer-in-loop": {
        "name": "Go defer inside loop accumulates per-iteration",
        "category": "concurrency",
        "kind": "algorithm",
        "ways": [
            {
                "id": "extract-helper",
                "name": "Extract loop body to a function",
                "time": "O(1) per call",
                "space": "O(1)",
                "rank": 1,
                "tip": "Move the body into a small helper so each iteration's `defer` fires when the helper returns. Or close resources explicitly at the end of the loop.",
            },
            {
                "id": "loop-defer",
                "name": "defer inside for/range body",
                "time": "O(n) live deferrals",
                "space": "O(n)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "spread-accumulator": {
        "name": "Spread accumulator in loop / reduce — O(n^2)",
        "category": "concurrency",
        "kind": "algorithm",
        "ways": [
            {
                "id": "mutate-in-place",
                "name": ".push() / Object.assign() / .set()",
                "time": "O(n)",
                "space": "O(n)",
                "rank": 1,
                "tip": "Mutate the accumulator: `acc.push(x)` instead of `acc = [...acc, x]`. For Map/Set use the typed collection.",
            },
            {
                "id": "spread-rebind",
                "name": "Spread + re-assign accumulator",
                "time": "O(n^2)",
                "space": "O(n)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "broad-except-swallow": {
        "name": "Broad exception recovery needs review",
        "category": "error-handling",
        "kind": "idiom",
        "ways": [
            {
                "id": "narrow-or-reraise",
                "name": "Narrow the catch or preserve the failure",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": "Review the recovery contract. Narrow the catch, re-raise, or return explicit failure evidence; logging alone does not prove recovery is correct.",
            },
            {
                "id": "swallow-exception",
                "name": "except Exception: pass",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "async-blocking-sleep": {
        "name": "Blocking call inside async function (event-loop stall)",
        "category": "concurrency",
        "kind": "algorithm",
        "ways": [
            {
                "id": "await-asyncio-sleep",
                "name": "await asyncio.sleep / async client",
                "time": "non-blocking",
                "space": "O(1)",
                "rank": 1,
                "tip": "Replace `time.sleep(n)` with `await asyncio.sleep(n)`; use httpx.AsyncClient / aiohttp instead of requests; use an async DB driver (asyncpg / aiomysql).",
            },
            {
                "id": "blocking-call-in-async",
                "name": "Blocking call inside async function",
                "time": "stalls event loop O(call latency)",
                "space": "O(1)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "async-fire-and-forget-task": {
        "name": "asyncio.create_task() whose return value is discarded",
        "category": "concurrency",
        "kind": "algorithm",
        "ways": [
            {
                "id": "store-task-reference",
                "name": "Store the task in a long-lived collection",
                "time": "n/a",
                "space": "O(N tasks)",
                "rank": 1,
                "tip": "Capture the task: `tasks.append(asyncio.create_task(coro()))` and `await asyncio.gather(*tasks)` later. Or `await asyncio.create_task(coro())` directly for fire-and-await.",
            },
            {
                "id": "leaked-asyncio-task",
                "name": "Leaked asyncio.create_task — gc may discard before completion",
                "time": "n/a",
                "space": "O(1) — task object eligible for gc",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "async-nested-run": {
        "name": "asyncio.run() invoked inside an async function",
        "category": "concurrency",
        "kind": "algorithm",
        "ways": [
            {
                "id": "await-the-coroutine",
                "name": "await the coroutine directly",
                "time": "non-blocking",
                "space": "O(1)",
                "rank": 1,
                "tip": "Replace `asyncio.run(coro())` with `await coro()` — you're already inside an event loop.",
            },
            {
                "id": "asyncio-run-in-async",
                "name": "asyncio.run inside async — RuntimeError at runtime",
                "time": "raises immediately",
                "space": "n/a",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "serial-await-loop": {
        "name": "Review serial await in a for-of loop",
        "category": "concurrency",
        "kind": "algorithm",
        "ways": [
            {
                "id": "promise-all",
                "name": "Promise.all for independent work",
                "time": "O(n) setup, elapsed time depends on concurrency limits",
                "space": "O(n)",
                "rank": 1,
                "tip": (
                    "Keep the loop if effect order matters or failure must stop later work. "
                    "For independent calls, limit concurrency and preserve callback arguments. "
                    "Promise.all does not cancel started work."
                ),
            },
            {
                "id": "for-of-await",
                "name": "Serial await in for-of",
                "time": "sum of iteration times",
                "space": "O(1)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "list-prepend": {
        "name": "List prepend / front-removal in loop",
        "category": "collections",
        "kind": "algorithm",
        "ways": [
            {
                "id": "deque-ops",
                "name": "Deque / append+reverse",
                "time": "O(1) per op",
                "space": "O(n)",
                "rank": 1,
                "tip": "Use collections.deque / ArrayDeque / append+reverse instead of insert(0,x)",
            },
            {
                "id": "insert-front",
                "name": "Insert/remove at front",
                "time": "O(n) per op",
                "space": "O(n)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "sort-to-select": {
        "name": "Sort to select min/max/top-k",
        "category": "ordering",
        "kind": "algorithm",
        "ways": [
            {
                "id": "direct-select",
                "name": "Direct min/max or heap",
                "time": "O(n) or O(n log k)",
                "space": "O(1) or O(k)",
                "rank": 1,
                "tip": _SORT_REVIEW,
            },
            {
                "id": "full-sort",
                "name": "Full sort then subscript",
                "time": "O(n log n)",
                "space": "O(n)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "loop-lookup": {
        "name": "Repeated collection lookup in loop",
        "category": "collections",
        "kind": "algorithm",
        "ways": [
            {
                "id": "set-prebuilt",
                "name": "Pre-built set/dict",
                "time": "O(1) per lookup",
                "space": "O(m)",
                "rank": 1,
                "tip": "Build a set/dict from the lookup collection once, then use O(1) membership",
            },
            {
                "id": "method-scan",
                "name": ".index()/.contains() in loop",
                "time": "O(m) per lookup",
                "space": "O(1)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "branching-recursion": {
        "name": "Review repeated work in recursive calls",
        "category": "math",
        "kind": "algorithm",
        "ways": [
            {
                "id": "memoized",
                "name": "Memoization for overlapping subproblems",
                "time": "depends on distinct states and work per state",
                "space": "retained keys and results",
                "rank": 1,
                "tip": _MEMO_REVIEW,
            },
            {
                "id": "naive-branching",
                "name": "Multiple recursive call sites",
                "time": "depends on the calls actually executed",
                "space": "depends on recursion depth and live data",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "quadratic-string": {
        "name": "Review repeated string appends",
        "category": "string",
        "kind": "algorithm",
        "ways": [
            {
                "id": "join-parts",
                "name": "Collect + join",
                "time": "O(parts + output length) for one join of strings",
                "space": "Include retained parts and the final string",
                "rank": 1,
                "tip": _BUILD_REVIEW,
            },
            {
                "id": "augment-concat",
                "name": "str += in loop",
                "time": "Depends on how often the runtime copies prior text",
                "space": "Depends on buffer growth and retained prefixes",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    "loop-invariant-call": {
        "name": "Potentially repeated work in a loop",
        "category": "collections",
        "kind": "algorithm",
        "ways": [
            {
                "id": "hoisted",
                "name": "Call hoisted before loop",
                "time": "O(1) per iter",
                "space": "O(1)",
                "rank": 1,
                "tip": _HOIST_REVIEW,
            },
            {
                "id": "repeated-call",
                "name": "Repeated call per iteration",
                "time": "O(f(x)) per iter",
                "space": "O(1)",
                "rank": 10,
                "tip": "",
            },
        ],
    },
    # -------------------------------------------------------------------
    # agent-opt family (super-optimizer P1). These tasks are NOT algorithm
    # detectors run by ``roam math`` — they classify weak vs strong roam
    # ENVELOPE / TOOL-DESCRIPTION shape per the agi-in-md LAWs (AGENTS.md
    # § Quality discipline). Their detectors live in ``src/roam/agent_opt.py``
    # (own registry — they read MCP descriptions / CLI envelopes, not the DB,
    # so they violate the ``_DETECTOR_REGISTRY`` "(conn) -> [] on empty corpus"
    # contract and stay out of it). The ``family`` tag is the surface
    # selector: ``roam agent-opt --list-tasks`` filters CATALOG by it, and
    # the math invariants (``_MATH_DETECTORS`` <-> CATALOG) are family-scoped
    # to ``family != "agent-opt"``. ``time``/``space`` are N/A for a
    # contract-shape task; the rank carries the weak/strong signal.
    "tool-description-declarative": {
        "name": "MCP tool-description voice",
        "category": "agent-contract",
        "kind": "envelope-contract",
        "family": "agent-opt",
        "ways": [
            {
                "id": "imperative-identity",
                "name": "Imperative or identity-first description",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": (
                    "Open with a verb or an identity noun (LAW 2/11): "
                    "'Detect ...', 'Score ...', 'Pre-change safety gate ...'. "
                    "Identity activates the right consumption pattern."
                ),
            },
            {
                "id": "declarative-opening",
                "name": "Declarative description",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": "Opens with This/Returns/Provides/Shows/Displays — describes rather than directs.",
            },
        ],
    },
    "weak-verdict": {
        "name": "Standalone summary verdict",
        "category": "agent-contract",
        "kind": "envelope-contract",
        "family": "agent-opt",
        "ways": [
            {
                "id": "standalone-verdict",
                "name": "Self-contained verdict (count + concrete noun)",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": (
                    "Make the verdict work without any other field (LAW 6): "
                    "'Healthy 82/100 with 3 cycles' — an agent that reads only "
                    "the verdict still acts correctly."
                ),
            },
            {
                "id": "non-standalone-verdict",
                "name": "Non-standalone verdict",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": "Empty, 'see details', 'completed'/'done'/'ok', ends in ':', or < 4 words with no number.",
            },
        ],
    },
    "missing-next-command": {
        "name": "Executable next command",
        "category": "agent-contract",
        "kind": "envelope-contract",
        "family": "agent-opt",
        "ways": [
            {
                "id": "executable-next-command",
                "name": "Literal copy-paste `roam <cmd>` follow-up",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": (
                    "Every next_commands entry is a runnable 'roam <subcommand>' "
                    "that resolves to a real command (CONSTRAINT 12)."
                ),
            },
            {
                "id": "no-next-command",
                "name": "Missing or non-executable next command",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": "Findings present but next_commands empty, or an entry that isn't a runnable 'roam <cmd>'.",
            },
        ],
    },
    "silent-degraded-state": {
        "name": "Honest degraded-state disclosure",
        "category": "agent-contract",
        "kind": "envelope-contract",
        "family": "agent-opt",
        "ways": [
            {
                "id": "honest-disclosure",
                "name": "partial_success + named failures",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": (
                    "Set summary.partial_success: true and name the failed "
                    "subcommands/detectors whenever any check failed or did not "
                    "run (Pattern 2). Make absent state explicit, never silent SAFE."
                ),
            },
            {
                "id": "silent-fallback",
                "name": "Silent fallback on failure",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": "Reports clean/SAFE while an inner field (error, failed count, warnings) signals failure.",
            },
        ],
    },
    "large-envelope-no-handle": {
        "name": "Bounded large-payload response",
        "category": "agent-contract",
        "kind": "envelope-contract",
        "family": "agent-opt",
        "ways": [
            {
                "id": "handle-or-file",
                "name": "Handle or file-write for large payloads",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": (
                    "Return a handle_id (auto-handle pattern) or write to an "
                    "output_file and return a tiny envelope when the payload "
                    "exceeds ~20K tokens (Pattern 6)."
                ),
            },
            {
                "id": "inline-large-payload",
                "name": "Inlined large payload",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": "Inlines a >20K-token payload with no handle_id / output_file.",
            },
        ],
    },
    "abstract-fact": {
        "name": "Concrete-noun-anchored fact",
        "category": "agent-contract",
        "kind": "envelope-contract",
        "family": "agent-opt",
        "ways": [
            {
                "id": "concrete-noun-anchored",
                "name": "Concrete-noun terminal",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": (
                    "End each agent_contract fact on a concrete-noun terminal "
                    "(LAW 4): 'useThemeClasses has 528 callers' — concrete nouns "
                    "activate analytical processing."
                ),
            },
            {
                "id": "abstract-fact",
                "name": "Abstract terminal token",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": "Fact ends on a bare adjective / abstract token ('5 critical') — activates summary mode.",
            },
        ],
    },
    "parameter-name-drift": {
        "name": "Canonical MCP parameter name",
        "category": "agent-contract",
        "kind": "envelope-contract",
        "family": "agent-opt",
        "ways": [
            {
                "id": "canonical-param-name",
                "name": "Canonical parameter name",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": (
                    "Declare the canonical param name (path / name / query / "
                    "input_path) so the _PARAM_ALIASES table normalizes callers "
                    "(Pattern 3b cross-MCP parameter divergence)."
                ),
            },
            {
                "id": "legacy-param-name",
                "name": "Legacy alias as declared name",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": "Declares a legacy alias (file / filename / pattern / rules_file / ...) as the wrapper's param.",
            },
        ],
    },
    # observability-opt family (super-optimizer P2). Like agent-opt, these are
    # NOT algorithm tasks: the ``family`` tag keeps them out of the math
    # invariants (which now scope to tasks WITHOUT a family tag) and routes the
    # surface selector. Detectors live in ``roam.observability_opt`` in a
    # family-local registry. ``time``/``space`` are N/A for a diagnosability
    # task; "weak way" is encoded as the high-rank way.
    "print-debug-leftover": {
        "name": "Raw print candidate in source",
        "category": "observability",
        "kind": "diagnosability",
        "family": "observability-opt",
        "ways": [
            {
                "id": "structured-logger",
                "name": "Structured logger call",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": (
                    "Review the output contract first. Keep intentional CLI output; "
                    "route diagnostic messages through the module logger "
                    "(logger.debug/info with context fields) when leveled, "
                    "filterable logs are appropriate."
                ),
            },
            {
                "id": "raw-debug-print",
                "name": "Raw debug print",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": (
                    "Inspect bare print()/console.log/dbg!/var_dump calls in non-test "
                    "source. They may be debug leftovers or intentional user-facing "
                    "output; the call alone does not establish a defect."
                ),
            },
        ],
    },
    # resilience family (super-optimizer P3). Same family-tag convention as
    # agent-opt + observability-opt: keeps these out of the math invariants
    # (which now scope to tasks WITHOUT a family tag) and routes the surface
    # selector. Detectors live in ``roam.resilience``. ``time``/``space`` are
    # N/A; the weak way is encoded as the high-rank way.
    "missing-timeout": {
        "name": "Network call without timeout",
        "category": "reliability",
        "kind": "reliability",
        "family": "resilience",
        "ways": [
            {
                "id": "explicit-timeout",
                "name": "Explicit per-call timeout",
                "time": "n/a",
                "space": "n/a",
                "rank": 1,
                "tip": (
                    "Pass an explicit timeout/deadline on every network call "
                    "(requests.get(url, timeout=5); fetch(url, {signal: "
                    "AbortSignal.timeout(5000)}); http.Client{Timeout: 5*time.Second}). "
                    "A slow remote then surfaces as a fast, retriable error "
                    "instead of a hung caller."
                ),
            },
            {
                "id": "no-explicit-timeout",
                "name": "Default-client / no-timeout call",
                "time": "n/a",
                "space": "n/a",
                "rank": 10,
                "tip": (
                    "Bare requests.get(url) / fetch(url) / http.Get(url) inherit "
                    "the language default (often: block forever or until socket "
                    "death). One unhealthy upstream then takes down the caller."
                ),
            },
        ],
    },
}


def get_task(task_id: str) -> dict | None:
    """Return a catalog entry by ID, or None."""
    return CATALOG.get(task_id)


def get_way(task_id: str, way_id: str) -> dict | None:
    """Return a specific way from a task."""
    task = CATALOG.get(task_id)
    if not task:
        return None
    for w in task["ways"]:
        if w["id"] == way_id:
            return w
    return None


def best_way(task_id: str) -> dict | None:
    """Return the rank-1 way for a task."""
    task = CATALOG.get(task_id)
    if not task:
        return None
    for w in task["ways"]:
        if w["rank"] == 1:
            return w
    return task["ways"][0] if task["ways"] else None


# ---------------------------------------------------------------------------
# Language-aware tip overrides
# ---------------------------------------------------------------------------
# Key: (task_id, way_id) -> {language: tip_string}
# The "default" key is used when no language-specific tip exists.
# Languages not listed fall back to the way's static ``tip`` field,
# then to the "default" key here.
#
# Supported language keys match the ``files.language`` column values:
#   python, javascript, typescript, go, java, rust, ruby, c, cpp, php
# ---------------------------------------------------------------------------


def _review_tips(check: str, options: dict[str, str]) -> dict[str, str]:
    """Keep the same preconditions for the detected way and the alternative."""
    return {"default": check, **{lang: f"{check} {option}" for lang, option in options.items()}}


_BUILD_TIPS = _review_tips(
    _BUILD_REVIEW,
    {
        "python": "Compare ''.join(parts) for strings. Validate during collection if errors must stop reads.",
        "javascript": "Array.join('') treats null and undefined as empty strings. Check coercion.",
        "typescript": "Array.join('') treats null and undefined as empty strings. Check coercion.",
        "go": "Compare strings.Builder for a final string and include buffer growth.",
        "java": "Compare StringBuilder and include any required toString() snapshots.",
        "rust": "Compare String::push_str and count reallocations.",
        "ruby": "Compare Array#join with appending to a mutable string. Check aliases.",
        "c": "Check capacity, terminators and length arithmetic before appending to a buffer.",
        "cpp": "Compare std::string::append and reserve when the final length is known.",
        "php": "Measure implode including the memory for the parts array.",
    },
)


_POWER_TIPS = _review_tips(
    _POWER_REVIEW,
    {
        "python": "For integer inputs, ** keeps nonnegative powers exact. Negative powers can return floats.",
        "javascript": "Number powers can round. BigInt powers require nonnegative BigInt exponents.",
        "typescript": "Number powers can round. BigInt powers require nonnegative BigInt exponents.",
        "go": "math.Pow uses float64. Use checked integer arithmetic when the result must be exact.",
        "java": "Math.pow returns a double. Check BigInteger.pow for exact nonnegative integer powers.",
        "rust": "Check integer checked_pow with a nonnegative exponent and handle overflow.",
        "ruby": "Check the result type of Integer ** with negative exponents.",
        "c": "pow uses floating point. Check range before converting and verify integer precision.",
        "cpp": "std::pow with integer arguments uses floating point. Check exact integer requirements.",
        "php": "Verify whether ** produces an integer or float at the input bounds.",
    },
)

_GCD_TIPS = _review_tips(
    _GCD_REVIEW,
    {
        "python": "math.gcd returns a nonnegative integer, including zero for two zeros.",
        "javascript": "Keep safe integers or use BigInt consistently throughout the remainder loop.",
        "typescript": "Keep safe integers or use BigInt consistently throughout the remainder loop.",
        "go": "Check big.Int.GCD for magnitudes wider than the signed result type.",
        "java": "BigInteger.gcd handles magnitudes beyond the signed primitive range.",
        "rust": "Check unsigned_abs before a remainder loop on signed inputs.",
        "ruby": "Check Integer#gcd against the caller's zero policy.",
        "c": "Use Euclid on unsigned magnitudes. Avoid abs(INT_MIN) when its result cannot fit.",
        "cpp": "Use std::gcd only if both absolute values fit the common type.",
        "php": "Check integer bounds before taking absolute values in a remainder loop.",
    },
)

_REVERSE_TIPS = _review_tips(
    _REVERSE_REVIEW,
    {
        "python": "s[::-1] reverses code points in str. Segment first to preserve combining marks.",
        "javascript": "Array.from iterates code points. Consider Intl.Segmenter for user-visible clusters.",
        "typescript": "Array.from iterates code points. Consider Intl.Segmenter for user-visible clusters.",
        "go": "Reverse []rune for code points in valid UTF-8. Segment first to preserve clusters.",
        "java": "StringBuilder.reverse preserves valid surrogate pairs. Check combining marks separately.",
        "rust": "chars().rev() reverses Unicode scalar values. Segment first to preserve clusters.",
        "ruby": "For user-visible text, check String#grapheme_clusters before reversing.",
        "c": "Byte swaps can corrupt UTF-8. Decode before reversing code points.",
        "cpp": "std::reverse on a UTF-8 std::string reverses bytes. Decode before reversing code points.",
        "php": "strrev reverses bytes. Segment UTF-8 before reversing user-visible clusters.",
    },
)

_SORTING_TIPS = _review_tips(
    _SORTING_REVIEW,
    {
        "python": "sorted() copies the sequence. list.sort() changes it in place.",
        "javascript": "Array.prototype.sort() mutates the array. Supply a comparator for numeric order.",
        "typescript": "Array.prototype.sort() mutates the array. Supply a comparator for numeric order.",
        "go": "Check sort.SliceStable when equal records must keep their order.",
        "java": "Arrays.sort() for object arrays retains ties and mutates the input.",
        "rust": "Use slice.sort() for stable order and check whether a copy is needed.",
        "ruby": "Check tie order with Array#sort_by. Include source positions to break ties if required.",
        "c": "qsort mutates the array and leaves tie order unspecified.",
        "cpp": "Consider std::stable_sort when equal records must keep their order.",
        "php": "Check whether sorting must preserve array keys before choosing sort or asort.",
    },
)


_UNIQUE_TIPS = _review_tips(
    _UNIQUE_REVIEW,
    {
        "python": "dict.fromkeys keeps first occurrences for hashable values. True and 1 share a key.",
        "javascript": "Set keeps insertion order and compares objects by identity.",
        "typescript": "Set keeps insertion order and compares objects by identity.",
        "go": "For comparable keys, append first occurrences while tracking a map of seen keys.",
        "java": "LinkedHashSet preserves first occurrence order under equals and hashCode.",
        "rust": "Filter the input with HashSet::insert to keep first occurrences.",
        "ruby": "Check Array#uniq with a block selecting the intended key.",
        "c": "Track seen keys while emitting rows in input order. Match equality and hash functions.",
        "cpp": "For first occurrences, emit on successful unordered_set insertion.",
        "php": "array_unique uses string comparison by default. Check mixed types and preserved indices.",
    },
)

_EXTREMA_TIPS = _review_tips(
    _EXTREMA_REVIEW,
    {
        "python": "min and max return the first tied record. Supply default only if the caller expects it.",
        "javascript": "Prefer a single pass for large arrays. Spreading into Math.max can exceed argument limits.",
        "typescript": "Prefer a single pass for large arrays. Spreading into Math.max can exceed argument limits.",
        "go": "Guard empty slices before slices.Min or slices.Max.",
        "java": "Check Collections.min or Collections.max with the caller's comparator.",
        "rust": "Iterator::min keeps the first tie and Iterator::max the last.",
        "ruby": "Check Enumerable#min_by or max_by with the caller's key.",
        "c": "Seed from the first valid element after checking the length.",
        "cpp": "std::min_element and std::max_element return end on empty ranges.",
        "php": "Guard empty arrays and compare mixed types before using min or max.",
    },
)

_SUM_TIPS = _review_tips(
    _SUM_REVIEW,
    {
        "python": "Compare sum and math.fsum for float cancellation. Check exact decimal requirements separately.",
        "javascript": "Pass a compatible seed to reduce and check skipped array holes.",
        "typescript": "Pass a compatible seed to reduce and check skipped array holes.",
        "go": "Keep a single pass with an explicit accumulator type. Check overflow.",
        "java": "Check overflow before mapToInt().sum(). Parallel reduction requires associativity.",
        "rust": "Use fold for an explicit seed. Check overflow behavior.",
        "ruby": "Compare Enumerable#sum and reduce on cancelling floats.",
        "c": "Check intermediate range and signed overflow before changing the loop.",
        "cpp": "The initial value sets the accumulator type in std::accumulate. Compare 0 with 0.0.",
        "php": "Pass an explicit seed to array_reduce and check conversions of numeric strings.",
    },
)

_GROUP_TIPS = _review_tips(
    _GROUP_REVIEW,
    {
        "python": "defaultdict(list) collects all matches. itertools.groupby only combines adjacent keys.",
        "javascript": "Use Map for first-seen group order and check object identity.",
        "typescript": "Use Map for first-seen group order and check object identity.",
        "go": "Track first-seen keys separately when iterating map buckets.",
        "java": "For ordered streams, consider groupingBy with a LinkedHashMap supplier. Check null keys.",
        "rust": "Track first-seen keys alongside HashMap buckets when output order matters.",
        "ruby": "Check Enumerable#group_by with the intended key.",
        "c": "Keep each bucket in input order and track key order separately.",
        "cpp": "Keep first-seen keys alongside unordered_map buckets when output order matters.",
        "php": "Check array-key conversion before grouping numeric strings with integers.",
    },
)


_MEMO_TIPS = {
    "default": _MEMO_REVIEW,
    **{
        lang: f"{_MEMO_REVIEW} If appropriate, bound the lifetime of {tool}."
        for lang, tool in {
            "python": "functools.lru_cache",
            "javascript": "a Map",
            "typescript": "a Map",
            "go": "a map[K]V",
            "java": "a HashMap",
            "rust": "a HashMap",
            "ruby": "a Hash",
            "c": "a lookup table",
            "cpp": "a std::unordered_map",
            "php": "a memo table",
        }.items()
    },
}

_JOIN_TIPS = {
    "default": _JOIN_REVIEW,
    "python": "Use a set for existence, setdefault for first match, or ordered lists per key for all z pairs.",
    **{
        lang: f"{_JOIN_REVIEW} Check key equality and memory before indexing with {tool}."
        for lang, tool in {
            "javascript": "a Map",
            "typescript": "a Map",
            "go": "a map",
            "java": "a HashMap",
            "rust": "a HashMap",
            "ruby": "a Hash",
            "c": "a hash table",
            "cpp": "std::unordered_map",
            "php": "an associative array",
        }.items()
    },
}
_SORT_TIPS = {
    "default": _SORT_REVIEW,
    **{
        lang: f"{_SORT_REVIEW} Compare {tool} for the requested ranks."
        for lang, tool in {
            "python": "min/max or heapq",
            "javascript": "a single pass using the same comparator",
            "typescript": "a single pass using the same comparator",
            "go": "a single pass or container/heap",
            "java": "Collections.min/max or PriorityQueue",
            "rust": "Iterator::min_by/max_by or BinaryHeap",
            "ruby": "min_by/max_by",
            "c": "a single pass with the original comparator",
            "cpp": "std::min_element or std::partial_sort",
            "php": "a single pass using the same comparator",
        }.items()
    },
}
_HOIST_TIPS = {
    "default": _HOIST_REVIEW,
    **{
        lang: f"{_HOIST_REVIEW} Check zero iterations, skipped branches and {risk}."
        for lang, risk in {
            "python": "stream reads or mutable results",
            "javascript": "shared objects or promises",
            "typescript": "shared objects or promises",
            "go": "shared slices or channel reads",
            "java": "object identity or mutable state",
            "rust": "borrow lifetimes and drop order",
            "ruby": "shared mutable objects",
            "c": "pointer aliases and resource lifetime",
            "cpp": "reference lifetimes and destructor order",
            "php": "references and shared objects",
        }.items()
    },
}


_LANGUAGE_TIPS: dict[tuple[str, str], dict[str, str]] = {
    # -- sorting --
    ("sorting", "builtin-sort"): _SORTING_TIPS,
    # -- search-sorted --
    ("search-sorted", "binary-search"): {
        "default": "Use binary search on sorted data",
        "python": "Use bisect.bisect_left() / bisect.insort()",
        "javascript": "Implement binary search or use lodash _.sortedIndex()",
        "typescript": "Implement binary search or use lodash _.sortedIndex()",
        "go": "Use sort.Search() or slices.BinarySearch()",
        "java": "Use Arrays.binarySearch() or Collections.binarySearch()",
        "rust": "Use .binary_search() on sorted slices",
        "ruby": "Use Array#bsearch",
        "c": "Use bsearch() from <stdlib.h>",
        "cpp": "Use std::lower_bound() / std::binary_search()",
        "php": "Implement binary search (no built-in)",
    },
    # -- membership --
    ("membership", "set-lookup"): {
        "default": "Convert to a set/hash for O(1) lookups",
        "python": "Convert to set() for repeated lookups",
        "javascript": "Use Set or Map for O(1) lookups",
        "typescript": "Use Set<T> or Map<K,V> for O(1) lookups",
        "go": "Use map[T]bool or map[T]struct{} for O(1) lookups",
        "java": "Use HashSet<T> or HashMap<K,V> for O(1) lookups",
        "rust": "Use HashSet<T> or HashMap<K,V> for O(1) lookups",
        "ruby": "Use Set or Hash for O(1) lookups",
        "c": "Use a hash table for O(1) lookups",
        "cpp": "Use std::unordered_set or std::unordered_map",
        "php": "Use array keys or SplObjectStorage for O(1) lookups",
    },
    # -- string-concat --
    ("string-concat", "join-builder"): _BUILD_TIPS,
    # -- unique --
    ("unique", "set-dedup"): _UNIQUE_TIPS,
    # -- max-min --
    ("max-min", "builtin-minmax"): _EXTREMA_TIPS,
    # -- accumulation --
    ("accumulation", "builtin-sum"): _SUM_TIPS,
    # -- fibonacci / memoization --
    ("fibonacci", "iterative-fib"): {
        "default": "Use iterative loop or add memoization",
        "python": "Use iterative loop or @functools.lru_cache / @functools.cache",
        "javascript": "Use iterative loop or a Map-based memo wrapper",
        "typescript": "Use iterative loop or a Map-based memo wrapper",
        "go": "Use iterative loop or a map[int]int memo table",
        "java": "Use iterative loop or a HashMap<Integer,Long> memo",
        "rust": "Use iterative loop or a HashMap<u64,u64> memo",
        "ruby": "Use iterative loop or a Hash-based memo",
        "c": "Use iterative loop or a memo array",
        "cpp": "Use iterative loop or std::unordered_map memo",
        "php": "Use iterative loop or a static array memo",
    },
    # -- manual-power --
    ("manual-power", "builtin-pow"): _POWER_TIPS,
    # -- manual-gcd --
    ("manual-gcd", "builtin-gcd"): _GCD_TIPS,
    # -- groupby --
    ("groupby", "defaultdict-groupby"): _GROUP_TIPS,
    # -- nested-lookup --
    ("nested-lookup", "hash-join"): _JOIN_TIPS,
    # -- string-reverse --
    ("string-reverse", "builtin-reverse"): _REVERSE_TIPS,
    # -- matrix-mult --
    ("matrix-mult", "blas-mult"): {
        "default": "Compare a matrix library on representative shapes including conversion costs.",
        "python": "Use numpy.dot() / np.matmul() / @ operator",
        "javascript": "Use a library like mathjs or gpu.js",
        "typescript": "Use a library like mathjs or gpu.js",
        "go": "Use gonum/mat for optimized matrix operations",
        "java": "Use Apache Commons Math or EJML",
        "rust": "Use nalgebra or ndarray crate",
        "ruby": "Use numo-narray or matrix gem",
        "c": "Use BLAS/LAPACK (cblas_dgemm)",
        "cpp": "Use Eigen or BLAS/LAPACK",
        "php": "Use a math extension or offload to native code",
    },
    # -- busy-wait --
    ("busy-wait", "event-wait"): {
        "default": "Use an event/condition variable instead of polling",
        "python": "Use threading.Event / asyncio.Event / select()",
        "javascript": "Use Promise / EventEmitter / await",
        "typescript": "Use Promise / EventEmitter / await",
        "go": "Use chan / sync.Cond / select {}",
        "java": "Use CompletableFuture / CountDownLatch / wait()/notify()",
        "rust": "Use std::sync::Condvar or tokio::sync::Notify",
        "ruby": "Use ConditionVariable / Queue",
        "c": "Use pthread_cond_wait() or select()/poll()",
        "cpp": "Use std::condition_variable or std::future",
        "php": "Use pcntl_signal or an event loop library",
    },
    # -- regex-in-loop --
    ("regex-in-loop", "precompiled"): {
        "default": "Compile the regex once outside the loop",
        "python": "Compile once with re.compile() outside the loop",
        "javascript": "Create new RegExp() once outside the loop",
        "typescript": "Create new RegExp() once outside the loop",
        "go": "Use regexp.MustCompile() once outside the loop",
        "java": "Use Pattern.compile() once outside the loop",
        "rust": "Use Regex::new() once or lazy_static!/once_cell",
        "ruby": "Define the Regexp literal once outside the loop",
        "c": "Use regcomp() once outside the loop",
        "cpp": "Use std::regex once outside the loop",
        "php": "Store the pattern in a variable; preg functions auto-cache",
    },
    # -- io-in-loop --
    ("io-in-loop", "batch-query"): {
        "default": "Use WHERE IN / bulk API / batch fetch instead of per-item queries",
        "python": "Use WHERE IN (...) / executemany() / bulk API",
        "javascript": "Use Promise.all() / bulk fetch / WHERE IN (...)",
        "typescript": "Use Promise.all() / bulk fetch / WHERE IN (...)",
        "go": "Use batch query with IN clause / bulk API",
        "java": "Use batch JDBC / JPA @EntityGraph / WHERE IN (...)",
        "rust": "Use batch query with IN clause / bulk API",
        "ruby": "Use .where(id: ids) / includes() / preload()",
        "c": "Use batch query with IN clause",
        "cpp": "Use batch query with IN clause / bulk API",
        "php": "Use whereIn() / eager loading / batch query",
    },
    # -- list-prepend --
    ("list-prepend", "deque-ops"): {
        "default": "Use a deque or append+reverse instead of insert at front",
        "python": "Use collections.deque for O(1) appendleft/popleft",
        "javascript": "Consider a linked list or reverse after push (Array.shift is O(n))",
        "typescript": "Consider a linked list or reverse after push (Array.shift is O(n))",
        "go": "Use container/list for O(1) front operations",
        "java": "Use ArrayDeque or LinkedList for O(1) front operations",
        "rust": "Use VecDeque for O(1) push_front/pop_front",
        "ruby": "Use Array#push + Array#reverse, or a linked list",
        "c": "Use a doubly-linked list for O(1) front operations",
        "cpp": "Use std::deque for O(1) front operations",
        "php": "Use SplDoublyLinkedList for O(1) front operations",
    },
    # -- sort-to-select --
    ("sort-to-select", "direct-select"): _SORT_TIPS,
    # -- loop-lookup --
    ("loop-lookup", "set-prebuilt"): {
        "default": "Build a set/dict from the lookup collection once, then use O(1) membership",
        "python": "Build a set/dict from the lookup collection for O(1) membership",
        "javascript": "Build a Set/Map from the lookup collection for O(1) membership",
        "typescript": "Build a Set/Map from the lookup collection for O(1) membership",
        "go": "Build a map from the lookup collection for O(1) membership",
        "java": "Build a HashSet/HashMap from the lookup collection for O(1) membership",
        "rust": "Build a HashSet/HashMap from the lookup collection for O(1) membership",
        "ruby": "Build a Set/Hash from the lookup collection for O(1) membership",
        "c": "Build a hash table from the lookup collection",
        "cpp": "Build an unordered_set/unordered_map from the lookup collection",
        "php": "Use array_flip() + isset() for O(1) membership",
    },
    # -- branching-recursion --
    ("branching-recursion", "memoized"): _MEMO_TIPS,
    # -- quadratic-string --
    ("quadratic-string", "join-parts"): _BUILD_TIPS,
    # -- loop-invariant-call --
    ("loop-invariant-call", "hoisted"): _HOIST_TIPS,
    # -- sorting (anti-pattern) --
    ("sorting", "manual-sort"): _SORTING_TIPS,
    # -- search-sorted (anti-pattern) --
    ("search-sorted", "linear-scan"): {
        "default": "Use binary search instead of linear scan on sorted data",
        "python": "Use bisect.bisect_left() instead of scanning the sorted list",
        "javascript": "Implement binary search or use lodash _.sortedIndex()",
        "typescript": "Implement binary search or use lodash _.sortedIndex()",
        "go": "Use sort.Search() or slices.BinarySearch()",
        "java": "Use Arrays.binarySearch() or Collections.binarySearch()",
        "rust": "Use .binary_search() on the sorted slice",
        "ruby": "Use Array#bsearch on the sorted array",
        "c": "Use bsearch() from <stdlib.h>",
        "cpp": "Use std::lower_bound() or std::binary_search()",
        "php": "Implement binary search instead of linear scan",
    },
    # -- membership (anti-pattern) --
    ("membership", "list-scan"): {
        "default": "Convert to a set/hash for O(1) lookups instead of scanning a list",
        "python": "Convert to set() for O(1) membership instead of scanning a list",
        "javascript": "Use a Set or Map for O(1) lookups instead of Array.includes()",
        "typescript": "Use Set<T> or Map<K,V> instead of Array.includes()",
        "go": "Use map[T]bool for O(1) lookups instead of ranging over a slice",
        "java": "Use HashSet<T> for O(1) lookups instead of List.contains()",
        "rust": "Use HashSet<T> for O(1) lookups instead of .contains() on Vec",
        "ruby": "Use a Set or Hash for O(1) lookups instead of Array#include?",
        "c": "Use a hash table for O(1) lookups instead of linear scan",
        "cpp": "Use std::unordered_set instead of std::find on a vector",
        "php": "Use array_flip() + isset() instead of in_array()",
    },
    # -- string-concat (anti-pattern) --
    ("string-concat", "loop-concat"): _BUILD_TIPS,
    # -- unique (anti-pattern) --
    ("unique", "nested-dedup"): _UNIQUE_TIPS,
    # -- max-min (anti-pattern) --
    ("max-min", "manual-loop"): _EXTREMA_TIPS,
    # -- accumulation (anti-pattern) --
    ("accumulation", "manual-sum"): _SUM_TIPS,
    # -- fibonacci (anti-pattern) --
    ("fibonacci", "naive-recursive"): {
        "default": "Add memoization or convert to an iterative approach",
        "python": "Add @functools.lru_cache or convert to an iterative loop",
        "javascript": "Add a Map-based memo or convert to an iterative loop",
        "typescript": "Add a Map-based memo or convert to an iterative loop",
        "go": "Add a map[int]int memo table or convert to an iterative loop",
        "java": "Add a HashMap<Integer,Long> memo or convert to an iterative loop",
        "rust": "Add a HashMap<u64,u64> memo or convert to an iterative loop",
        "ruby": "Add a Hash-based memo or convert to an iterative loop",
        "c": "Add a memo array or convert to an iterative loop",
        "cpp": "Add std::unordered_map memo or convert to an iterative loop",
        "php": "Add a static array memo or convert to an iterative loop",
    },
    # -- manual-power (anti-pattern) --
    ("manual-power", "loop-multiply"): _POWER_TIPS,
    # -- manual-gcd (anti-pattern) --
    ("manual-gcd", "manual-gcd"): _GCD_TIPS,
    # -- groupby (anti-pattern) --
    ("groupby", "manual-check"): _GROUP_TIPS,
    # -- nested-lookup (anti-pattern) --
    ("nested-lookup", "nested-iteration"): _JOIN_TIPS,
    # -- string-reverse (anti-pattern) --
    ("string-reverse", "manual-reverse"): _REVERSE_TIPS,
    # -- matrix-mult (anti-pattern) --
    ("matrix-mult", "naive-triple"): {
        "default": "Use an optimized matrix library instead of a naive triple loop",
        "python": "Use numpy.dot() / np.matmul() / @ operator instead of triple loops",
        "javascript": "Use a library like mathjs or gpu.js instead of triple loops",
        "typescript": "Use a library like mathjs or gpu.js instead of triple loops",
        "go": "Use gonum/mat instead of triple loops",
        "java": "Use Apache Commons Math or EJML instead of triple loops",
        "rust": "Use nalgebra or ndarray crate instead of triple loops",
        "ruby": "Use numo-narray or the matrix gem instead of triple loops",
        "c": "Use BLAS/LAPACK (cblas_dgemm) instead of triple loops",
        "cpp": "Use Eigen or BLAS/LAPACK instead of triple loops",
        "php": "Use a math extension or offload to native code",
    },
    # -- busy-wait (anti-pattern) --
    ("busy-wait", "sleep-loop"): {
        "default": "Use an event/condition variable instead of sleep-in-loop polling",
        "python": "Use threading.Event.wait() or asyncio.Event instead of sleep loop",
        "javascript": "Use Promise / await or EventEmitter instead of setTimeout loop",
        "typescript": "Use Promise / await or EventEmitter instead of setTimeout loop",
        "go": "Use chan / sync.Cond / select {} instead of time.Sleep loop",
        "java": "Use CountDownLatch / wait()/notify() instead of Thread.sleep loop",
        "rust": "Use std::sync::Condvar or tokio::sync::Notify instead of sleep loop",
        "ruby": "Use ConditionVariable / Queue instead of sleep loop",
        "c": "Use pthread_cond_wait() or select()/poll() instead of sleep loop",
        "cpp": "Use std::condition_variable instead of sleep loop",
        "php": "Use an event loop library instead of sleep() loop",
    },
    # -- regex-in-loop (anti-pattern) --
    ("regex-in-loop", "compile-per-iter"): {
        "default": "Compile the regex once outside the loop instead of per iteration",
        "python": "Move re.compile() outside the loop and reuse the compiled pattern",
        "javascript": "Create the RegExp once outside the loop",
        "typescript": "Create the RegExp once outside the loop",
        "go": "Move regexp.MustCompile() outside the loop",
        "java": "Move Pattern.compile() outside the loop",
        "rust": "Move Regex::new() outside the loop or use lazy_static!/once_cell",
        "ruby": "Define the Regexp literal once outside the loop",
        "c": "Move regcomp() outside the loop",
        "cpp": "Construct std::regex once outside the loop",
        "php": "Store the pattern in a variable; preg functions auto-cache",
    },
    # -- io-in-loop (anti-pattern) --
    ("io-in-loop", "loop-query"): {
        "default": "Use batch query / bulk I/O instead of per-item queries in a loop",
        "python": "Use WHERE IN (...) / executemany() instead of per-item queries",
        "javascript": "Use Promise.all() / bulk fetch instead of per-item queries",
        "typescript": "Use Promise.all() / bulk fetch instead of per-item queries",
        "go": "Use a batch query with IN clause instead of per-item queries",
        "java": "Use batch JDBC / JPA @EntityGraph instead of per-item queries",
        "rust": "Use a batch query with IN clause instead of per-item queries",
        "ruby": "Use .where(id: ids) / includes() instead of per-item queries",
        "c": "Use a batch query with IN clause instead of per-item queries",
        "cpp": "Use a batch query with IN clause instead of per-item queries",
        "php": "Use whereIn() / eager loading instead of per-item queries",
    },
    # -- list-prepend (anti-pattern) --
    ("list-prepend", "insert-front"): {
        "default": "Use a deque or append+reverse instead of insert/remove at front",
        "python": "Use collections.deque instead of list.insert(0, x)",
        "javascript": "Avoid Array.unshift(); use push + reverse or a linked list",
        "typescript": "Avoid Array.unshift(); use push + reverse or a linked list",
        "go": "Use container/list instead of prepending to a slice",
        "java": "Use ArrayDeque instead of ArrayList.add(0, x)",
        "rust": "Use VecDeque instead of Vec::insert(0, x)",
        "ruby": "Use push + reverse instead of Array#unshift in a loop",
        "c": "Use a doubly-linked list instead of memmove-based insert at front",
        "cpp": "Use std::deque instead of std::vector::insert at begin",
        "php": "Use SplDoublyLinkedList instead of array_unshift() in a loop",
    },
    # -- sort-to-select (anti-pattern) --
    ("sort-to-select", "full-sort"): _SORT_TIPS,
    # -- loop-lookup (anti-pattern) --
    ("loop-lookup", "method-scan"): {
        "default": "Pre-build a set/dict for O(1) lookup instead of scanning per iteration",
        "python": "Build a set/dict once instead of using .index()/.count() in a loop",
        "javascript": "Build a Set/Map once instead of using .indexOf()/.includes() in a loop",
        "typescript": "Build a Set/Map once instead of using .indexOf()/.includes() in a loop",
        "go": "Build a map once instead of ranging over the slice each iteration",
        "java": "Build a HashSet/HashMap once instead of .contains()/.indexOf() in a loop",
        "rust": "Build a HashSet/HashMap once instead of .contains()/.position() in a loop",
        "ruby": "Build a Set/Hash once instead of .include?/.index in a loop",
        "c": "Build a hash table once instead of linear search per iteration",
        "cpp": "Build an unordered_set/map once instead of std::find in a loop",
        "php": "Use array_flip()+isset() instead of in_array() in a loop",
    },
    # -- branching-recursion (anti-pattern) --
    ("branching-recursion", "naive-branching"): _MEMO_TIPS,
    # -- quadratic-string (anti-pattern) --
    ("quadratic-string", "augment-concat"): _BUILD_TIPS,
    # -- loop-invariant-call (anti-pattern) --
    ("loop-invariant-call", "repeated-call"): _HOIST_TIPS,
}


def get_tip(task_id: str, way_id: str, language: str | None = None) -> str:
    """Return the best tip for a task/way/language combination.

    Lookup order:
      1. ``_LANGUAGE_TIPS[(task_id, way_id)][language]``
      2. ``_LANGUAGE_TIPS[(task_id, way_id)]["default"]``
      3. The static ``tip`` field on the way entry in CATALOG
      4. ``""``
    """
    lang_key = (language or "").lower().strip()
    # Normalize common aliases
    if lang_key in ("ts", "tsx"):
        lang_key = "typescript"
    elif lang_key in ("js", "jsx"):
        lang_key = "javascript"
    elif lang_key in ("c++",):
        lang_key = "cpp"

    tips = _LANGUAGE_TIPS.get((task_id, way_id))
    if tips:
        if lang_key and lang_key in tips:
            return tips[lang_key]
        if "default" in tips:
            return tips["default"]

    # Fall back to static tip on the way entry
    way = get_way(task_id, way_id)
    if way and way.get("tip"):
        return way["tip"]
    return ""
