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
        "py-pop0-queue",
        "py-first-result",
        "js-json-deepclone",
        "repeated-lookup",
        "avoid-materialization",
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
    "accumulation": {
        "name": "Accumulate before or after rounding",
        "question": "Can regrouping or reordering terms change the final amount?",
        "example": "Use a cancelling pair and a half-unit boundary. Permute the terms and move one input by one unit.",
        "observe": "Compare integer minor units, sign, rounding stage and any intermediate amount visible to the caller.",
    },
    "membership": {
        "name": "Choose a membership rule",
        "question": "Is the accepted set defined by exact values or by prefixes?",
        "example": "Try a listed code, a longer code sharing its prefix, an unrelated code and a blank.",
        "observe": "Record the chosen branch and visible effects. A set lookup can change prefix semantics.",
    },
    "groupby": {
        "name": "Group records before filtering",
        "question": "Which fields keep groups separate, and when are zero totals or missing keys handled?",
        "example": "Repeat a key with equal and opposite amounts, then move one row to another group.",
        "observe": "Compare the rows emitted, refusal reasons and surviving totals for each key.",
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
                "time": "O(n log n)",
                "space": "O(n)",
                "rank": 1,
                "tip": "Use sorted() / list.sort() / Arrays.sort()",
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
                "time": "O(n)",
                "space": "O(n)",
                "rank": 1,
                "tip": "Collect parts in a list, join once at the end",
            },
            {
                "id": "loop-concat",
                "name": "Loop concatenation",
                "time": "O(n^2)",
                "space": "O(n)",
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
                "name": "Set-based dedup",
                "time": "O(n)",
                "space": "O(n)",
                "rank": 1,
                "tip": "Use set() / dict.fromkeys() / [...new Set(arr)]",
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
                "name": "Built-in max()/min()",
                "time": "O(n)",
                "space": "O(1)",
                "rank": 1,
                "tip": "Use max() / min() / Math.max() / Collections.max()",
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
                "time": "O(n)",
                "space": "O(1)",
                "rank": 1,
                "tip": "Use sum() / math.prod() / reduce() / stream().reduce()",
            },
            {
                "id": "manual-sum",
                "name": "Manual accumulator",
                "time": "O(n)",
                "space": "O(1)",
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
                "name": "Built-in pow()",
                "time": "O(log n)",
                "space": "O(1)",
                "rank": 1,
                "tip": "Use pow(base, exp, mod) / ** / Math.pow()",
            },
            {
                "id": "loop-multiply",
                "name": "Loop multiplication",
                "time": "O(n)",
                "space": "O(1)",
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
                "name": "Built-in math.gcd",
                "time": "O(log n)",
                "space": "O(1)",
                "rank": 1,
                "tip": "Use math.gcd() / BigInteger.gcd() / __gcd()",
            },
            {
                "id": "manual-gcd",
                "name": "Manual loop",
                "time": "O(n) worst case",
                "space": "O(1)",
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
                "name": "defaultdict / Collectors.groupingBy",
                "time": "O(n)",
                "space": "O(n)",
                "rank": 1,
                "tip": "Use defaultdict(list) / setdefault() / Collectors.groupingBy()",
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
                "name": "Built-in reverse/slice",
                "time": "O(n)",
                "space": "O(n)",
                "rank": 1,
                "tip": "Use s[::-1] / StringBuilder.reverse() / strings.Reverse()",
            },
            {
                "id": "manual-reverse",
                "name": "Manual char loop",
                "time": "O(n)",
                "space": "O(n)",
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
        "name": "Quadratic string building in loop",
        "category": "string",
        "kind": "algorithm",
        "ways": [
            {
                "id": "join-parts",
                "name": "Collect + join",
                "time": "O(n)",
                "space": "O(n)",
                "rank": 1,
                "tip": "Append parts to a list, then ''.join(parts) at the end",
            },
            {
                "id": "augment-concat",
                "name": "str += in loop",
                "time": "O(n^2)",
                "space": "O(n)",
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
    ("sorting", "builtin-sort"): {
        "default": "Use the language's built-in sort",
        "python": "Use sorted() or list.sort()",
        "javascript": "Use Array.prototype.sort()",
        "typescript": "Use Array.prototype.sort()",
        "go": "Use sort.Slice() or slices.Sort()",
        "java": "Use Arrays.sort() or Collections.sort()",
        "rust": "Use .sort() or .sort_unstable() on slices",
        "ruby": "Use Array#sort or Array#sort_by",
        "c": "Use qsort() from <stdlib.h>",
        "cpp": "Use std::sort() from <algorithm>",
        "php": "Use sort() / usort() / array_multisort()",
    },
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
    ("string-concat", "join-builder"): {
        "default": "Collect parts in a list, join once at the end",
        "python": "Collect parts in a list, then ''.join(parts)",
        "javascript": "Use Array.push() + Array.join(), or template literals",
        "typescript": "Use Array.push() + Array.join(), or template literals",
        "go": "Use strings.Builder for efficient concatenation",
        "java": "Use StringBuilder to collect parts",
        "rust": "Use String::push_str() or format!() / write!()",
        "ruby": "Use Array#join or StringIO",
        "c": "Pre-allocate buffer and use strncat() / memcpy()",
        "cpp": "Use std::ostringstream or reserve() + append()",
        "php": "Use implode() on an array of parts",
    },
    # -- unique --
    ("unique", "set-dedup"): {
        "default": "Use a set-based approach for deduplication",
        "python": "Use set() or dict.fromkeys() for dedup",
        "javascript": "Use [...new Set(arr)] for dedup",
        "typescript": "Use [...new Set(arr)] or Array.from(new Set(arr))",
        "go": "Use map[T]bool to track seen values",
        "java": "Use new ArrayList<>(new LinkedHashSet<>(list))",
        "rust": "Use HashSet to filter duplicates",
        "ruby": "Use Array#uniq",
        "c": "Use a hash set to track seen values",
        "cpp": "Use std::unordered_set to track seen values",
        "php": "Use array_unique()",
    },
    # -- max-min --
    ("max-min", "builtin-minmax"): {
        "default": "Use the language's built-in min/max",
        "python": "Use min() / max() built-ins",
        "javascript": "Use Math.min(...arr) / Math.max(...arr)",
        "typescript": "Use Math.min(...arr) / Math.max(...arr)",
        "go": "Use slices.Min() / slices.Max() (Go 1.21+) or a single pass",
        "java": "Use Collections.min() / Collections.max() or Stream.min()",
        "rust": "Use .iter().min() / .iter().max()",
        "ruby": "Use Enumerable#min / Enumerable#max",
        "c": "Use a single-pass loop (no built-in min/max for arrays)",
        "cpp": "Use std::min_element() / std::max_element()",
        "php": "Use min() / max()",
    },
    # -- accumulation --
    ("accumulation", "builtin-sum"): {
        "default": "Use the language's built-in sum/reduce",
        "python": "Use sum() / math.prod() / functools.reduce()",
        "javascript": "Use Array.prototype.reduce()",
        "typescript": "Use Array.prototype.reduce()",
        "go": "Use a single-pass loop (no built-in reduce)",
        "java": "Use stream().reduce() or stream().mapToInt().sum()",
        "rust": "Use .iter().sum() or .iter().fold()",
        "ruby": "Use Enumerable#sum or Enumerable#reduce",
        "c": "Use a single-pass loop",
        "cpp": "Use std::accumulate() from <numeric>",
        "php": "Use array_sum() or array_reduce()",
    },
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
    ("manual-power", "builtin-pow"): {
        "default": "Use the built-in power function",
        "python": "Use pow(base, exp, mod) or ** operator",
        "javascript": "Use Math.pow(base, exp) or ** operator",
        "typescript": "Use Math.pow(base, exp) or ** operator",
        "go": "Use math.Pow()",
        "java": "Use Math.pow() or BigInteger.modPow()",
        "rust": "Use .pow() or .checked_pow()",
        "ruby": "Use ** operator or Integer#pow",
        "c": "Use pow() from <math.h>",
        "cpp": "Use std::pow() from <cmath>",
        "php": "Use pow() or ** operator",
    },
    # -- manual-gcd --
    ("manual-gcd", "builtin-gcd"): {
        "default": "Use the language's built-in GCD",
        "python": "Use math.gcd()",
        "javascript": "Implement Euclidean algorithm (no built-in)",
        "typescript": "Implement Euclidean algorithm (no built-in)",
        "go": "Use big.Int.GCD() or implement Euclidean algorithm",
        "java": "Use BigInteger.gcd() or implement Euclidean algorithm",
        "rust": "Use num::integer::gcd from the num crate",
        "ruby": "Use Integer#gcd",
        "c": "Implement Euclidean algorithm or use __gcd()",
        "cpp": "Use std::gcd() from <numeric> (C++17)",
        "php": "Implement Euclidean algorithm (no built-in)",
    },
    # -- groupby --
    ("groupby", "defaultdict-groupby"): {
        "default": "Use a hash-map with default-list pattern for grouping",
        "python": "Use collections.defaultdict(list) or dict.setdefault()",
        "javascript": "Use Map or reduce() to group by key",
        "typescript": "Use Map<K, V[]> or reduce() to group by key",
        "go": "Use map[K][]V to group by key",
        "java": "Use Collectors.groupingBy() with Stream API",
        "rust": "Use HashMap<K, Vec<V>> or itertools group_by()",
        "ruby": "Use Enumerable#group_by",
        "c": "Use a hash table mapping keys to linked lists",
        "cpp": "Use std::unordered_map<K, std::vector<V>>",
        "php": "Use array grouping with foreach or array_reduce()",
    },
    # -- nested-lookup --
    ("nested-lookup", "hash-join"): _JOIN_TIPS,
    # -- string-reverse --
    ("string-reverse", "builtin-reverse"): {
        "default": "Use the language's built-in reverse",
        "python": "Use s[::-1] or ''.join(reversed(s))",
        "javascript": "Use s.split('').reverse().join('')",
        "typescript": "Use s.split('').reverse().join('')",
        "go": "Use []rune conversion and reverse loop, or strings.Builder",
        "java": "Use new StringBuilder(s).reverse().toString()",
        "rust": "Use s.chars().rev().collect::<String>()",
        "ruby": "Use String#reverse",
        "c": "Swap characters in-place from both ends",
        "cpp": "Use std::reverse() from <algorithm>",
        "php": "Use strrev()",
    },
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
    ("quadratic-string", "join-parts"): {
        "default": "Collect parts in a list, then join at the end",
        "python": "Append parts to a list, then ''.join(parts)",
        "javascript": "Use Array.push() + Array.join()",
        "typescript": "Use Array.push() + Array.join()",
        "go": "Use strings.Builder for efficient concatenation",
        "java": "Use StringBuilder.append() + toString()",
        "rust": "Use String::push_str() or write!() macro",
        "ruby": "Use Array#join or StringIO",
        "c": "Pre-allocate buffer and use memcpy()/strncat()",
        "cpp": "Use std::ostringstream or std::string::reserve() + append()",
        "php": "Collect parts in an array, then implode()",
    },
    # -- loop-invariant-call --
    ("loop-invariant-call", "hoisted"): _HOIST_TIPS,
    # -- sorting (anti-pattern) --
    ("sorting", "manual-sort"): {
        "default": "Replace manual sort with the language's built-in sort",
        "python": "Replace with sorted() or list.sort()",
        "javascript": "Replace with Array.prototype.sort()",
        "typescript": "Replace with Array.prototype.sort()",
        "go": "Replace with sort.Slice() or slices.Sort()",
        "java": "Replace with Arrays.sort() or Collections.sort()",
        "rust": "Replace with .sort() or .sort_unstable()",
        "ruby": "Replace with Array#sort or Array#sort_by",
        "c": "Replace with qsort() from <stdlib.h>",
        "cpp": "Replace with std::sort() from <algorithm>",
        "php": "Replace with sort() / usort()",
    },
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
    ("string-concat", "loop-concat"): {
        "default": "Collect parts in a list and join once instead of concatenating in a loop",
        "python": "Use a list and ''.join(parts) instead of += in a loop",
        "javascript": "Use Array.push() + Array.join() instead of += in a loop",
        "typescript": "Use Array.push() + Array.join() instead of += in a loop",
        "go": "Use strings.Builder instead of += in a loop",
        "java": "Use StringBuilder instead of += in a loop",
        "rust": "Use String::push_str() instead of format!() in a loop",
        "ruby": "Use Array#join or StringIO instead of += in a loop",
        "c": "Pre-allocate a buffer and use memcpy() instead of strcat() in a loop",
        "cpp": "Use std::ostringstream or reserve()+append() instead of += in a loop",
        "php": "Collect parts in an array and implode() instead of .= in a loop",
    },
    # -- unique (anti-pattern) --
    ("unique", "nested-dedup"): {
        "default": "Use a set-based approach instead of nested-loop deduplication",
        "python": "Use set() or dict.fromkeys() instead of nested-loop dedup",
        "javascript": "Use [...new Set(arr)] instead of nested-loop dedup",
        "typescript": "Use Array.from(new Set(arr)) instead of nested-loop dedup",
        "go": "Use map[T]bool to track seen values instead of nested loops",
        "java": "Use new LinkedHashSet<>(list) instead of nested-loop dedup",
        "rust": "Use HashSet to filter duplicates instead of nested loops",
        "ruby": "Use Array#uniq instead of nested-loop dedup",
        "c": "Use a hash set to track seen values instead of nested loops",
        "cpp": "Use std::unordered_set instead of nested-loop dedup",
        "php": "Use array_unique() instead of nested-loop dedup",
    },
    # -- max-min (anti-pattern) --
    ("max-min", "manual-loop"): {
        "default": "Use the language's built-in min/max instead of manual tracking",
        "python": "Use min() / max() built-ins instead of manual tracking",
        "javascript": "Use Math.min(...arr) / Math.max(...arr) instead of manual loop",
        "typescript": "Use Math.min(...arr) / Math.max(...arr) instead of manual loop",
        "go": "Use slices.Min() / slices.Max() (Go 1.21+) instead of manual loop",
        "java": "Use Collections.min() / Collections.max() instead of manual loop",
        "rust": "Use .iter().min() / .iter().max() instead of manual loop",
        "ruby": "Use Enumerable#min / Enumerable#max instead of manual loop",
        "c": "Consider a macro or inline helper for min/max",
        "cpp": "Use std::min_element() / std::max_element() instead of manual loop",
        "php": "Use min() / max() instead of manual loop",
    },
    # -- accumulation (anti-pattern) --
    ("accumulation", "manual-sum"): {
        "default": "Use the language's built-in sum/reduce instead of a manual accumulator",
        "python": "Use sum() or functools.reduce() instead of a manual accumulator",
        "javascript": "Use Array.prototype.reduce() instead of a manual accumulator",
        "typescript": "Use Array.prototype.reduce() instead of a manual accumulator",
        "go": "A for-range loop is idiomatic in Go; ensure clarity",
        "java": "Use stream().mapToInt().sum() instead of a manual accumulator",
        "rust": "Use .iter().sum() or .iter().fold() instead of a manual accumulator",
        "ruby": "Use Enumerable#sum or Enumerable#reduce instead of manual loop",
        "c": "A for loop is idiomatic in C; ensure clarity",
        "cpp": "Use std::accumulate() from <numeric> instead of a manual loop",
        "php": "Use array_sum() or array_reduce() instead of a manual loop",
    },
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
    ("manual-power", "loop-multiply"): {
        "default": "Use the built-in power function instead of loop multiplication",
        "python": "Use pow(base, exp, mod) or ** instead of a multiply loop",
        "javascript": "Use Math.pow() or ** operator instead of a multiply loop",
        "typescript": "Use Math.pow() or ** operator instead of a multiply loop",
        "go": "Use math.Pow() instead of a multiply loop",
        "java": "Use Math.pow() or BigInteger.modPow() instead of a multiply loop",
        "rust": "Use .pow() or .checked_pow() instead of a multiply loop",
        "ruby": "Use ** operator or Integer#pow instead of a multiply loop",
        "c": "Use pow() from <math.h> instead of a multiply loop",
        "cpp": "Use std::pow() from <cmath> instead of a multiply loop",
        "php": "Use pow() or ** operator instead of a multiply loop",
    },
    # -- manual-gcd (anti-pattern) --
    ("manual-gcd", "manual-gcd"): {
        "default": "Use the language's built-in or standard GCD function",
        "python": "Use math.gcd() instead of a manual loop",
        "javascript": "Implement a concise Euclidean helper (no built-in)",
        "typescript": "Implement a concise Euclidean helper (no built-in)",
        "go": "Use big.Int.GCD() or a concise Euclidean helper",
        "java": "Use BigInteger.gcd() or a concise Euclidean helper",
        "rust": "Use num::integer::gcd from the num crate",
        "ruby": "Use Integer#gcd instead of a manual loop",
        "c": "Use __gcd() or a concise Euclidean helper",
        "cpp": "Use std::gcd() from <numeric> (C++17)",
        "php": "Implement a concise Euclidean helper (no built-in)",
    },
    # -- groupby (anti-pattern) --
    ("groupby", "manual-check"): {
        "default": "Use a defaultdict/hash-map pattern instead of manual key-existence checks",
        "python": "Use collections.defaultdict(list) or dict.setdefault()",
        "javascript": "Use a Map or reduce() pattern to group by key",
        "typescript": "Use Map<K, V[]> or reduce() pattern to group by key",
        "go": "Initialize the slice in the map on first access: m[k] = append(m[k], v)",
        "java": "Use Collectors.groupingBy() or computeIfAbsent()",
        "rust": "Use entry().or_insert_with(Vec::new) on a HashMap",
        "ruby": "Use Enumerable#group_by or Hash.new { |h,k| h[k] = [] }",
        "c": "Use a hash table mapping keys to linked lists",
        "cpp": "Use std::unordered_map<K, std::vector<V>> with operator[]",
        "php": "Use $groups[$key][] = $value pattern",
    },
    # -- nested-lookup (anti-pattern) --
    ("nested-lookup", "nested-iteration"): _JOIN_TIPS,
    # -- string-reverse (anti-pattern) --
    ("string-reverse", "manual-reverse"): {
        "default": "Use the language's built-in reverse instead of a manual char loop",
        "python": "Use s[::-1] instead of a manual char loop",
        "javascript": "Use s.split('').reverse().join('') instead of a manual loop",
        "typescript": "Use s.split('').reverse().join('') instead of a manual loop",
        "go": "Use []rune conversion + reverse loop, or strings.Builder",
        "java": "Use new StringBuilder(s).reverse().toString()",
        "rust": "Use s.chars().rev().collect::<String>()",
        "ruby": "Use String#reverse instead of a manual loop",
        "c": "Swap characters in-place from both ends",
        "cpp": "Use std::reverse() from <algorithm>",
        "php": "Use strrev() instead of a manual loop",
    },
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
    ("quadratic-string", "augment-concat"): {
        "default": "Collect parts in a list and join instead of str += in a loop",
        "python": "Use a list and ''.join(parts) instead of str += in a loop",
        "javascript": "Use Array.push() + Array.join() instead of str += in a loop",
        "typescript": "Use Array.push() + Array.join() instead of str += in a loop",
        "go": "Use strings.Builder instead of str += in a loop",
        "java": "Use StringBuilder.append() instead of str += in a loop",
        "rust": "Use String::push_str() or write!() instead of format!() in a loop",
        "ruby": "Use Array#join or StringIO instead of str += in a loop",
        "c": "Pre-allocate a buffer and use memcpy() instead of strcat() in a loop",
        "cpp": "Use std::ostringstream or reserve()+append() instead of += in a loop",
        "php": "Collect parts in an array and implode() instead of .= in a loop",
    },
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
