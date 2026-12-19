# Interpreting detector evidence

Search-backed deletion checks also depend on a complete search: `grep` preserves
partial matches and reports engine failures, `refs-text` downgrades unconfirmed
absence to `REVIEW`, and `delete-check --ci` refuses incomplete searches in every
output channel. See the [agent CLI guide](../agent-cli.md).

The working-tree `refs-text` contract also separates text evidence from graph
membership. A source hit without an enclosing indexed symbol has
`reachable: null`, not `false`, and makes its result partial. Known positives
remain useful alongside unresolved hits. Even a hit not reached in the indexed
graph requires review: no indexed caller does not rule out runtime use. The
legacy `SAFE-TO-REMOVE` label is limited to no source-code hits in the selected
search scope, not a deletion authorization. These meanings are identified by
`summary.verdict_definition`; consult that field on the installed version.

Roam is a local static-analysis tool, not a compiler, runtime coverage collector,
or proof that a change is safe. Start with the verdict, then check the scope,
resolution, evidence, and incomplete-result fields before acting on a finding.
An exit code of zero can accompany useful findings, a disclosed prerequisite
gap, or partial analysis. It does not mean every check passed.

## Match the claim to the measurement

| Command family | What the result measures | What it does not establish |
| --- | --- | --- |
| `orphan-imports`, `verify-imports` | Indexed/local source paths and the supported dependency model | Successful compilation, package export-map validity, or complete bundler resolution |
| `dead`, `safe-delete`, `uses` | References visible in the indexed graph, plus command-specific public-surface heuristics | Absence of dynamic imports, reflective calls, external consumers, or unresolved member access |
| `algo` | Structural/source patterns and their stated assumptions | That every proposed optimization preserves semantics or improves measured performance |
| `effects`, `side-effects`, `tx-boundaries` | Recognized effect and transaction evidence | Purity, complete framework coverage, or a runtime transaction trace |
| `test-map`, `ai-readiness` | Static test naming and dependency relationships | Runtime line/branch coverage or a passing test suite |
| `cycles`, `cycle-break` | Strongly connected components of their respective symbol/file graphs | That a component's sorted members form one traversal, or that all components are actionable |
| `ai-ratio` | An uncalibrated score of source/Git patterns | The percentage of code written by AI or the authorship of an individual file |
| `health`, `vibe-check`, `pr-risk` | Heuristic composite scores with documented inputs | Build correctness, test success, release approval, or permission to modify code |
| `path-coverage` | Representative graph paths with static test mappings, within the reported traversal bounds | Exhaustive path enumeration or runtime execution/coverage |
| `taint` | Reported source/sink paths or explicitly labeled co-occurrence, under the selected rules | Exploitability, complete rule applicability, or a clean security assessment |

Inspect `partial_success`, `resolution`, `state`, `warnings_out`, truncation,
and metric-definition fields where present. A low-confidence result is a reason
to inspect evidence, not a reason to discard it or to promote it into certainty.

For taint findings, inspect the source, the specific sink argument reached,
sanitizers, and execution context. An environment value passed as a subprocess
environment is not by itself proof of shell-command injection. Co-occurrence is
weaker than computed dataflow, and even a computed path requires security review.
Inspect rules with zero anchors and budget-truncated results before interpreting
an empty or short finding list. The Python text-anchor pass defers argument-flow
analysis until a same-function source/sink pair can consume it, then reuses that
file/rule's result for its remaining pairs. Source, sink and sanitizer anchors
remain available to the separate graph-reach passes. This avoids unused work;
it does not expand the detector's dataflow or language coverage.

For `path-coverage`, depth pruning and shared
visited-node traversal prevent an exhaustive-path claim even when no test gaps
are reported. Its test signal is static, not measured runtime coverage.

## Clone scans and patch review

`roam clones --persist` saves the detected pairs and a scan record together.
An interrupted detector or failed save preserves the previous saved snapshot.
A successful scan with no pairs is different from never having scanned.
Scanning reads its file list and index identity from one database snapshot;
review likewise reads saved metadata and pairs together, even if another
process refreshes them during the command.

Inspect `summary.scan`: it names the scope, filters, similarity threshold,
minimum function length, eligible and compared function counts, unavailable
file count, and completion state. The detector currently compares at most
2,000 qualifying functions, favoring larger functions when capped. If comparison
fails before finishing, the compared-function count remains unknown (`null`),
and the scan is incomplete. This limit is separate from the display limit.
A cap or unavailable parser/source marks the
scan incomplete; an empty result then cannot establish absence of clones.

`roam critique` reads this saved evidence, including for batch reviews. Its
`clone_scan` summary retains the detector's bounds. A filtered, incomplete,
older-format, changed-detector, or stale scan produces a qualified check status
and `partial_success: true`. Positive findings remain visible for inspection.
Old databases migrate without inventing completion records for their existing
pairs. A completed, current empty scan can count as a check that ran.
The completion bit alone is insufficient: counts and bounds must agree, and
the saved source inventory must match the indexed eligible files. Contradictory
or missing metadata qualifies the review without hiding useful positive findings.
`NaN` thresholds are rejected before analysis or persistence; JSON callers
receive a structured usage error with exit code 2. Malformed
saved numbers cannot leak `NaN` or `Infinity` into the review's JSON summary.

`roam oracle is-clone-of SYMBOL` uses the same saved-scan qualification. With
no matching pair, missing, capped, filtered, inconsistent, or stale evidence
produces `value: null`, `verdict: "indeterminate"`, and `partial_success: true`.
A current completed scan permits a negative answer only within its recorded
detector bounds, exposed as `summary.clone_scan`; it is not proof that the
symbol has no semantic duplicates. Existing positive rows remain visible,
with a qualified reason when their evidence is incomplete or stale.
`summary.check_status` names that state, and batch queries preserve partial
rows and mark the batch partial. Names match literally and case-sensitively,
including the detector's `file.py:function` form and legacy dotted names.
The MCP single and batch tools preserve the same scan-evidence fields; their
tool versions are 1.1.0 so clients can refresh older cached descriptions.
Batch freshness checks use the explicitly requested project root, not the
server's working directory, and do not auto-index that unrelated directory.

`roam retrieve` qualifies its optional clone-ranking signal with the same
saved-scan checks. `clone_evidence` carries the status and scan bounds through
the pipeline, CLI JSON, and MCP. Missing, incomplete, filtered, stale, or invalid
evidence sets `partial_success: true` in the retrieval summary and qualifies the
verdict. Other retrieval signals remain useful; partial clone evidence does not
make their observed results disappear.

Previously observed matches retain `clone_cluster` and `clone_siblings`, plus
`clone_check_status` and `clone_boost_applied`. Only a complete, current scan may
boost ranking. A stale observation is a reading lead, not current clone proof;
absence of a tag is not proof of no duplicates. A completed empty scan remains
distinct from a missing scan. Candidates and saved evidence share one SQLite
snapshot, and freshness is checked once per query, not once per candidate.
Setting the retrieval epsilon weight to zero disables clone inspection and its
boost; the result records `skipped:disabled` rather than claiming a scan ran.

Freshness compares the indexed file set/generation and the eligible files'
source hashes. Refresh the index and scan after source changes. This checks
the indexed corpus under the saved detector settings, not unindexed files,
all languages, semantic equivalence, or the correctness of a proposed repair.
Source hashing and launcher metadata are provenance checks, not authentication
against someone who can rewrite the local evidence store.
Source hashing streams file contents in fixed-size chunks to bound allocation;
it does not cache freshness between invocations. Non-regular sources are
unavailable, including a POSIX file replaced by a FIFO during the type check.
This is not a bound on network-filesystem latency or an atomic filesystem snapshot.

Clone analysis avoids duplicate candidate bookkeeping and resolves saved cluster
membership only for pairs that were actually found. Fix-hint lookup reuses
function locations within the already-parsed tree for that scan; it does not
cache source freshness across commands. These are implementation optimizations,
not broader detector coverage: pair ordering, similarity thresholds, scan caps,
and incomplete-result qualifications remain unchanged. Dense clone output can
still require quadratic space in the number of participating functions.

Before scoring a pair, Roam checks whether the sizes of the two bags of AST
subtrees and their occupied hash buckets still allow the requested similarity.
A bucket present on only one side guarantees at least one unmatched occurrence.
A collision can hide that difference and leave extra work for the exact scorer.
Every surviving pair still gets its score from the full bags. The candidate
count includes pairs rejected by this check. The scan limits still apply.

## Python reference and test-selection precision

A local alias can point at a module through a helper. For example, a
zero-argument function imports a module and returns it, then another
function in the same file assigns that result once and calls a member.
The Python extractor can now follow that restricted pattern. Conditional
imports, decorated helpers, competing assignments and aliases captured
by nested functions can leave calls unresolved. Check the source before
interpreting a missing caller. Refresh the index after upgrading.

Bare values passed to calls or stored in registries can be genuine callback
references. They can also be ordinary local data: `project = {}; inspect(project)`
does not refer to an unrelated function or pytest fixture named `project`.
The Python extractor guards parameters and ordinary assignment bindings in
the enclosing function, including annotated, destructured, chained, and
augmented assignments. It respects `global`/`nonlocal` declarations and treats
default expressions as part of the enclosing scope. Callback assignments such
as `alias = callback` retain the reference to the actual callback; subsequent
uses of the local alias do not invent global-name edges. Function binding
scans are cached only during that file's extraction.

Python extractor 3.8.3 also checks function loop targets and aliases in
`except` and `except*` bodies. For example, `raise Wrapped() from exc` can
call `Wrapped` without calling a same-named project symbol for the caught
exception. Reference and type-reference owners must span the source line,
including when a protocol and implementation share a name. A module-level
use can belong to the file itself.

Python extractor 3.9.0 distinguishes a bare call such as `all(rows)` from
`REGISTRY.all()`. It can follow a module assignment like `REGISTRY = Catalog()`
to an ordinary method declared on the same module's class, including through
a direct import. It checks bindings introduced by `with ... as`, assignment
expressions and comprehensions. Returning a known function can create a
reference even when the caller never invokes it.

For a top-level constant or variable, use the same file selector as for a
function. For example, `roam uses settings.py:LIMIT` selects that module's
definition. A direct, unambiguous import can carry an assigned value through
a re-export. Check the assignment before inferring what a callable variable
will do at runtime.

A function can import the same helper on several exit paths. Roam checks
that the imports agree and looks for an earlier import in the same block,
or a preceding `try` whose exception handlers all return or raise. Conflicting
bindings, conditional imports outside those cases, complex factories,
inheritance and runtime replacement can still leave edges unresolved.
Inspect the actual receiver and its definition before narrowing a test run.

Static impacted-test selection still needs corroboration from real tests.
For method calls, Roam can identify the lexical target of `self.method()`
in an ordinary instance method or a closure that captures that receiver.
Python extractor 3.5.0 follows an indexed result such as `build()[0].strip()`
back to a locally resolved or imported `build`. This does not identify the
type of the selected element. Refresh older indexes with `roam index --force`.
It can follow zero-argument `super()` through a single, directly named
base class in the same file. A runtime subclass may override a method.
Decorators, multiple inheritance and receivers without an established type
can leave a call unresolved.

Affected tests can reach a base class through a function-local subclass,
including through an unambiguous explicit package re-export.

For Python functions with the same name, start with a file-qualified target.
For example, after indexing a checkout containing `billing/current.py`, use
`roam --json impact billing/current.py:amount` and
`roam --json affected-tests billing/current.py:amount`. Inspect the named
callers and test files. A direct reference is a static relationship. It
does not establish that the test would fail after an edit.

Roam uses the module in a plain `from billing.current import amount` for
lowercase function calls and callback arguments. An import directly inside
a function or method can also distinguish same-named helpers. This requires
an earlier, unambiguous binding in that function. Competing writes and
local shadowing can prevent resolution. Conditional imports, dynamically
constructed exports, custom import paths and runtime replacements can
still need inspection. Recheck a missing edge against the actual import
and run the relevant tests before excluding an implementation.

For an explicit module-level `from billing import charge as submit`, Roam
can follow a bare `submit(order)` call to an indexed function or class,
including through an unambiguous package re-export. It also checks the
binding for callbacks passed by name, bare decorators and a renamed
constructor used in `Record().read()`. A local parameter, assignment or
competing import can block the alias lookup. A plain imported class can
also disambiguate constructors that share a name. Ordinary name lookup
remains heuristic when the class cannot be established.

For Python expressions such as `build().read().strip()` and
`factory()()`, look for the call to the named helper. Roam checks local
declarations and explicit imports when recovering that call. The return
type and subsequent method dispatch can still be unknown. In a
comprehension, the loop variable can hide an outer name in the body,
filters and subsequent iterables. The first iterable uses the outer scope.

An augmented assignment such as `parts += convert(items)` can also
contribute calls. The separate string-reference scan in `impact` looks
for quoted names in eligible files. It excludes compiled gettext catalogs
identified by the file suffix and binary signature. If a file it tries to
read is unavailable or cannot be decoded, it keeps readable matches and
reports a partial result. The scan is bounded and cannot infer computed
strings or prove runtime use.

For explicit Python imports, Roam checks the repository root, `src/` and
the nearest enclosing directory with an indexed `manage.py` that imports
and calls Django's `execute_from_command_line`. It reads source without
starting Django. A renamed import with competing module paths stays
unresolved. Relative imports in a nested project stay with their package.
These paths approximate a launch environment. Overloads, multiple
declarations, wildcard imports, other package roots and computed attributes
can leave real callers absent. Inspect the import, the receiving code and
the behavior under test before excluding work. Python methods in the direct
dependents of `roam impact` include the owning class when available, so
two constructors in one file can be distinguished.

Run `roam index` after upgrading to refresh Python and YAML extraction.
Snapshot metrics definition 9 includes the changes to Python binding and
workflow dependency resolution. Historical snapshots keep their definition,
so Roam withholds cross-version deltas.

### Follow a call through an imported module

Use the exact indexed path when modules share a name.

```bash
roam --json uses billing/totals.py:calculate
roam --json test-map billing/totals.py:calculate
roam --json affected-tests billing/totals.py:calculate
```

In Python, a direct `import totals` or `import billing.totals as totals`
can identify the target of `totals.calculate()`, including a call inside
another call's arguments. This also applies to direct imports in a
function body. A shadowing parameter, competing write or conditional
import can leave the receiver unresolved. A driver that receives a
module as an argument can exercise the code without a resolved edge.

For symbol queries, `test-map` counts incoming edges from test files in
`summary.direct_tests`. A test can pass a function as a value without
calling it. Use `summary.direct_call_edges` for the call subset and
`direct_tests[].line` to inspect the site. Repeated calls in one caller
can share an edge. Importers and direct references can overlap.

Inspect `review_suggestions` separately. An indexed call from a Python
`selftest` or `self_test` function gives a source location. An import in
a custom driver such as `local_selftest_orders.py` is weaker evidence.
Read its entry point to identify the real test runner and invocation.
Both suggestions stay outside automatic test selection and run commands.

### Django tests to inspect

When several definitions match an exact symbol name, `affected-tests` flags
the result as partial, shows candidates for one definition and withholds
generated test commands. Inspect `target_choices` (up to eight entries)
and `summary.target_matches`. Use a repository-relative path and qualified
name, for example `roam affected-tests backend/common/custom_fields.py:validate_payload`.
This form requires an exact match within that file. Two declarations can
still share a qualified name in one file.

For example, a shared `custom_fields.py` validator may have a caller in
`orders/views.py`. The app's endpoint test can reach the view through
framework dispatch, leaving no direct static path from that test.
`roam --json affected-tests validate_payload` can list
`orders/tests/test_custom_fields.py` in `review_suggestions`. Inspect the
reported caller, route, request and assertions. Check that the test reloads
the object and compares the values your change should preserve or update.

This heuristic looks for an indexed call in a sibling Django app with a
recognised `AppConfig` declaration, a matching multiword feature filename
and a test definition. It shows up to eight extra files and four call sites
per file, favouring views. Check omitted counts and search independently for
other names, routes and test layouts. Suggestions stay outside the selected
test list, generated commands and Verify. A match establishes neither
execution nor coverage. An empty list cannot justify skipping tests.
When an exact Python symbol has no selected or suggested tests, Roam can
offer a literal search such as `roam grep --test-only -F ProductContainer`.
It can find mentions in test names, strings and documentation. Verify
the actual behavior independently. Indirect calls can omit the name entirely.

## How a file reaches the language tools

Run `roam index --force` once when moving an existing project to these
extractors. Check a representative file with `roam --json file src/main.ts`
using a path in that project. Follow an actual symbol with `roam --json uses MyType`.
A file row confirms discovery. A declaration, a reference to it and a
resolved edge to the right declaration are three separate observations.

The parser and registry share file detection. A mapped extension can use a
generic extractor when the grammar is installed. Bash can connect calls
between uniquely declared top-level functions in the same file. Check
nested definitions, sourced scripts and computed command names manually.
CSS custom properties appear at their declaration sites. Multiple rules
can set the same property. The active value depends on the cascade.
The primary language list remains separate from these best-effort
mappings. An empty symbol list for a data or markup file gives little
information about its contents.

In `roam --json index`, `corpus.parseable_files` counts files in the
primary language set and `corpus.parsed_files` counts those with a
symbol other than a synthetic module anchor. Check
`parse_coverage_excluded_languages` for generic and plugin mappings.
When the denominator is zero, the numeric zero in `parse_coverage_pct`
has no eligible files behind it. Use `roam --json file` with a specific
path to inspect declarations from a generic mapping.

`roam --json algo --list-detectors` reports declared language identifiers.
Use the indexed language name, for example `c_sharp` for C#. A grammar may
have a different spelling. JavaScript and TypeScript family checks include
module variants such as `.mts` and `.cts` through their recorded language.
Detector availability alone cannot establish that the specific operation
in the file is recognized.

For PHP, a named class literal inside a receiver such as
`app(OrderService::class)->run()` can contribute a reference to the class
even when the method returned by a factory cannot be resolved. Check import
aliases and collisions before interpreting a missing or ambiguous use.
In PHP, `$row?->amount` reads a property. A method call needs
parentheses. In `$this->order()?->amount`, Roam can retain the call to
`order` when the declaring class or trait defines it. The receiver of a
call through an arbitrary variable can remain unknown.

A short `roam uses` query can combine several definitions. For PHP, use
the backslash-separated **indexed** name. For instance, run
`roam --json uses 'App\Invoice\amount' --full` or restrict it to a
single repository-relative path with
`roam --json uses 'src/Invoice.php:App\Invoice\amount' --full`.
An unresolved qualified lookup differs from a resolved definition with
zero consumers.

### Follow calls through expressions

For PHP, inspect the declared type and import of a property before
following a call through it. Roam also retains calls on a newly
constructed object and calls to a method defined in the current class
inside a longer chain. A callable created for later use is a reference.
A property with the same spelling cannot establish a method call.

For Java, check both expressions in `builder().draw()`. Roam records
the inner invocation even if the return type is unknown. A unique
zero-argument factory returning its own top-level class can identify a
unique zero-argument method there. Overloads, type variables and other
receivers can leave the outer target unresolved.

In Python, `groups[key(row)].append(value)` also calls `key`. Inspect
the caller and line even if `append` has no known owner. In JavaScript,
TypeScript and Vue scripts, inspect calls inside awaited expressions
and immediately invoked functions. Check type imports and aliases
separately from runtime calls. A type dependency alone does not mean
the importer executes the referenced code.

For Dart, check direct bases, mixins and interfaces separately. A type
argument inside `Base<Item>` does not make `Item` another base class.
Prefix-qualified types need import context. A method's range includes
its following body when the grammar provides a separate body node.

For Kotlin, a named import keeps its original path, including when
the source uses a local alias. Wildcards do not identify a declaration.
Qualified parent types retain the path without their type arguments.
For Swift, inspect explicit imports and direct, same-file function
calls. In both languages, similar names in separate app targets can
mislead a repository-wide search. Check target membership before
interpreting an unresolved call as unused code.

For C and C++, a matching top-level `#ifndef` and `#define` in a
clean header can expose declarations inside the guard. Conditional
feature branches are still uncertain. A function prototype can appear
without a body. The default grammar for `.h` remains C. A declaration
that depends on C++ syntax can be missing from that view.

For C++ structs, Roam can index inline method definitions and inline
method templates under their named owner. Use a qualified symbol when
several structs use the same name. The resolver can follow a unique
same-owner call or an explicitly qualified member. Check overloads,
calls through an object or pointer, branches selected by the preprocessor
and local structs against the actual build. A missing edge in these
cases leaves the caller question open.

### Inspect a legacy program or schema

For Visual FoxPro, index the program (`.prg` or generated `.mpr`), a
form (`.scx` with `.sct`) or a class library (`.vcx` with `.vct`).
Keep both halves together. A missing, ambiguous or unreadable memo makes
extraction incomplete. Changing only the memo can change the indexed
methods. Run `roam index` after that edit. For example, in a project
with a class named `Dialog`, run `roam --json uses widgets.vcx:Dialog`.
Check the class name, parent control and method together. Form and
library locations are synthetic positions within binary records.
Macros, runtime dispatch, TEXT expansion and report layouts require
separate evidence.

To inspect a single indexed definition before translating it, run one of
these commands from the project root.

```bash
roam --json algo --procedure-frame orders.prg:Post
roam --json math --procedure-frame edit.scx:edit.Dialog.Save --limit 0
```

Start with the inputs, declarations and unresolved statements. For example,
`REPLACE total WITH amount` needs the active work area. Check which alias
was selected on each path into that line. A dotted member may refer to a
field or property. Construction and call hints alone cannot establish
which code ran or whether it performed I/O.

`observations` groups repeated lexical matches by kind and spelling,
ignoring case. Each group gives its first line and count. Program lines
start at 1 in the source file. Memo lines start at 1 in the selected
method. The default shows up to 30 groups. `--limit 0` shows up to 512.
Inspect `summary.total_groups`, `unresolved_statements` and `omitted`.
Unresolved statements or omitted groups mark the result partial. Ambiguous
methods and stale or missing companions require correction before review.
Through MCP, pass `procedure_frame` to `roam_algo`.

For SQL, inspect both the table declaration and later `ALTER TABLE`
foreign keys. PostgreSQL dump recovery can separate top-level
declarations from dollar-quoted bodies and inline `COPY FROM stdin`
data. Quoted column names retain their quotes. Check the original
parse diagnostics even if table names and line numbers look complete.
A recovered foreign key shows a declared relationship. It cannot
establish which queries ran or whether any deployed schema matches.

View inputs and trigger tables now produce `reference` edges. A trigger's
function invocation still produces a `call`. Rebuild older indexes before
comparing callers. Roam checks the named table in the file that contains
the foreign key. A declaration in a separate migration can remain
unresolved. Check any cross-file targets against the actual deployment.

With a PostgreSQL dump marker such as `SET check_function_bodies` or
`LANGUAGE plpgsql`, Roam can match simple quoted and unquoted names in
the same script. For example, `app.units` can name `app."units"` while
`app."Units"` remains distinct. This follows the
[PostgreSQL identifier rules](https://www.postgresql.org/docs/current/sql-syntax-lexical.html#SQL-SYNTAX-IDENTIFIERS).
Search paths and arbitrary quoted identifiers require further checks.

### GitHub Actions workflows

For a job such as `build`, inspect `jobs.build` and its source file. YAML
extractor 1.1.0 attaches `needs` to the consuming job. The target must be
a unique job in the same workflow. A matching job in another file cannot
supply that dependency. Job and step `uses` entries record the declared
action or reusable workflow. External actions need separate inspection.

This analysis reads block mappings and common scalar and list forms of
`needs`. Check aliases, inline job mappings, expressions, matrix expansion
and execution conditions in the workflow itself. A dependency describes
the declaration. The workflow run tells you which jobs actually ran.

### SQLite statements embedded in Python

`roam explain-command` and the shared-table heuristic in `roam dark-matter`
look for SQL in Python literals. They can retain a fixed table name when
a filter is interpolated, exclude simple common table expression aliases
and preserve explicit database qualifiers. These are possible references.
A query string may be unused, and two files may use different databases.

For restore analysis, check the destination of `INSERT ... SELECT` separately
from its source. A matching insert destination leaves the restored row set
and values unverified. Inspect composed identifiers, complex queries, nested
aliases and indirect execution paths manually. The scanner neither evaluates
interpolations nor executes the SQL.

## Start with the staged tests

Use `roam --json affected-tests --staged` after adding tests to a change.
A staged file with a recognized test filename appears as `CHANGED_TEST`
before graph suggestions, even if the index has no edge to it yet. This
is a filename match. Confirm that the runner actually collects its cases.
The runner reads files on disk, which can differ from their staged versions.

Check `summary.staged_test_reviews` for the total needing inspection and
inspect the bounded `staged_test_reviews` rows for reasons. A helper in a
test directory, a deleted test, an absent working file or unavailable
deletion information can leave the selection incomplete. The summary
counts any omitted rows in `staged_test_reviews_omitted`. Keep the broader
test run when coverage is uncertain.

For a small first run, try `roam --json affected-tests --staged --first 5`
or `roam --json affected-tests eligible --first 5`. The MCP tool
`roam_affected_tests` accepts `first`. Roam computes the full static
selection and keeps one strongest reason for each of the first five
distinct files. Inspect each `reason` and the summary's `candidate_files`,
`candidate_entries`, `omitted_test_files`, `omitted_test_entries` and,
when present, `omitted_changed_tests`. A second withheld match in one
file also makes the result partial. Rerun without `--first` to see the
full selection. A runner may collect a whole package. A passing first
run leaves the omitted files untested unless the runner collected them.

For Python tests, check the reason for a direct file or module link.
Roam follows selected literal paths through pathlib aliases, tuples,
copied fixtures and script arguments. It can also recognize a literal
absolute module name passed to an imported `import_module`. Dynamic
paths, relative module names and ambiguous bindings may require manual
inspection. A file read is evidence that the test depends on an input.
Confirm which assertions exercise the behavior you plan to change.

For JavaScript and TypeScript, a test may import a module without a
resolved edge to any of its symbols. Roam checks these indexed file edges
against current import syntax and local module resolution. A matching
value, side-effect, CommonJS or dynamic import can produce a
`MODULE_IMPORT` suggestion. A type-only import alone does not qualify
for this fallback. Check `uninspected_test_paths` for incomplete scans.
An import does not establish that the runner executed any specific branch.

A static selection can be complete even when the runner is unknown.
Check `summary.unknown_runner_count` and `unknown_runner_files`.
Requesting `--first` or `--command` marks the result partial when a
selected file lacks a known runner. When a package's test script points to a single
local Node file, `runner_reviews` can identify the manifest and entry
file. Inspect its argument handling and prerequisites before running
tests. Roam withholds the command for those files. A matching Vitest
include alone cannot establish that invoking Vitest directly preserves
a package's default Node launcher. Check `local_imports` for direct,
literal relative JavaScript imports and their lines in the launcher.
Review covers up to eight launchers, 512 KiB each and eight unique imports
per launcher. Check `local_imports_unresolved`, `local_imports_omitted`
and `local_imports_status` for gaps. This never runs the launcher or
follows the imports recursively.

## Check the exact definition before measuring impact

Use `roam --json impact src/models.ts:Row` for one definition. A supplied
repository path restricts the search to that file. Check `target_location`
when resolved and inspect the candidate definitions when ambiguous.
Missing and ambiguous targets mark the result partial. For compatibility
the numeric risk fields retain their floor. When `risk_classification` is
`unknown`, impact was not measured. Even a measured zero means the indexed
graph supplied no dependents within the reported scope.

A depth limit in `impact` can hide indirect dependents even when
`--max-callers 0` removes the count limit. A result that ends exactly
at the requested depth can be complete if the frontier has no new
dependents. Follow the reported limit reason. An explicit `--hops`
takes precedence over `--depth`. A symbol with zero graph dependents
can still have indirect references in a command registry. Check for
unreadable source files before drawing conclusions from an empty scan.

An exact file can contain several classes with a method of the same name.
For a file-qualified symbol, `symbol`, `context`, `guard`, `test-map`, `impact`
and `plan-refactor` report ambiguous exact matches before giving advice.
Choose a listed qualified name such as `src/models.py:Order.save`. If even
that name repeats, inspect the reported lines. Bare names can still rank
several candidates.

For a file, `test-map` counts each indexed test path once across file
dependencies and references to its symbols. The two detail lists can
overlap. As in `affected-tests`, file-level results carry `partial_success`.
An exact path has `resolution=file`. A unique basename fallback has
`resolution=file_substring`. Multiple matches require an exact repository path. Use `affected-tests` to look for further
candidates such as file readers. Run the tests to establish actual behavior.

Use `roam --json trace src/service.php:save src/service.php:recalculate`
to constrain both endpoints. Use the exact indexed path and name.
A file import alone cannot establish a path between arbitrary symbols.
Both searches follow directed symbol edges. The default has a hop limit.
`--exhaustive` searches the full indexed graph within its size guard.
A missing path leaves shared storage, events and runtime dispatch open.
Check the returned path locations, especially when using short names.
Compare `--max-hops` to `edge_count`. A direct call uses one edge.
The legacy JSON field `hops` counts both endpoints, so that same call
has two nodes. A completed search with no path has a null edge count.

For SQL, start with `roam --json uses app.accounts` for the table or
`roam --json uses app.accounts.amount` for its column. Use the exact
qualified name recorded by the index. Table and field names may collide
inside the same file. Review the candidates when the name is ambiguous.
A trigger reference establishes a dependency in the SQL source. A field
mentioned only in dynamic query text may have no indexed consumers.

For a migration, run `roam --json migration-safety` and compare
`files_discovered` with `files_scanned`. The heuristic examines PHP
migration bodies. Inspect omissions and compare the findings count with
the filtered and displayed counts. A zero-file scan is incomplete.
`roam --json missing-index` also needs application query sources.
With only migrations present, `state=no_source_files` and
`partial_success=true` indicate missing query coverage.

## Trace a migrated field to a screen or export

Use the CLI when you know both ends of a proposed mapping. Index a
single source tree containing the relevant FoxPro programs or paired
forms, PHP importer and models, SQL table declarations and Vue client.
For a database without checked-in DDL, a private, schema-only projection
of table and column names and types can supply the SQL evidence. Keep
the original memo companions next to their forms. No records are needed.

```bash
roam index
roam --json --budget 0 trace --field PAPERS.USED app.docs.has_rows
```

This example asks whether a usage flag can influence a document screen.
The destination takes an exact three-part SQL name. The source takes a
case-insensitive alias and field. Use the symbol form of `trace` separately
for a directed call path. The field option has its own bounds.

Read `summary.state`, then follow `stage_order` in the JSON report.
Each observation identifies a file and line. For paired forms and class
libraries use the memo byte range, method and relative line. The line in
the combined index is synthetic.

| Evidence | What it establishes |
| --- | --- |
| `legacy` | Explicit alias references and recognized writes. Macros, object receivers and changing work areas need review. |
| `mapping`, `column` | A row read by a conventional PHP mapper contributes to an output key. A matching SQL field exists. The destination table is inferred from a method name. |
| `model`, `backend` | A model declares the table and field. Optional original-value reads and query updates suggest where to check behavior. |
| `resource`, `query` | A literal model resource and a client query agree on the key, URL and camel-case property by convention. |
| `reader`, `screen` | A typed read or row projection can have indexed callers. A Vue file can also use the hook and column together. Check the receiver, filters and active preset. |
| `export` | An imported exporter receives query rows or a template reference. Inspect the selected branch and reopen the saved file. |

`other_exports` only share a screen. `projection_hints` can surface a
renamed response key selected in the same PHP method and a matching
Vue column. These hints do not resolve a custom HTTP route. A column
can affect an edit lock and leave every exported cell unchanged.

Coverage is deliberately narrow. The supported PHP forms include a
literal table argument to `$this->read` or `readRootStream` inside a
`map<Table>` loop, and a `stream<Table>` generator yielding a single
same-class helper's returned array. Check aliases, reassignment, joins,
schema selection, custom casts and dynamic dispatch manually. The client
recognizers target named imports, `createResourceQuery` and specific Vue
script patterns. Caller search stops at four edges. The scan limits each
input to 8 MiB including the companion and the total to 128 MiB.
Lists show at most twelve observations per stage. Review the counts,
unavailable files, syntax issues, missing stages, ambiguous matches and
truncation before drawing conclusions.

A `candidate` is a static hypothesis. A gap produces `incomplete` with
`partial_success=true`. Neither state verifies runtime propagation.
Test one changed input in isolation and compare stable record keys,
control state, rendered values and parsed downloads independently.
Keep an unchanged input and a wrong-table case as controls.

## Follow consumers across different relationships

If `roam uses --help` lists `--consumer-paths`, start from one exact
definition. In a project containing a function named `rate`, try

```bash
roam --json uses core.py:rate --consumer-paths
roam --json uses core.py:rate --consumer-paths --full
```

With a compatible MCP server, pass `consumer_paths=true` to `roam_uses`.
The normal `consumers` groups and counts still describe direct evidence.
`consumer_paths` follows reverse calls, references, type references and
inheritance relationships. Each reached symbol gets one shortest path
measured in indexed edges. An interface or struct field can add a
`member_of` step without consuming an extra edge. Imports and text
mentions in tests do not extend a path.

For example, if `receipt` calls `total` and `total` calls `rate`, the
path from `rate` lists `total` first and `receipt` second. A different
path can pass from a type through a field to a function and then its
test helper. Read the `via` labels before inferring which code ran.
A helper in a test file gives you a place to look for an assertion.

- Each `selector` is a file and indexed name for a follow-up lookup.
  If that lookup still matches multiple definitions, inspect the
  candidates before continuing. `definition` locates a declaration
  and `location` locates the relationship where available. Positions
  in binary form and class-library records are marked synthetic.
- `by_depth` counts reached symbols by distance and test or production
  scope, including the paths omitted from the display. The default
  displays up to 20, indirect first. `--full` expands only that display.
- The traversal follows at most three indexed edges and examines up
  to 2,000 edge rows. Check `state` before using the counts. A truncated
  traversal reports lower bounds. An unavailable traversal gives no
  count. Both mark the summary partial. A complete traversal covers
  those indexed relationships within the depth limit.
- When the starting definition is in a SQL script, `cross_file_sql_steps`
  counts the selected steps between SQL files, including hidden steps.
  A step shared by several paths counts once. Look for `cross_file_sql`
  on each visible crossing. Check which scripts the application loads
  together, in what order and with which schema substitutions.
- To compare type-only and mixed paths on the same definition, supply
  both `--type-paths` and `--consumer-paths`. Their results overlap.
  Never add the totals.

## Follow a type to its consumers

A change to a record can matter to code that only mentions a container.
After rebuilding the index, try an exact definition in your repository.

```bash
roam uses src/models.ts:Item --type-paths
roam --json uses src/models.ts:Item --type-paths --full
```

With the MCP tool, set `type_paths=true` on `roam_uses` with the same
`symbol`. A missing or ambiguous definition stops the traversal. Use the
file and qualified name to disambiguate when the definitions allow it.
The normal `consumers` counts still describe direct evidence.

For example, a witness might run from `Item` through the field
`Packet.item`, its enclosing interface `Packet`, the alias `Card`, and
finally a component's `emit` declaration. The field-to-interface step
is labeled `member_of`. Each other step follows an indexed `type_ref`
back to the symbol that refers to that type. Open the reported source
locations before deciding which tests to run.

- `type_paths.paths` holds one shortest witness per reached symbol.
  Indirect consumers appear first. The default shows up to 20.
  `--full` includes all observed witnesses within the same search limits.
- A search follows up to three type references and processes up to 2,000
  reference rows. A field or property can lead to its enclosing interface
  or struct in the same file. Calls, imports and arbitrary class members
  do not extend the path.
- A `complete` search covers that bounded portion of the current index.
  `truncated` indicates the row limit interrupted it. `unavailable`
  indicates a failed check. Both conditions mark the result partial.
  Zero paths means the index supplied no such link. A type reference can
  arise in an annotation, a cast or a runtime check depending on the
  language. It alone establishes neither execution nor a breaking change.

## Check the boundary between two repositories

In a configured workspace, `roam --json ws resolve` rebuilds cross-repo
edges. It can match typed client calls such as
`await api.get<Result>('/items')` to routes inside literal Laravel prefix
groups. Compare the frontend and
backend file and line before inferring which controller handles a request.
A backend symbol can be empty even when a route line is known.

`matched_count` counts frontend calls with candidates per configured
connection. `candidate_pairs` counts all plausible pairs. A call with
several candidates contributes once to the first count and creates no
stored edge. Check `ambiguous_calls`, `stored_edges`, `scan_omissions` and
`matches_truncated` alongside the rate. Dynamic URLs and prefixes passed
through helper methods can leave real connections unresolved. A route
match alone says nothing about response fields or compatibility.

## TypeScript and browser projects

Vue and Svelte scripts keep the component's file identity. Indexing,
historical comparisons and clone scans share the inline script regions.
The byte positions of code survive non-ASCII markup, CRLF and inline tags.
The shared reader handles JS, JSX, TS and TSX. External script paths are
handled separately by import verification. The combined index tree uses
one grammar for all inline blocks. Mixed dialects and unsupported script
languages can limit extraction.

`roam syntax-check` checks the component markup and supported inline
scripts separately. A skipped or incomplete script check limits the result.
For a Vue template interpolation misread as markup, the command can check
a single-line TypeScript generic cast and retry the surrounding markup
with just the generic arguments masked. It does not type-check the
expression, run the component compiler or check external script contents.
The JS algorithm checks for queue shifts, repeated concatenation, repeated
sorting, JSON cloning and deletion in loops use script bodies in components.
They still rely on source patterns and can miss compact or indirect code.

An explicit type argument in `ref<Row[]>()`, `defineProps<{ row: Row }>()`
or `new Map<string, Row>()` can now contribute a type reference, including
an imported alias. In `factory(load())(save())`, the factory and both
arguments can contribute calls. The returned callable can remain unknown.
Named tuples and simple callback signatures in generic arguments can
also name imported types. A locally generic callback can introduce its
own type parameters, so that signature is skipped.

An inline `import('./models').Row[]` references a type. In
`typeof import('./models').build`, the type depends on the exported
value. Neither expression establishes a call. Roam keeps the original
module and exported name, follows explicit type re-exports, and separates
these two kinds of lookup even when a module exports both under the same
name. For some array and generic forms the grammar needs a retry. The
index and historical reader check the type position, require a clean
retry and keep the original bytes for locations and signatures.

Check inferred types, nested namespaces, escaped specifiers, anonymous
defaults, declaration merging and dependencies outside the index with the
project compiler. An indexed edge can represent several occurrences of
the same relationship. Its line is one location, so a count of consumer
edges is unsuitable for counting every use in the source.

JavaScript/TypeScript member calls require receiver ownership evidence: a
class instance or static context for `this`, a direct TypeScript annotation,
a `const` construction/object, or an imported object/namespace in an indexed
relative module. An object-literal method is eligible only through its owner;
a bare call cannot select it by method name. An object method nested in a
class stops the class's `this` evidence. Static `this` selects static members,
and instance `this` selects instance members. Class-name receivers select
static members; construction and declared-type receivers select instance members. Arrow functions in class fields
retain the field's static/instance context and source symbol; crossing a nested
class without such context leaves `this` unknown.

For `super.method()`, resolution starts at the declared base class. For
`new Child().method()`, the constructor and the method are separate call
edges. A method defined on the constructed class takes precedence over one on its base.
Static and instance lookup remain separate. Within a package, an exact
self-import can use its explicit root source export. A package that uses
`@codemirror/buildhelper` can also identify the source of its standard
distribution entry through a literal `cm-buildhelper <source>` prepare script.
Roam reads the declaration without executing the script. After upgrading,
run `roam index` to refresh the affected languages in a persisted index.

Calls such as `this.users.findAll()` can use the declared class/interface type
of a field or constructor parameter property, including access modifiers and
`readonly`, or a field initialized directly with `new X()` in its declaration.
A qualified type such as `NS.Foo` is supported when its lexical namespace or
relative namespace import identifies exactly one class/interface. Qualified
type aliases, unions with multiple concrete owners, external namespaces,
and inferred factories remain unresolved. A same-named object value does not establish a declared type alias
as a class/interface owner. A union of one named type with only `null`/`undefined` retains that
owner; multiple concrete types remain unresolved. Named default exports and
TypeScript `export =` assignments preserve the exported identity even under a
different local import name. Namespace imports follow explicit relative
`export *` barrels, excluding default exports. Conflicting exports and
distinct same-named classes stay ambiguous. A type/value pair shares a binding
name while keeping its type and value members separate. A same-file class and
interface of the same qualified name share an instance owner, including when
the class is imported. An overloaded method resolves to the implementation
when unique, or to the first declaration in source order when there is no
implementation. Resolution never picks an owner merely because only one of
several possible owners declares the member.

Direct `Foo.bar = function () {}` and `Foo.prototype.m = function () {}`
assignments can supply static and instance edges through an evidenced function
owner. A member assigned before a unique hoisted function keeps that parent.
Receiver types and constructions use the scope of their declaration to resolve
the owner name.

Dynamic imports with a string literal specifier use the same module exports as
a static namespace import. This covers member calls on an awaited import, a
direct `const` binding to it, and the first parameter of an inline `.then`
fulfillment callback when that parameter has no writes. Unshadowed named
imports, including aliases, resolve bare calls through the named export.
An immutable namespace binding to a literal CommonJS `require` can resolve
members of an explicit `module.exports` object.

The file dependency graph records written, resolved module paths, including
side-effect imports and re-exports through barrels with no symbols of their
own. A symbol edge through a barrel can point to the underlying definition
while the direct file import points to the barrel.

Unknown receivers produce no edge. Coverage still omits factory returns,
arbitrary aliases, dynamic base-class expressions, destructured option callbacks,
Vue `SlotsType` inference, computed/dynamic exports, anonymous default owners,
and general CommonJS `require`/`module.exports` binding inference. Imported
bindings subsequently forwarded by a local export clause are not inferred.
External dependency exports and package subpaths remain outside this lookup. The supported `export =` case is a direct
named local declaration imported with TypeScript `import X = require(...)`.
An object's own dynamic `this` remains unknown rather than being treated as an
enclosing class instance. Fields assigned only in a constructor body (without
an annotation or direct declaration initializer) remain unresolved. Local
function/object/class declarations without indexed symbols produce no local
edge; real local calls can therefore be absent. Top-level function overload
signatures without an implementation are still outside extraction.

Function parameters and local declarations, including local functions, arrows,
classes and named expressions, do not create name-based reference edges.
Unindexed local object/class owners and shadowing type parameters cannot
borrow outer symbols. Switch cases share the switch body's lexical scope.
Imported callbacks remain eligible when unshadowed. Standard name resolution
filters language families before choosing candidates. JS/TS/TSX/Vue/Svelte
share a family; C/C++ and their headers share another because both source
languages can call declarations from those headers. Other distinct registered
languages require explicit bridge resolution, even if they share a grammar.
An external bare import can still match an unrelated same-language interface
property. The owner rules do not establish complete module/type inference.

- JSX and decorators can bypass lexical and receiver evidence, so a local `Card` used in `<Card />`, a local `@decor`, and an unimported `<Layout.Header />` can bind to unrelated indexed declarations.
- Bare-call fallback without an evidenced import can choose one of two equally plausible `helper()` targets.
- Unqualified `run()` and `make()` can falsely target the instance method `Svc.run` and the static method `Svc.make`, respectively.
- For a class `Foo`, the index treats `Foo.bar = function () {}` as an instance member and links `foo.bar()` to it after `const foo = new Foo()`.

Rebuild with `roam index --force` to remove old saved edges. Missing graph edges
remain a coverage limitation, not proof of no callers or safe deletion.

Relative runtime imports such as `./worker.js` can name TypeScript source.
The import checks share extension substitution: `.js` can resolve to `.ts`,
`.tsx`, or `.d.ts`; `.mjs` to `.mts` or `.d.mts`; `.cjs` to `.cts` or `.d.cts`.
Module lookup takes the first existing candidate in this order, with a file
such as `dup.ts` preceding `dup/index.ts` for `./dup`. These rules follow the
[TypeScript module reference](https://www.typescriptlang.org/docs/handbook/modules/reference.html#file-extension-substitution).
They do not implement all compiler options, package `exports`, project references,
or custom loader behavior. Keep `tsc --noEmit` and the project's actual build in
the validation loop.

`verify-imports` recognizes the nearest package's declared Node dependencies
separately from local imports. Explicit npm/Yarn workspace members also inherit
root `devDependencies` for shared tools; sibling runtime dependencies do not
silently become declarations for every package. Non-members and nested Git
repositories do not inherit those root tools. Malformed manifest objects or
dependency sections are not declarations, and each verification run refreshes
its manifest cache. This is declaration checking, not an installed-package or
package-manager resolution proof. `orphan-imports` treats bare package
specifiers as external. These commands answer different questions; identical
finding totals are not an invariant. A genuinely absent relative module must
still be reported after extension substitution.

For TypeScript path aliases, `verify-imports` checks the importing file against
local project scopes and follows supported project references and relative
config inheritance. An alias must lead to a file under the repository.
Conflicting project mappings stay unresolved. For a project that declares Vite,
explicit `?raw` and `?url` imports require the named file on disk. A project's
bundler can supply additional aliases outside the TypeScript configuration.

For Vitest, `verify-imports` reads supported literal aliases from the active
runner config. It checks the config's collection rules and looks for a call
that registers a Vitest test or suite. Setup files and helpers reached through
supported value imports can inherit that config. Filename overlap with a
Playwright test pattern alone supplies no ownership evidence. When two
runners or configs can own a helper, the row is `unverifiable` and the scan
reports partial coverage.

On a resolved runner alias, `runner_config` identifies the config and
`target_path` identifies the repository file. The separate `import_use`
field describes the source expression. For example, `dynamic_import` is a
value-level import expression, `type_query` is a type-level reference, and
`elision_dependent` is an import whose emission depends on the transformer
or compiler settings. A resolved target establishes a file path. Runtime
execution and TypeScript project membership require separate evidence.
For a type query, `runner_resolution` describes the runner lookup and
`status` describes the type-side check. A Vitest mapping can succeed while
the type reference is unresolved in its TypeScript project or unverifiable
outside a recognized project. `target_path` always names the runner's file.
Roam reads these configs statically. Computed or plugin-defined aliases
and CommonJS `require` calls receive no Vitest alias attribution.

`verify-imports` and `orphan-imports` read literal JS and TS module
specifiers from source. In Vue and Svelte they inspect executable script
regions. A quoted example or comment can name a real module without creating
a dependency. `verify-imports` skips explicit `import type` and `export type`
declarations. `orphan-imports` also checks those local paths. A missing parser or unsupported script
region leaves the scan incomplete. The imports category in `roam verify`
also identifies the changed files whose imports it could not fully examine.

Database classifications require database-specific evidence for ambiguous
JavaScript methods. A sprite's `destroy()`, canvas `save()`, application `run()`,
or array `find()` alone is not a database operation. Browser storage, DOM changes,
WebSocket construction, and selected WebGL calls have their own coarse
side-effect signals. Coverage remains heuristic: missing a recognized effect
does not prove purity. Likewise, `beginPath()` and `beginRound()` are not
transaction openers, and browser/network mutations alone do not establish that
a database transaction is missing.

### Nested applications and component scripts

For a conventional `@/` import, a matching configured path takes
precedence. Without one, Roam can look in the importing application's
`src/` from that tree and its sibling test directories. When both an
inner and an outer source tree supply the target, inspect the bundler
configuration. Use `roam index --force` after changing alias configuration
or adding a previously missing dependency.

The component reader preserves script line numbers. Indexing can keep a
supported script from a mixed component while reporting the unsupported
block as a parse issue. Check the index summary before using missing
edges. A supported TypeScript loader such as
`original<typeof import('./module')>()` uses that module in a type
query. A separate `import('./module')` at runtime has a different role.

### PHP static calls

For a named static call such as `Totals::calculate()`, Roam can follow
class imports, aliases and fully qualified names, including calls inside
callbacks in method chains. Check the declaring namespace and method.
The resolver requires a unique exact static declaration. A property,
an instance method or an ambiguous declaration does not supply that
evidence. `Totals::calculate(...)` creates a callable reference.
`Totals::calculate(...$args)` calls the method. Check dynamic receivers
and inherited dispatch separately.

## Rust method calls

A Rust method call `value.method()` becomes an edge only when the code shows the
type of `value`: `self` in an `impl` or `trait` block, a parameter or `let` with
a declared type, `T::new(..)`, `T::default()` or a struct literal, a field path
(`self.inner.method()`) through a struct declared in the same file, or a chain
through methods whose return types that file declares
(`Builder::new().a(1).build()`). The binding in effect at the call is used, so
`let v = v.unwrap_value();` reads the parameter `v`. The method must belong to
that type: its inherent `impl`, a trait `impl` for it, or the trait itself for
`self` inside a trait. A plain call `f(..)` binds only to a function or a
tuple-struct constructor, never to a method, field, enum variant or associated
type. Unknown receivers produce no edge.

Types are matched by name, and block scope is not modelled. These real calls are
still missed: calls through a generic bound or `dyn Trait` (`out.combine(..)`
with `T: Combine`), trait methods on a type from another crate
(`req.extract()` on `http::Request`), bindings from `match` and `if let`
patterns and closure parameters, a chain through a method declared in another
file, and a type whose `impl` has two methods of one name.

## Compare complexity on the same population

`roam --json complexity --by-file --top 5` ranks files by the sum of
all qualifying symbols in each file. The display cap is applied after
aggregation. A function ranking and a file ranking can have different
leaders. A target matches literal path or name fragments, including
underscores and percent signs. The bumpy-road analysis also honors the
target and an explicit zero threshold. When requesting `--suggest`,
check warnings for a missing parse or unavailable suggestion provider.
A numeric ranking alone does not establish that an extraction is possible.

## Review an algorithm finding

Use `roam --json algo --path src` to review an indexed directory. Paths
start at the project root. Repeat `--path` to combine selections or use
`--path .` for the whole index. Names beginning with a dot are literal.
An empty value, a parent component, an absolute path or a missing file
makes the result incomplete. Check `summary.unmatched_paths` and
`summary.scope_file_count`. This count covers indexed files selected
before language and detector filters. A mixed request can still return
findings from the files that matched.

Use `roam algo --list-tasks --task sort-to-select` to read a worked example
without indexing a project. With an index, run
`roam --json algo --task sort-to-select` to inspect actual sites.
The example asks which record wins a tie. Given two equally ranked records
A and B in that order, Python's stable sort puts B last. Calling `max`
with the same key returns A. A change that preserves the score can still
change the winning record.

For a repeat review, capture a complete initial scan with
`roam --budget 0 --json algo --limit 0 > .roam/algo-baseline.json`.
Keep the source scope, filters and profile the same when passing that
file to `--since`. Check `summary.baseline` before treating the returned
rows as a change set. A partial, paged, malformed or differential
reference leaves the current rows visible and marks the comparison
unavailable. The normal display limit still applies. A complete
reference can yield zero new candidates even when the source has
unchanged findings. Python sort selections include the producer and
rank expression in their review identity. Changing a key or slice at
the same line can reopen the question. An older snapshot without that
evidence can also reopen it.

### Count ordered events without rescanning every window

Run `roam --json algo --task py-window-count` on indexed Python source.
The `math` alias uses the same detector. It looks for a local ascending
`sorted(...)` result used in a direct loop and a filtered
`sum(1 for ...)` over that same collection. It recognizes a restricted
set of stable bounds. Aliased collections, alternative sort keys and
other control flow can fall outside this check.

For `[1, 1, 3, 4]` and width 2, the two starts at 1 each include
three events if the upper edge is closed, and two if it is open.
Advancing a lower cursor once per event drops the first duplicate from
the second window. Inspect the examples in
`roam --json algo --list-tasks --task py-window-count`. Verify that
the data and computed endpoints stay ordered before using two cursors.
Compare complete output, including any grouping or display cap.

### Follow the question from a finding to an experiment

Run `roam --json algo --task accumulation` in an indexed project. For
tasks with worked examples, `review_guides` gives the question, number of
listed cases and a command once per task on this page. Use
`roam --json algo --list-tasks --task accumulation` anywhere to read the
card. Each case describes a choice. Use the caller's requirements to decide
which answer belongs in the application.

| Task | A small test that can change the decision |
|---|---|
| `accumulation` | Round two half units per item, then round their sum once. Include a nonzero starting value. |
| `max-min`, `sorting` | Give two different records equal keys. Compare identity, original order and mutation of the input. |
| `groupby`, `unique` | Separate two matching keys with a different key. Change the payload of the second match. Check what survives. |
| `manual-power`, `manual-gcd` | Test zero, signs, negative exponents where accepted and the caller's expected error behavior. |
| `string-reverse` | Use a letter followed by a combining mark. Decide which units may be reversed. |
| `string-concat`, `quadratic-string` | Start with a header. Capture the prefix at each step. Put an invalid item before another read and check when consumption stops. |

For a string built in a loop, copying every prefix can be expensive.
The implementation, aliasing and input sizes determine the cost.
A Python update found by both string checks appears once at the same
location in a combined scan. Query either task separately to review
its matches. A short, fixed list of fields or one addition before a
`break` can make a proposed change unnecessary.

#### What the Python checks establish

`summary.python_symbol_scans` counts shortlisted symbols per task.
Roam reads the indexed source bytes, checks their hash and looks for
a specific operation in the function. For example, a grouping candidate
needs a missing-key check, creation of a list and an append to the same
bucket. A sorting candidate needs movement between slots in the same
collection. These are local patterns. Different spellings, aliases,
helper calls and indirect state changes can escape them. Other languages
can use broader signals.

`summary.python_loop_scans` counts files separately for each of the
five checks for manual counting, repeated sorting, deep copying, list
concatenation and frame concatenation. A checked file may be ruled out by
a text filter without parsing. Candidates get a syntax check for the
loop, receiver and operation. In particular a sort after a loop and a
sort after every append have different costs. Check missing hashes,
stale or unreadable sources, parse failures and unbound sites when
`summary.partial_success` is true. Refresh the index after a source
change. The counts cover the selected work of each detector. They
cannot measure the number of patterns a detector missed.

### Check language-specific behavior

For JavaScript and TypeScript, run
`roam --json algo --list-tasks --task js-json-deepclone` for six examples.
Try a plain object and then a proxy around the same object. A JSON
round trip can succeed while `structuredClone` raises `DataCloneError`.
This matters for [Vue reactive objects](https://vuejs.org/api/reactivity-core.html#reactive)
and [proxies nested inside a value](https://html.spec.whatwg.org/multipage/structured-data.html#structuredserializeinternal).
Even with two successful copies, check the type of a date, the presence
of an undefined field and the identity of shared children. A JSON
snapshot can be a caller requirement. Measure the sizes and number
of copies before drawing a conclusion about cost.

For a matching copy wrapper, `roam --json algo --task js-json-deepclone`
can include `evidence.vue_copy_input` on a finding. Follow the caller
and origin lines. A value from `ref` or `reactive` makes the proxy case
worth testing with the application's actual input. The check looks for
a direct single-parameter arrow wrapper, a named Vue import and immutable
bindings. It can follow one local factory with an explicit shorthand
return. It reports one example caller. Neither the presence nor the
absence of that example determines the runtime value.

For Python sorts, `evidence.selection` records the position, index where
known, key presence, direction and whether the receiver was sorted in place.
A null `reverse` means the direction depends on an expression. A null
`candidate` means the detector has no specific alternative. Check empty
inputs, mutation, and ties. For a prefix, try negative and boundary sizes
and measure with representative input orders. The detector follows direct
subscripts and a narrow adjacent-statement pattern. It can miss aliases or
intervening branches. A local syntax match cannot establish the runtime
binding of a global name or method. Same-line selections after the first
carry an `occurrence` in source order for baseline and SARIF comparisons.
Reordering those selections can change their identity.

The catalog also includes worked examples for `nested-lookup`,
`loop-invariant-call`, `io-in-loop`, `branching-recursion` and
`serial-await-loop`. When a finding has `review_only: true`, use the
`tip` and `fix` fields as questions and checks. SARIF omits replacement
edits for these findings. Runtime frequency can raise review priority.
Establish that the changed behavior is acceptable before measuring a speedup.

For Python loop candidates, check what each iteration must create or
observe. Moving a fresh dictionary outside the loop can mix records from
different iterations. Moving a clock read can freeze a deadline. The
detector filters visible mutations, exception bindings and a set of calls
that observe changing state or perform effects. Aliases, project helpers
and indirect writes can hide these effects. Compare a skipped iteration
and two consecutive iterations with distinct inputs, including the order
and number of effects. Treat remaining suggestions as review candidates.

### Choose an example that can change the decision

Run `roam --json algo --list-tasks --task sort-to-select` and read
`tasks[0].review.cases`. These inputs describe a small reference operation.
Check that the caller requires the same behavior before adapting one to a
test. For the last record of a stable ascending sort, the example scores
`[1, 0, 1, 0]` select source position 2. A first-maximum implementation
selects position 0. Both return a score of 1. A test comparing scores
alone accepts the wrong record. Also check the empty-input exception and
a late failing key, which these integer scores cannot exercise.

For `nested-lookup`, compare ordered pairs of source positions. For
`loop-invariant-call` and `io-in-loop`, compare attempted reads as well as
values. For `branching-recursion`, change one input to the cached result.
For `serial-await-loop`, observe which jobs start and which effects commit
after a failure. These examples describe the catalog model only.

The `nested-lookup` signal requires a comparison for equality and a
dependent write inside a nested loop. A check after an inner cursor walk
can decide which results to report without repeating a search. Inequality
can emit nearly all pairs. Neither case alone supports an equality index.
A remaining candidate can still compare names from the same loop. Check
where each key comes from, its equality semantics and how many results
the caller needs. Go range variables and Java array subscripts contribute
to this check. It requires a cognitive complexity score of at least eight.
Shorter loops can fall below that threshold. Ruby methods can also lack
the indexed loop signals this check needs. An empty result alone says
nothing about the cost of those loops. Run `roam index --force` once on
older indexes to recompute the signal for unchanged files.

Python `io-in-loop` locations derived from source use the matching call
inside a repeated region. A loop's initial iterable is evaluated once per
entry to that loop. A call in a nested loop's iterable can still repeat
in the outer loop. When `evidence.location_basis` is `symbol_start`, inspect
the whole function because a precise call site could not be established.
Corrected line numbers can move entries in a line-based baseline. A
matching receiver name does not establish a network or database operation.

### When an earlier review still applies

The `repeated-lookup` and `avoid-materialization` reviews combine source
expressions with indexed symbols. They compare the bytes being parsed
with the indexed file hash before using the symbol or its runtime data.
A changed file or missing hash leaves that file unchecked. Inspect
`summary.lookup_scan` or `summary.operation_scan` for `stale_files` and
`missing_hashes`. Unchanged files remain eligible. Run `roam index` and
repeat the review. Use `roam index --force` if a mismatch persists.

For these two reviews, `--since` and SARIF compare the observed operation
as well as its location. A changed lookup key, missing-result policy,
separator or set operand can reopen a finding on the same line. Baselines
missing required evidence reopen too. Expect the SARIF fingerprints for
these rules to change once when upgrading.

This comparison is deliberately narrow. Moving an expression can reopen
it. Different spellings of a JavaScript or PHP separator can produce
different digests. The lookup check distinguishes whether a default is
present and can miss a change to its value. Changes to a caller or to the
requested behavior can require review even with an unchanged fingerprint.

### When only a count or a first field is needed

Run `roam --json algo --task avoid-materialization --limit 0` on an
indexed project. Use `--path` to narrow the review. Run
`roam algo --list-tasks --task avoid-materialization` for small examples
without an index. This review runs only when requested.

**Set counts.** If the code already computed `shared = len(a & b)`,
the union size is `len(a) + len(b) - shared` for ordinary Python sets.
This saves one temporary set. Keep the existing behavior for empty sets,
including any guard around division. Check element equality and hashing
for side effects. Roam checks adjacent assignments and direct ratios
with the same operands. The rule skips unknown operand types and can miss
indirect expressions or an intersection stored as a set.

**First fields.** Compare these alternatives only for a built-in split,
a nonempty literal separator and an immediate read of element zero.

| Language | Candidate | What the limit means |
| --- | --- | --- |
| [Python](https://docs.python.org/3/library/stdtypes.html#str.split) | `s.split(sep, 1)[0]` | One split. The second field can copy a large tail. |
| [JavaScript and TypeScript](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/String/split) | `s.split(sep, 1)[0]` | One returned field. |
| [PHP](https://www.php.net/manual/en/function.explode.php) | `explode($sep, $s, 2)[0]` | Two fields at most. A limit of one keeps the whole input. |

Try missing, leading, adjacent and overlapping separators. A direct slice
ending at `s.find(sep)` loses the last character when the search returns
`-1`. Handle that case explicitly. Compare elapsed time and peak memory
on typical inputs as well as long ones before choosing a change.

Read `evidence.operation` for the operation, source of the type or call
evidence and one-based UTF-8 byte column. Python and JS checks use local
bindings. PHP checks a direct function call and a simple variable.
Annotations, local declarations and aliases cannot establish the runtime
implementation. Inspect custom types, imports and overrides. The review
does not apply edits or predict a speedup.

`summary.operation_scan` counts selected and checked files, including
files ruled out by the token filter. Unreadable sources, failed parses,
unbound sites and empty scope make the review partial. A zero result
under a filter says only that no matching candidates were returned.

### Review a repeated key search

On an indexed project run `roam --json algo --task repeated-lookup --limit 0`.
Use `--path` to narrow the files. The review is opt-in. The MCP review
preset exposes `roam_algo(task="repeated-lookup", limit=0)`. Omitting the
limit keeps the default page size. Check `summary.truncated` and use the
handle for large responses.

Read `evidence.lookup` to see the receiver, key field, equality rule,
missing behavior, one-based UTF-8 byte column and demand. A first match
must keep the earliest record for duplicate keys. An all-match consumer
may need every row in the original order, including duplicate keys and
repeated requests. A dictionary that overwrites earlier rows can break
both contracts.

| Supported example | Observation to preserve |
| --- | --- |
| Python `next` with a generator comparing a row field to the outer key | Keep the default or the original missing-item exception. Check whether iteration consumes state. |
| JS, TS and component scripts with a strict `.find` arrow predicate | Keep the first object or `undefined`. Check array type, equality including NaN, and reactive changes between calls. |
| PHP `firstWhere` on a collection after a visible `collect` or `query()->…->get()` | Check the actual comparison, coercion and null behavior. A method name cannot establish a query. |
| PHP `array_filter` with a strict field comparison in a `foreach` loop | Preserve order, key types and any original array keys the caller reads. |

Compare the existing scan against building an index once per stable
collection lifetime. Include index construction, memory, early matches,
changes to the input, effects and any errors the alternative might skip.
Use `roam --json algo --list-tasks --task repeated-lookup` to get examples
with expected positions under typed equality. Adapt them to the language
and caller. No replacement edit is emitted.

`summary.lookup_patterns` shows up to five recurring combinations of field,
demand, equality and missing behavior among unsuppressed findings before
paging. Equal field names can belong to unrelated implementations.
`summary.lookup_scan` covers eligible indexed files, including files
dismissed by a spelling check. Unreadable files, failed parses, unbound
sites or no eligible files produce an incomplete review. Missing index
entries, aliases, indirect mutations, unsupported predicates and dynamic
types can hide additional searches.

### Interpret collection operations in context

* JavaScript-family sort reviews follow the sorted value into a positional
  read, a bounded prefix, `.at()` or `.pop()`. A comparator reading a
  tuple element does not establish a selection. Check stability at the
  prefix boundary, any comparator effects and mutation of the input.
  A Vue or Svelte callback can be attached to its component when there
  is no narrower indexed symbol.
* PHP sort reviews check direct `sort` or `rsort` operations followed by
  a nearby endpoint read of the same array. Check ordering mode,
  reindexing, empty inputs and aliases. Custom comparisons, intervening
  work and consumers of the whole array can fall outside this check.
* A JavaScript DOM containment check, an unbound method name and a
  receiver also used for string splitting are insufficient evidence for
  a reusable membership set. Even a named collection may be a string.
* The loop I/O review uses qualified calls when available. It avoids
  counting a receiver's `.get` as a separate unresolved bare `get`.
  Unresolved calls, asynchronous work and framework hints require
  inspection. A method name cannot prove a network or database trip.
  Unknown synchronous receivers can also hide actual I/O.

### When a caller reads only the first result

Run `roam --json algo --task py-first-result` on an indexed Python project.
This opt-in review joins a caller reading item zero to a helper with a direct
`return sorted(...)` on at least one path. For example, a search view may need
five results while a resolver takes only the first. Keep both files in the
scan. Check the actual branch and input size before proposing a separate
path for the resolver. A branch containing a sort may never run at this site.

Read `evidence.result_use` for the producer, empty-input guard, observed
uses and one other call site when available. `prefix` indicates a slice
of the form `[:end]`. `other` includes uses the detector cannot classify.
`indexed_call` means the index also contains a call edge at that line.
Confirm source-only matches (`local_name`, `sibling_import`, `direct_import`)
before acting. A source location plus the one-based UTF-8 byte column
helps distinguish calls on the same line. Moving the producer or changing
the call column can change baseline and SARIF identity.

The review checks indexed Python files outside test paths. It follows
top-level synchronous functions, simple imports and either a direct read
or a short local assignment and read with an optional guard. It skips
decorated producers. Dynamic bindings, re-exports, methods, missing symbols
and uses outside the selected scope can leave callers out. Import matches
are source hints within that scope. `summary.result_use_scan` reports file
reads and parses. Even a complete scan cannot establish all runtime uses.
Check filters and `partial_success` before interpreting an empty result.

Run `roam --json algo --list-tasks --task py-first-result` without an index.
For each example, rank the original positions by increasing score and log
each key evaluation in `visits`. Raise at a null score. Compare the selected
position, the full order for other callers and any error. Check empty input
separately. An unguarded `sorted(xs)[0]` raises `IndexError` on an empty
list and `min(xs)` raises `ValueError`. A guard can supply its own fallback.
Keep key calls, comparison effects and later failures observable. A match
offers a review question and carries no replacement edit.

### Test a proposed change with the catalog

Run `roam --json algo --list-tasks --task py-prefix-recount` or
`roam --json algo --list-tasks --task py-pop0-queue` without an index.
Read `tasks[0].review.cases` for small inputs and expected outputs. An
agent can run these examples against two implementations before generating
an edit. Include a deliberately wrong version to check that the tests
distinguish it. Supply the project's own requirements and workload separately.

* **Line numbers.** Each `passes` entry contains half-open character spans in
  a single ordered scan of `text`. For each span, add the number of LF
  characters before its start to `start_line`. Concatenate results in pass
  order and compare with `expected_lines`. Reset the cursor and line number
  between passes. Counting from the previous end can lose newlines inside
  the match. For an end-based finding use the end offset consistently instead.
  Compare sparse and dense inputs. The detector recognizes direct Python
  `finditer` loops and simple comprehensions, including generator expressions.
  It requires the same source name and match variable. Aliases, complex
  iteration, unsupported syntax and runtime rebinding can limit the result.
* **Queues.** Start with `initial`. After removing the first item, append
  `append_after_first` in order. Compare the entire sequence with `expected`.
  Inspect `evidence.queue` for the receiver, list origin and growth observed
  in the removal loop. Reversing once is useful only for some private fixed
  batches. Check tie order, first-item tests and caller-visible mutation.
  The Python check recognizes local lists, annotated parameters and selected
  one-hop list factories. Unknown receivers can be missed. A method override
  can change the runtime type. Check Python front insertions separately with
  `--task list-prepend`.

In JSON, `total`, `suppressed_count` and `unsuppressed_total` describe the
selected page before any output-budget trimming. `total_before_limit` and
`suppressed_before_limit` cover matching findings before the page limit.
For a full local comparison run, for example,
`roam --budget 0 --json algo --task py-prefix-recount --limit 0`.
Check index freshness, scope, partial success and the actual number of rows
returned. A site marked for review can be inexpensive in the real workload.

### Review exception handling and other algorithm findings

Broad-exception findings are recovery-review candidates, not proof that an
error was silently lost. The Python detector checks each handler separately:
a raise or error record in another handler cannot excuse this one. It recognizes
direct rethrows and explicit exception-bearing return/results, including in
methods. A conditional raise, deferred nested function, or logging call alone
does not establish that every failure path is handled. Review the caller's
failure contract before narrowing a catch or adding a rethrow; additive
diagnostics can intentionally recover. Alias/dataflow semantics, tuple exception
types, and the legacy recovery-name exclusions remain heuristic limitations.
Detector version 1.1.0 changes which handlers match; changed finding totals are
not a measured improvement in the target code.

1. Open the exact reported source location and read `reason`,
   `evidence.matched_patterns`, and `evidence.context_lines` when supplied.
2. Check the assumptions: does the lookup collection vary, is a loop bounded,
   must asynchronous calls remain ordered, and does recursion revisit the same
   subproblem? A matching method name alone is insufficient.
3. Measure and run the project's tests before applying the proposed change.

The index distinguishes calls on other objects from direct self-calls and treats
loop-local assignments and known collection-mutating receivers (including `this`)
as varying inputs.
JavaScript `indexOf` / `lastIndexOf` results must be used in a recognized membership
comparison before set advice is offered; numeric positions used by `splice`,
returned, or stored are not interchangeable with `Set.has`. Searches with a
`fromIndex` argument and receivers produced by a call are not whole-collection
membership candidates. An explicit empty
modern signal is not replaced by legacy name-only matching. Known clock and
random-number reads are not hoisting candidates; other callees still require
purity and evaluation-order review. Alias mutation and arbitrary user-defined
side effects remain outside this heuristic's proof. Spread-accumulator and serial-await
checks require the matched operation inside the loop body. A power-like name and
ordinary multiplication are not sufficient for repeated-exponentiation advice.
These checks reduce false positives; they do not prove loop invariance, purity,
overlapping recursive subproblems, or safe parallelization in every program.

Refresh derived signals with `roam index --force` after installing a detector
change. Old indexed signals and newly read source can otherwise disagree.

## Check what an API comparison actually saw

Refresh the working index with `roam index` before running
`roam api-changes --base HEAD` or `roam breaking HEAD`. Both read
indexed declarations by exact Git path. If `src/api.py` is removed,
`archive/src/api.py` cannot supply its replacement symbols.
Both commands share this lookup, so agreement gives you one source
of evidence about the current file. Verify the path in the diff.

When shortened labels would make different signatures look identical,
both text reports show a window around the first differing character
of the stored signatures. Use `--json` to see the captured signatures
and check other differences. An API comparison can miss changes to
behavior inside an unchanged signature.

## Check what an example establishes

`roam --json case-table path/to/module.py:my_function` proposes inputs
from supported branches, annotations and defaults. A truth test such as
`if not name` can accept many strings. Empty and nonempty examples cover
two outcomes of that test. Read `dimensions[].exhaustive` before treating
any proposed list as a complete domain. An `other` entry stands for
remaining possibilities. Choose a real value for it. Check the caller
and run the examples before relying on them.

Use `--call-sites` to expand repeated uses inside a resolved Vue script
function or a test callback. One indexed module edge can represent
several calls. For same-file JavaScript and TypeScript test helpers
declared with `function`, a matching direct call in an `it` or `test`
callback can also reveal sibling calls bound to the same declaration.
This expansion supports plain `describe` and `suite` wrappers. Check
other test frameworks, aliases and deferred callbacks separately.
Review the source lines, `coverage.total_rows` and `coverage.truncated`.
A row marked `unresolved_caller` retains the location without crediting
a test call. An observed call still needs an independent assertion and a run.

For a Python loop that looks up each key with `.get(key)`, handles a
missing row and compares the first field with a literal string, a table
with only unknown input dimensions can instead propose four linked
examples. When `coverage.reduction` is `mapping_loop_examples`, review the
empty, missing, matching and other cases together. Adapt the placeholder
key, record shape and remaining inputs to the application. Loop outcomes
and expected answers stay unknown. This is a bounded set of examples
even when `--pairwise` is requested.

For recorded calculations, name the field the owner needs and the
tolerance they allow. For a corpus with `net`, `rate` and `amount`, run

```bash
roam --json calc-golden check cases.jsonl --rule half_up --base net --rate rate --target amount
```

Check `summary.target` and `summary.tolerance` against that requirement.
In runner mode Roam checks the expected fields and reserves the runner's
`id` for matching a response to a case. Read the result in two steps.

1. Check coverage. `total` counts selected cases, `replayed` counts
   comparable cases and `corpus_total` counts the available cases.
   Inspect `buckets` and `omitted` for groups missed by a sample.
2. Check the outcome. A pass for the entire supplied corpus needs exit
   code 0 **and** `full_corpus_checked: true`. A complete run with a
   mismatch exits 5. An empty corpus, unavailable comparison or nonzero
   runner exit also fails the gate and sets `partial_success: true`.
   Inspect failures even on incomplete runs.

Recorded output can preserve an old defect. Use an independently agreed
example to distinguish the intended rule from a plausible alternative.

## Ask which calculation example would separate two rules

If more than one rounding rule fits every supplied observation, choose
a range of valid net inputs for one bucket and one rate. For example,
with the corresponding keys in a local corpus, try

```bash
roam --json calc-golden audit cases.jsonl --base net --rate rate --target amount --probe-net 0.00 1.00 0.4
```

The probe tries ascending cents, including both endpoints, at 0.4 percent.
Use at most 10,000 nonnegative values. A mapped rate code can replace the
percentage when the audit supplies a rate map. Inspect `summary.net_probe`.
A proposed input separates at least two predictions. Obtain an independent
answer before adding it to the corpus. Agreement within the chosen interval
leaves behavior outside it unresolved. The probe requires independent base and
rate inputs and a single fully evaluated net-only bucket.

## Compare the same inputs across two implementations

An unchanged call graph can hide a change as small as trimming a value
before a lookup. To test that kind of change, run the two implementations
in your own harness. Give Roam one local JSON document with paired results.
Use synthetic inputs, include relevant state, keep it outside the indexed
project and name the evidence behind the reference. For example, replace
both placeholders with lowercase SHA-256 digests of the exact file bytes.

```json
{
  "target": "billing.py:total",
  "sha256": "<billing.py digest>",
  "dependencies": {"rates.py": "<rates.py digest>"},
  "task": "accumulation",
  "reference_kind": "source_model",
  "reference": "Example integer model, 13 percent on the sum, half up to whole cents",
  "cases": [
    {"id":"a","inputs":{"credit_cents":[100,290,-340]},"reference":7,"observed":6},
    {"id":"b","inputs":{"credit_cents":[100,-340,290]},"reference":7,"observed":7}
  ]
}
```

From the indexed project, inspect the difference, ask which input changed,
then compare the three digests.

```bash
roam --json case-table billing.py:total --cases ../pairs.json
roam --json algo --cases ../pairs.json
roam --json fingerprint --cases ../pairs.json
```

- `case-table` normally shows differences first. Each `expected_answer` stays null
  for independent review. The default 64-row display limit can be raised
  with `--max-rows`. Omitted rows still count in the summary and digests.
- `algo` (also available as `math`) uses the supplied catalog task to ask a
  review question. When possible, it pairs a difference with an agreement
  that differs in the fewest top-level input fields, breaking ties by ID.
  An array counts as one field. The contrast is a lead for a test.
- `fingerprint` returns the input and two output digests without the raw rows.
  Input identity includes IDs and input values, sorted by ID. Each output
  digest includes that input identity and the corresponding ordered results.
  Compare the input digest first. Review source hashes and reference
  provenance separately. Equal results apply only to these observations.

Use a task with a review example such as `membership`, `groupby` or
`accumulation`. Label the reference `source_model`, `runtime` or `agreed`.
Roam checks a unique indexed path and symbol, the target file and up to 64
optional indexed dependencies against the index and disk. Include every
relevant helper you can bind. Roam does not run the implementations, verify
the supplied reference, or track dependencies you leave out.

Choose the dependencies from the result you are checking. If a function
returns a value and a formatter decides how to display it, a check of the
displayed value should cite both files. Changing only the formatter leaves
the function digest intact. Refreshing the index cannot refresh saved
observations. Capture new results before accepting a new digest.

For a Visual FoxPro form or class library, supply one qualified method
such as `widgets.vcx:widgets.Dialog.Total`. The indexed SHA-256 covers
the four-byte big-endian table length, table bytes and companion memo
bytes in that order. A table-only digest cannot bind this input. The
full report includes the zero-based record and procedure indexes and a
digest of the decoded logical method under `foxpro_method`. Use
`memo_byte_start` and `memo_byte_end_exclusive` to slice the raw companion
`.sct` or `.vct` file from the same snapshot. Offsets start at zero and
exclude the last boundary. The indexed line is synthetic. The comparison
still needs supplied observations.
A form or library name by itself cannot select the behaviour to compare.

Supply unique IDs and distinct input objects in at most 1 MiB of UTF-8.
The usual limit is 256 cases. Direct comparisons with `--counts-only`
accept up to 4096 cases, including optional `dependencies` and `checks`.
Typed JSON equality preserves array order and ignores object key order.
Use integers or strings for exact monetary values. JSON `null` is a value.
Omitting either result makes the comparison incomplete and withholds the
digests. Invalid or stale input exits with code 2. A completed comparison
can exit with code 0 even when results differ. Inspect `summary.differences`,
`summary.missing` and `summary.partial_success` before using it in automation.
Run generation, ordinary scanning and graph export or comparison separately.

### Compare the rows as well as the total

When both results are arrays, `sequence_report` explains a difference
using the same typed JSON comparison as the main verdict. Take
`["A","A","B"]` as a reference. All three of these answers have the same
length as the reference.

| Observed | Classification | What changed |
|---|---|---|
| `["A","B","A"]` | `order_only` | Every occurrence survives in a different sequence. |
| `["A","B","B"]` | `multiplicity_only` | The distinct values survive. One A was lost and one B was added. Order may also change. |
| `["A","A","C"]` | `different_values` | The distinct values changed. A changed field inside a record also counts. |

`counts.compared` includes equal array pairs. A missing result stays
in the main missing count. An array paired with a present non-array
value such as `null` counts separately under `type_mismatch`. The first
example for each kind of array difference includes its case ID and
zero-based position. `--counts-only` returns the totals under
`counts.sequences` without these examples. The classifications explain
the supplied outputs. The caller still decides whether order matters.

### Choose the next legacy observation

Two ports can pass the same fixtures because both copied the same assumption.
Before booking another desktop session, list plausible translations that
would also pass. Run each on the same feasible, independent inputs in your
harness. Use `alternatives` to supply their predicted results by case ID.
Keep the current port in `observed`. Reserve row-level `reference` for
independently obtained answers.

Suppose a legacy classifier might accept any invoice with a discount,
any invoice with a credit, or neither. Use the actual target and digest
in the following local document.

```json
{
  "target": "billing.py:eligible",
  "sha256": "<billing.py digest>",
  "task": "membership",
  "reference_kind": "unavailable",
  "reference": "Desktop check pending",
  "cases": [
    {"id":"a","inputs":{"discount":true,"credit":false},"observed":false},
    {"id":"b","inputs":{"discount":false,"credit":true},"observed":false},
    {"id":"c","inputs":{"discount":true,"credit":true},"observed":false}
  ],
  "alternatives": {
    "discount_rule":{"a":true,"b":false,"c":true},
    "credit_rule":{"a":false,"b":true,"c":true}
  }
}
```

Run `roam --json case-table billing.py:eligible --cases ../pairs.json`.
All three comparison commands return the same `translation_plan`.

- `challenge_ids` gives the smallest batch to separate the current port
  from every distinguishable remaining alternative. Here it contains
  only `c`. If the desktop returns false, both alternatives conflict.
  If it returns true, the port conflicts and the two alternatives remain.
  When the port already conflicts, this list and its minimum are null.
- `selected_ids` gives a smallest fixed batch to distinguish **every**
  separable pair of remaining predictions. Here it contains `c` and `a`.
  The first check favors the smallest worst-case group among minimum
  batches, then the most rivals separated from the port, then case ID.
  The table displays selected cases first, followed by differences and
  other rows. The display cap leaves both plans intact.
- When you might lose a result, use `resilient.selected_ids`. It keeps
  the original minimum and appends the fewest extra checks that protect
  all pairs with at least two witnesses. For the example above, also
  check `b`. Removing any one of the three results then leaves all
  three predictions distinguishable. Allowing replacements could yield
  a smaller total elsewhere. `single_witness_pairs` names pairs with only
  one available input and identifies it. Give those pairs new inputs.
  `survives_one_removal` is null when no pair can be separated. This plan
  handles a missing result. A wrong answer can still eliminate the correct
  translation, and a change outside the candidates can still escape.
- Record each answer under the corresponding row's `reference`, update
  the provenance and `reference_kind`, and rerun. `rejected` maps each
  conflicting candidate to one witness ID. `none_remaining` calls for
  checking the answers and assumptions. `one_remaining` records a fit
  to the known answers. Every unanswered row still counts as missing.
- `needs_reference` means an existing input distinguishes candidates.
  `unresolved` lists groups tied across the whole supplied domain.
  With only ties left, expect `needs_inputs` and a zero minimum. Add a
  feasible input or observe another effect. The report stays incomplete
  while the number of remaining candidates differs from one.

Use one to seven names other than `observed` and `reference`, following
the case ID character and length limits. Include exactly one prediction
per ID for each alternative and all observed results. Omit unknown
reference answers. Use consistent output fields with `checks`. Planning
uses full typed results even when a test watches fewer fields. The
minimum counts equal-cost independent cases among the supplied rows.
Include setup and relevant history in each input. A batch that requires
unreachable states has no operational meaning.

Roam never fills in an answer from a prediction. Existing paired digests
cover the paired inputs and results only. Keep the candidate definitions,
dependencies, reference provenance and plan with the local review.

### When checks have different costs

Add a top-level `case_costs` object alongside `alternatives` to get an
additional plan. Choose one additive unit such as expected milliseconds
per observation. Supply an integer from 0 through 35,184,372,088,831 for
**every** ID, including any answered rows. Answers already supplied are
excluded from the next batch. Use zero only for an explicitly free check.

For the example above, try `"case_costs": {"a": 2, "b": 3, "c": 40}`.
Checking `c` challenges both alternatives in one observation. Checking
`a` and `b` challenges both for a combined cost of 5. The same two checks
also distinguish the alternatives from one another.

- Compare the original `selected_ids` with
  `translation_plan.least_cost.selected_ids` and its `total_cost`.
  The latter minimizes summed cost for the same separable pairs, then
  the number of checks. A cheaper batch can contain more checks.
- Use `least_cost.challenge_ids` and `challenge_cost` for the narrower
  question about the current implementation. Both are null if it already
  conflicts with an answer.
- Use `least_cost.resilient` for the cheapest additions **with the chosen
  batch fixed**. Its `total_cost` includes the first batch. Keep any
  single-witness limitations visible. In counts-only mode the cost plan
  contains only counts of selected and additional inputs.

Shared setup, concurrency and varying run times can change the best
choice. Compare actual runs and check the same outputs before relying on
time savings. Replan whenever the feasible inputs or predictions change.

### When equal counts hide different members

Boolean reference and observed values automatically get a membership
comparison in `case-table`, `math` (or `algo`) and `fingerprint` with
`--cases`. Each distinct input is an identity by default. To check a
business key, include this optional section alongside the usual target,
source digest, task and reference metadata in a case document.

```json
{
  "membership": {
    "key": ["site", "code"],
    "group_by": ["site"],
    "population": 4,
    "rule": "covers"
  },
  "cases": [
    {"id":"a","inputs":{"site":"east","code":"01"},"reference":true,"observed":false},
    {"id":"b","inputs":{"site":"east","code":"02"},"reference":true,"observed":true},
    {"id":"c","inputs":{"site":"west","code":"01"},"reference":false,"observed":true},
    {"id":"d","inputs":{"site":"west","code":"02"},"reference":false,"observed":false}
  ]
}
```

Here, two records require a lock and two have one. Only one record
belongs to both sets. The missing lock in the east and the extra lock
in the west disappear in the net count. The comparison reports
`summary.equal_counts_different_members=true` and two different members.
The default `equal` rule treats both as violations. Under `covers` every
reference member must be observed. Only the missing lock violates that
rule. Report extra locks for review because past use can matter.

Use one row per key in the full intended population, including negatives
and unmatched records. Compare the union of keys from both sources.
Omit an unavailable side. Only use `false` when absence has been checked.
Explicit keys use 1–16 distinct input names, each an integer or nonblank
string. The string `"01"`, the string `"1"` and the integer `1` are distinct.
Duplicate keys and non-Boolean flags are invalid. Optional `group_by`
fields must be a subset of the key. `population` must be at least the
supplied row count. A short capture or missing side leaves the equal-count
signal null and the report incomplete. A declared size alone cannot
detect an equally large substitution in the original capture.

Full reports include `membership_report` with one witness ID per direction.
Aggregate reports use `counts.membership` without witnesses. Counts refer
to complete pairs. Opposing differences within each group cancel two
members at a time. `cancelled_across_groups` counts additional members
hidden by pooling groups. These counts do not infer a cause or assign
one missing record to a specific extra record. Compare all supplied rows
before applying any display limit.

Use the group counters according to the question you need to answer.

- `groups_with_differences` counts groups with a Boolean membership change.
  An extra member allowed by `covers` contributes here.
- `groups_with_violations` counts groups with a rule violation, including a
  changed evidence field behind the same decision. An allowed extra member
  alone does not contribute.
- `groups_with_unknown` counts supplied groups with at least one incomplete
  comparison. A group can contain both a known violation and an unknown.
- `unassigned_population` is the declared population minus supplied rows.
  Those missing identities contribute to `unknown` without being assigned
  to a group.

For example, a team can return the same eligibility decision for every
record yet change the explanation for two members of one group. Check
`groups_with_violations` to see that the group needs review even when
`groups_with_differences` is zero. Use the full report for examples.

### Check whether a shorter identity would merge cases

For a declared composite key, `key_projections` shows each field alone
and the remaining fields without it. Entries follow the declared key
order. A full report names the field. A counts-only report omits names.
For each projection, `distinct` counts the resulting buckets and
`conflated` counts how many supplied rows would be lost if only one
row per bucket were kept. `mixed_reference` and `mixed_observed` count
buckets containing both true and false on the respective side. Unknown
values contribute no vote. A bucket can merge many identities whose
decisions all agree. Keep the identity check even in that case.

The example above would merge two rows if the site were removed. The
calculation examines supplied identities before display limits. It
does not try every possible subset or infer which business boundaries
are mandatory. Uniqueness in one capture cannot justify removing a
tenant or period from an identity.

### Check the reason for a decision

To distinguish two denials that look alike, use `rule: equal`, declare
one Boolean decision field and list the additional evidence to compare.
Put the fields in both outcomes. For example, the following fragments
fit in a paired case document with its normal target and reference metadata.

```json
{
  "membership": {
    "key": ["site", "code"],
    "population": 1,
    "decision": "blocked",
    "evidence": ["reason", "unchanged"]
  },
  "cases": [
    {
      "id": "a",
      "inputs": {"site": "east", "code": "01", "action": "change"},
      "reference": {"blocked": true, "reason": "used", "unchanged": true},
      "observed": {"blocked": true, "reason": "invalid_date", "unchanged": true}
    }
  ]
}
```

This example has one matching decision, zero membership changes and
one rule violation. `same_decision_different_evidence` counts identities
where the decision agrees but at least one evidence value differs.
A changed decision counts once even when several other fields differ.
`equal_counts_different_members` concerns only membership. Inspect
`violations` and `summary.partial_success` before using the result.

Evidence values must be nonblank strings, integers or Booleans. Types
matter. Use 1–15 distinct evidence fields and supply only the declared
fields. A missing field makes that pair unknown for membership and
prevents test generation. Other analyses still compare the supplied
JSON. Use `checks` to measure what a narrower assertion would miss on
complete, consistently shaped outcomes. A different reason can indicate
a competing prerequisite. Verify the decision again under controlled
conditions before treating it as a product defect.

### Compare separate program runs

Two programs can include the same number of records and disagree on
which records belong. Use a single input plan and capture each program's
answers separately. The plan follows the paired document format above.
Keep the target, its source digest, task, named reference and optional
membership contract. Each planned case contains only `id` and `inputs`.

For example, use the following two cases with `membership.key` set to
`["code"]`, population 2 and rule `equal`.

```json
[
  {"id":"first","inputs":{"code":"01"}},
  {"id":"second","inputs":{"code":"1"}}
]
```

Run the reference and candidate independently. Have each runner write
UTF-8 JSON Lines. Replace the digest placeholder with the SHA-256 of
the **exact plan file bytes** seen by that runner, including line endings.
The reference capture could read as follows.

```jsonl
{"side":"reference","plan_sha256":"<plan digest>"}
{"id":"first","inputs":{"code":"01"},"output":true}
{"id":"second","inputs":{"code":"1"},"output":false}
{"exit_code":0,"rows":2}
```

The second capture uses `"side":"observed"` and the same plan digest.
Its rows may arrive in any order. If it returns true only for `"1"`,
Roam reports two membership differences even though both counts are one.

```bash
roam --json --budget 0 case-table billing.py:eligible --cases ../plan.json --runner-results ../reference.jsonl ../observed.jsonl --emit-test
```

The header, one row per captured ID and the final reported exit status and
row count form one capture. A missing observation stays unknown even if
both runners skip it. With field checks, two valid zero-row captures
still report the planned cases as incomplete. No fields were compared.
Inspect both missing-side counts before interpreting zero differences.
A duplicate or unplanned ID, changed input type,
nonzero exit, incomplete footer or mismatched plan invalidates the capture.
Roam reads the files. The caller must establish which programs produced
them and how the reference was chosen.

Each file and the compact joined document must fit within 1 MiB. Full JSON
includes the two capture digests and row counts under `runner_results`.
With `--emit-test`, save `joined_cases` as the paired document for the
checker below or for `algo --cases` and `fingerprint --cases`. Omit
`--emit-test` to compare incomplete observations. Use `--counts-only`
for aggregate results. In MCP, pass `cases` and a two-element
`runner_results` array in reference, observed order to `roam_case_table`.

### Generate a membership regression

For a complete, explicitly keyed comparison on a fresh index, run the
following from the indexed project, substituting your actual target and
local case path.

```bash
roam --json --budget 0 case-table billing.py:eligible --cases ../pairs.json --max-rows 256 --emit-test
```

Review the returned `regression_test` Python source and save it locally as
`test_membership.py`. Roam does not execute or write the generated test.
Run `python test_membership.py ../fresh-pairs.json` or set `ROAM_CASES`
to the fresh file and use pytest. The standalone script exits 0 for
agreement under the requested rule, 1 for violations and 3 for unavailable
or changed evidence. The pytest entry fails on either nonzero outcome.

The test freezes the target, dependency paths, reference metadata,
membership contract, analysis options, complete typed input objects and
reference outcomes in a digest. It accepts a different row order, valid
unique case labels and updated code hashes. A changed action or other
non-key input requires review even when the keys still match. Unexpected
fields, incomplete evidence or a changed reference return UNKNOWN. An
exact decision test checks both the decision and the declared evidence.
The test cannot inspect a database,
verify that a capture is fresh or validate the actual source tree.
Repeat the source-bound Roam comparison against each candidate before
using the standalone test. Preserve the original test when evaluating a
repair. Changing a reference requires independent review. The test covers
the membership contract. It does not rerun other requested analyses.

The generated source omits literal project and row values. Keep it
private because its digest can identify a population. The surrounding
full response can contain raw cases. Generation requires a full JSON
report and is unavailable with `--counts-only`.

### Hand over a check with a separate receipt

A correct file from an earlier release can pass the same business rules.
For an acceptance check, keep the reviewed script and get the expected
SHA-256 of the current paired file from a trusted job through a separate
channel. Keep the job identity, revision and approved plan with that record.
A matching digest establishes byte identity. Somebody still needs to
establish which program ran, when, and whether it observed the right system.

1. In the indexed project, generate a checker that requires a receipt.
   Review the full report, the input population and the returned Python
   before saving `regression_test` as `test_membership.py`.

   ```bash
   roam --json --budget 0 case-table billing.py:eligible --cases ../pairs.json --max-rows 256 --emit-test --require-receipt
   ```

2. On each candidate, repeat the source-bound comparison. A producing job
   can retain `handover.capture_sha256` from its full `--emit-test` response.
   If a separate expected digest is already available, check it with
   `--expect-capture-sha256 HEX`. A malformed or mismatched digest stops the
   comparison with exit 2 and a partial result. Read `summary.capture_receipt`
   for `invalid` or `mismatch` on these failures. Check the report for missing
   observations, differences and omissions separately. A matched receipt
   says nothing about whether the business rules passed.

3. At the receiver, substitute the trusted digest for `HEX`. Supply the flag
   **before** the file. Fail closed on unexpected output or status.

   ```bash
   python -I -S -B test_membership.py --expected-sha256 HEX ../fresh-pairs.json
   ```

   | Standalone result | Meaning |
   |---|---|
   | Exit 0 and `GREEN RECEIPT_MATCH` | Exact supplied bytes match the expected digest and the reviewed membership test agrees. |
   | Exit 1 and `RED` | A rule failed. The first row number is one-based in the input file. An evidence number is one-based in `membership.evidence`. |
   | Exit 3 and `UNKNOWN` | Stop. Recover the right file or resolve the reported issue before evaluating it. |
   | Exit 0 and `MATCH UNVERIFIED capture` | Comparison only. A checker generated without receipt enforcement can still run without a digest. |

For pytest, set both `ROAM_CASES` and `ROAM_CASES_SHA256` for the process
running a newly generated strict test. An empty, malformed or conflicting
digest gives UNKNOWN. Older generated scripts may ignore extra arguments
or environment variables. Regenerate from the **approved baseline** and
verify the strict test refuses an unpinned pass before adopting it.
Never obtain the expected digest by hashing the file under review or taking
a value delivered with an untrusted replacement. Replacing both the file
and its expected digest defeats this check.

**Which bytes?** For `exact_file_bytes`, retain the original paired file
including whitespace, line endings and any UTF-8 BOM. For
`--runner-results`, the receipt binds the joined result, separate from the
plan and either JSONL digest. For `joined_compact_utf8`, reproduce those
bytes from the complete local response with Python as follows.

```python
import json
from pathlib import Path

report = json.loads(Path("report.json").read_bytes())
payload = json.dumps(report["joined_cases"], ensure_ascii=False, sort_keys=True,
                     allow_nan=False, separators=(",", ":")).encode("utf-8")
Path("fresh-pairs.json").write_bytes(payload)
```

The top-level `sha256` in the paired document identifies source code.
It cannot serve as a capture receipt. Keep the original file if a wrapper
redacts values or changes serialization. In MCP, use `roam_case_table` with
`emit_test=true` and `require_receipt=true` for strict generation. Pass
`expect_capture_sha256` to validate the paired document at comparison time.
The counts-only route can check a receipt without returning the digest.

### Share a handover decision without counts

Use this when a receiver needs to know whether a reviewed membership rule
held and even the size of the population should stay local. The reviewer
needs two separately trusted values.

1. Generate and review the approved baseline locally using
   `--emit-test --require-receipt` as [described above](#hand-over-a-check-with-a-separate-receipt).
   Keep `handover.checker_sha256` from that full report. It is the SHA-256
   of the exact UTF-8 bytes of `regression_test` before any editor rewrites
   line endings. Protect the original report. It includes private data.
2. Get the current paired capture's SHA-256 from the approved producer.
   Confirm the actual job, revision, inputs and environment independently.
   Use the same capture serialization as for a separate receipt. Keep the
   checker digest under the reviewer's control.
3. On a fresh local index, substitute the two approved digests below.

```bash
roam --json case-table billing.py:eligible --cases ../fresh-pairs.json --handover-status CHECKER_SHA256 --expect-capture-sha256 CAPTURE_SHA256
```

Roam reconstructs the strict checker in memory from the supplied membership
contract, input set and reference answers. It compares its digest with the
approved one. It runs neither an incoming script nor the target program.
The target and listed dependencies must match the current index and files.
The checker can span different code revisions. A change to the checker
template itself requires review. Direct and joined inputs use the same
256-case, 1 MiB comparison bounds as strict generation.

| CLI exit | `summary.decision` | `summary.next_action` | What it establishes |
|---|---|---|---|
| 0 | `satisfied` | `record_comparison` | Complete evidence satisfies the approved membership rule. A `covers` rule permits extra observed members. |
| 5 | `different` | `review_locally` | At least one approved decision or required evidence value differs. Inspect details under the operator's access controls. |
| 6 | `unknown` | `recover_evidence` | The current evidence, checker approval, completeness or source binding could not be established. Withhold the decision. |

Require `summary.mode=handover_status` and the matching decision. Only
`satisfied` with `partial_success=false` establishes this scoped result.
Treat a missing, contradictory or unexpected response as inconclusive.
These are the Roam CLI exit codes. The standalone script uses its own codes.
Use this view separately from `--emit-test`, `--require-receipt`,
`--counts-only` and `--select`. It evaluates the membership rule only.

For `roam_case_table` in MCP, set `handover_status` to the approved checker
digest and `expect_capture_sha256` to the current capture digest. Read
`structuredContent.summary.decision`. A successful tool invocation can
carry a difference or an incomplete check. The decision response excludes
case values, counts, file names, digests and generated code. The invoking
host still supplies arguments and can log them. If a recipient should not
see those arguments, run locally and forward only the reviewed decision.
Repeated decisions can also reveal information. See the
[sharing guide](../network-boundary.md#before-sharing-evidence).

### Limit a case report to counts

Keep the case file and detailed output local. A fingerprint can still
identify the project through its target, dependencies, case IDs, hashes
or free-text reference. For a reviewer who needs comparison totals,
run one of these commands from an already indexed project.

```bash
roam --json algo --cases ../pairs.json --counts-only
roam --json case-table billing.py:total --cases ../pairs.json --counts-only
roam --json fingerprint --cases ../pairs.json --counts-only
```

Each command produces a fixed aggregate report with
`summary.mode=paired_counts`. The report omits project identity, rows,
paths, IDs, field names from your document, proposals, source hashes and
result digests. It preserves comparable, missing and different counts.
Optional `counts.membership`, `counts.probe`, `counts.checks`, `counts.state` and
`counts.translations` include the denominators for the requested
comparisons. Translation totals omit case IDs, candidate names and
predictions. A missing side has zero
checked results and a null minimum where applicable. Read the exit status
and `summary.partial_success` before using any count. Differences can be
present in a complete report with exit code zero.

The aggregate covers all supplied cases regardless of `--max-rows`.
For a large reconciliation, put the entire population in one direct
comparison so duplicate inputs and IDs are checked across the population.
Use a stable source key as input. Include the destination and period in
each result. Checking only whether a link exists can hide a wrong target.
Read `counts.checks.direct.hidden` for differences missed by the selected
fields. Counts omit the nearest agreeing example, so Roam can skip the
pairwise search. A direct counts-only membership comparison can use up to
4,096 cases within the 1 MiB file limit. Detailed output, probes, state groups, alternatives and
follow-ups retain the 256-case limit. These limits apply to all three
commands.
`--compact`, `--agent` and token budgets leave this small report intact.
Use it without `--select`. Missing or unfinished indexes require a
separate indexing step. Stale or unknown freshness keeps the report
incomplete. If generation fails, review the cause locally. Keep shell
history, stderr, CI command echoes and host logs private.

All three CLI commands skip automatic response collection for `--cases`,
including detailed results. They mark results non-cacheable. Previously
saved artifacts remain where they were. These settings do not control
caller logging or retention. Review even aggregate results before sharing,
especially with small groups. See [the data-sharing guide](../network-boundary.md#before-sharing-evidence).

### Example of a security fix review

Suppose a team requires a completed recheck on the build being reviewed.
An update may be present while the only recheck covers a previous build.
For a synthetic comparison, keep the target and file bindings of a local
example and use these properties to evaluate the review decision.

```json
{
  "task": "membership",
  "reference_kind": "agreed",
  "reference": "Mark reviewed only when the recheck covers this build",
  "checks": ["update_present"],
  "state_key": ["update_present"],
  "cases": [
    {"id":"current","inputs":{"update_present":true,"recheck":"matched"},
     "reference":{"update_present":true,"reviewed":true},"observed":{"update_present":true,"reviewed":true}},
    {"id":"prior","inputs":{"update_present":true,"recheck":"different_build"},
     "reference":{"update_present":true,"reviewed":false},"observed":{"update_present":true,"reviewed":true}}
  ]
}
```

The report shows one difference in two pairs. Looking only at update
presence hides it. `counts.state.reference.minimum_mismatches` is one.
Correct the second observed decision to false and include `recheck` in
the state key. The mismatch disappears. Now omit that entire observation.
Zero differences remain, but only one pair was compared and the result
is incomplete. Roam checks the supplied records. An authorized reviewer
still needs to verify the build identity and actual recheck evidence.

### Test a relationship within each implementation

Two programs can agree on every example and still make the same mistake.
A constant result can also be perfectly stable and consistently wrong.
Pair a known answer with a question about how the answer should change
when the input changes. For example, add this top-level property to the
preceding document to test order sensitivity around row `a`.

```json
"probe": {"kind":"reorder", "seed":"a", "fields":["credit_cents"]}
```

Run the same three commands. The first run proposes the four missing
orders at `probe_report.proposals` in the `case-table` result. Review the
domain, run those inputs in your harness, and append the returned objects
with their actual observations to the original `cases` array. Rerun the
commands on the completed document. Keep input records distinct, preserve
the seed ID and include any relevant state in the inputs. A proposal
contains only an ID and inputs. Roam never executes an action string.

| Probe kind | Seed and transformation | Check before treating a change as unexpected |
| --- | --- | --- |
| `reorder` | Permute two to four entries. List up to eight aligned arrays in `fields` to move them together. Identical arrangements count once. | Does order carry priority, affect ties or change a visible side effect? |
| `padding` | Add one ASCII space to the left, right or both sides of one nonempty string without outer spaces. | Does the input contract allow normalization? |
| `transfer` | Shift one unit between two integers in one array, in both directions. | Do both terms share a unit, group and rounding rule? Are both new values valid? |
| `round_trip` | Append `"cycle":["delete","undo"]` or another sequence of two to eight action names to one action array. | Which values must a reversal restore? Observe them after pending work settles. |
| `continuation` | Start from two histories and apply identical steps to both. Compare the initial pair and each subsequent pair. | Can two apparently identical states respond differently to the next action? |

For example, declare `"probe":{"kind":"round_trip","seed":"saved","fields":["actions"],"cycle":["delete","undo"]}`
for a seed whose inputs include `"actions":["insert"]`. Compare the fields
the caller needs to recover. A newly assigned internal ID may be expected.

Each probe holds all other inputs fixed. The report lists matched IDs.
Except for `continuation`, it compares every unordered pair of distinct
planned inputs. For six permutations there are 15 pairs.
Each side reports its own checked and changed counts
and first differing pair. The `patterns` buckets show which side changed
within a pair. `both` can include different changes. `unknown` means at
least one of the four results is missing. These counts describe correlated
comparisons, and carry no automatic ruling about which side is correct.

If a reference is unavailable, set `reference_kind` to `unavailable`,
explain why in the top-level `reference` and omit all row-level references.
The paired comparison stays incomplete. A complete observed side still
gets its own probe digest. Probe digests bind the plan and ordered input
family, independently of the ordinary full-table digests. Check the
reference source and actual output values separately.

Use `pending` for absent input rows, `missing_ids` for supplied rows without
a result on either side and `proposals_omitted` for clipped suggestions.
`--max-rows` caps the two displayed lists independently. Pending inputs
make the report partial. Keep the generated input family within 256 KiB
of canonical UTF-8 JSON and the completed document within the ordinary
file and case limits. Split unrelated controls into separate runs if needed.

### Find differences a check would miss

Suppose two jobs both say they finished. Does a retry change either
job's result before the next refresh? Keep the target, hashes and task
from a paired document and supply these properties for a local experiment.

```json
{
  "reference_kind": "unavailable",
  "reference": "Only the new implementation was run",
  "checks": ["finished"],
  "probe": {"kind":"continuation","seed":"a","peer":"b","fields":["actions"],"steps":["retry","refresh"]},
  "cases": [
    {"id":"a","inputs":{"actions":["submit"]},"observed":{"finished":true,"copies":1}},
    {"id":"b","inputs":{"actions":["restore"]},"observed":{"finished":true,"copies":1}}
  ]
}
```

Run the four proposed inputs externally and add the observations. Use
one array of actions, distinct starting histories and one to eight steps.
Every other input must match, including its type. Histories that would
overlap during the experiment are rejected. `probe_report.timeline`
compares the two histories at step zero, after retry and after refresh.
If only the restored job briefly reports two copies, the observed
sequence is `equal`, `different`, `equal`. The reference stays `unknown`.
When both jobs produce two copies, the histories agree. A separate
known answer is needed to detect that shared error.

Use the optional `checks` list with or without a probe. Name the fields
you currently compare. Every supplied result must use the same one to
sixteen top-level keys, each up to 100 letters, digits, underscores,
periods or hyphens. A null field is a value. Omit a missing result.
Roam compares typed values across the full document before limiting the
display. The choice of checks leaves the full result digests unchanged.

- `check_report.direct` compares each reference with its observation.
  With a probe, `reference` and `observed` also compare within each side.
  Each section counts comparable pairs, lists per-field changes and
  gives the first pair whose differences the selected checks would miss.
- `summary.hidden_comparisons` adds these misses across sections. The
  same cause can affect several comparisons. Read the section counts
  before estimating how many distinct problems you found.
- `minimum_extra` gives one smallest set of additional fields that
  exposes every measured miss. Ties use alphabetical order and
  `minimum_sets` counts the optimal choices. An empty list means no
  measured misses. Null means no comparable results. A sequence number
  might separate all examples while saying little about the outcome
  users need. Keep meaningful assertions and try an independent example.

### Can the retained inputs determine the answer?

Before caching a result, reducing a record or generating a replacement,
try adding `"state_key":["net"]` to a paired document with rows like these.

```json
[
  {"id":"a","inputs":{"net":2,"original":2},"reference":2,"observed":2},
  {"id":"b","inputs":{"net":2,"original":3},"reference":3,"observed":2}
]
```

Both rows retain the same net. Any deterministic function of that net
alone must miss at least one original value. The observed implementation
is perfectly consistent with the key. It still loses a distinction the
reference requires. Investigate which information survives the operation
before trying a different formula.

Name one to sixteen distinct top-level input fields present on every
row. `state_report` groups rows by the typed values of those fields.
For each side it counts supplied results, groups with two or more
results, and groups with conflicting results. Inspect `witness` for two
case IDs to replay. Within each group, the best fixed answer can match
only the most frequent result. `minimum_mismatches` adds the remaining
rows across groups, before display limits. It is null for a side with
no results. A missing reference still leaves the run incomplete.

The bound assumes exact results, a deterministic function, and access
only to the selected fields. Other state might be available at runtime.
Check for accidental distinctions such as timestamps. A key unique to
each example has no repeated groups and provides no test of reuse.
Keep a second example that changes a retained value after the operation.

### Compare outcomes across histories

Two implementations can each return two answers and still disagree on
which histories belong together. Choose a shared starting condition or
follow-up action as `state_key`. Select the outputs a user relies on with
`checks`. Keep the actual sequence in each row so you can replay it.

Try this synthetic example with the symbol and file digest for your
target. Save the document outside the index and run
`roam --json case-table billing.py:eligible --cases ../pairs.json`.
The harness supplies the results. Roam compares them without executing
the target.

```json
{
  "target": "billing.py:eligible",
  "sha256": "<billing.py digest>",
  "task": "membership",
  "reference_kind": "agreed",
  "reference": "Example rule for a restored cart",
  "state_key": ["cart"],
  "checks": ["eligible"],
  "cases": [
    {"id":"a","inputs":{"cart":"A","history":["set"]},"reference":{"eligible":true,"audit":1},"observed":{"eligible":true,"audit":1}},
    {"id":"b","inputs":{"cart":"A","history":["set","restore"]},"reference":{"eligible":true,"audit":2},"observed":{"eligible":false,"audit":2}},
    {"id":"c","inputs":{"cart":"A","history":["clear"]},"reference":{"eligible":false,"audit":3},"observed":{"eligible":false,"audit":3}}
  ]
}
```

In `state_report.history_pairs`, inspect `split_witness` (a, b) and
`collapsed_witness` (b, c). The port separates two histories that should
agree and merges two that should differ. Replaying **b** checks both.
The third pair (a, c) differs on both sides. One incorrect row accounts
for two changed relationships.

* `total` counts unordered row pairs within each typed key. `compared`
  requires both results for both rows. `missing` counts the rest. With
  no comparable pairs the comparison stays incomplete.
* `collapsed`, `split`, `both_equal` and `both_different` partition those
  compared pairs by equality **within** each implementation on the selected
  fields. Always check `value_mismatches` over `value_rows` too. Reversing
  every boolean preserves all pair relationships. These two row counts
  include singleton keys. With no comparable rows the mismatch count is null.
* Each side also counts its own comparable pairs, selected differences
  and `hidden` differences visible only in other fields. Here each side
  hides one audit difference. Those counts can include pairs missing on
  the opposite side. Keep them separate from direct and probe comparisons
  in `check_report`. A hidden difference may be incidental.

Use the same document with `roam --json algo --cases ../pairs.json`
or `roam --json fingerprint --cases ../pairs.json`. Both read the target
from the document. `math` is the older alias for `algo`.
`--counts-only` puts the counts under `counts.state.history_pairs` and
omits the witnesses. Preserve the full report locally for replay. Check
that each history is feasible and the reference independent before
treating a changed relationship as a migration defect.

### Choose actions and fields for the next replay

Use `followups` when you can reset each starting history and try the same
actions independently. A continuation probe follows two histories through
an ordered sequence. A follow-up matrix starts fresh for each action.
Keep the starting screen, event and parameters in the action's meaning.
Pressing Enter from two different fields can have different effects.

In this synthetic example two shopping carts have the same total. Saving
them exposes which credit is retained. The receipt number changes on
every row and would make a poor test of the business rule. Use the actual
target and file digest in a local document outside the indexed tree.

```json
{
  "target": "billing.py:eligible",
  "sha256": "<billing.py digest>",
  "task": "membership",
  "reference_kind": "agreed",
  "reference": "Example cart carry rule",
  "checks": ["total"],
  "followups": {"history":"past","action":"event","consider":["credit"]},
  "cases": [
    {"id":"a","inputs":{"past":"new","event":"view"},"reference":{"total":0,"credit":0,"receipt":1},"observed":{"total":0,"credit":0,"receipt":1}},
    {"id":"b","inputs":{"past":"restored","event":"view"},"reference":{"total":0,"credit":0,"receipt":2},"observed":{"total":0,"credit":0,"receipt":2}},
    {"id":"c","inputs":{"past":"new","event":"save"},"reference":{"total":0,"credit":0,"receipt":3},"observed":{"total":0,"credit":0,"receipt":3}},
    {"id":"d","inputs":{"past":"restored","event":"save"},"reference":{"total":0,"credit":5,"receipt":4},"observed":{"total":0,"credit":0,"receipt":4}}
  ]
}
```

Run `roam --json case-table billing.py:eligible --cases ../pairs.json`.
The full comparison already detects a difference in **d**. On total alone
no action separates the histories. In `followup_report`, `next.kind` is
`observe` and `field_review.add` recommends credit. Move `credit` into
`checks`, remove it from `consider` and rerun. The selected action is now
`save`. Inspect **c** and **d** together to reproduce the lost distinction.
After a correction, repeat **all four** cases to test the other path too.

#### Run the loop

1. **Declare the whole experiment.** Name distinct top-level input fields
   for `history`, `action` and optionally `repeat`. Use 2–16 histories,
   1–12 actions with simple names, and at most 256 rows in total. Keep all
   other inputs fixed. Supply one row per combination of history, action
   and repeat. If a combination is impossible, split the experiment into
   feasible groups. Leave a missing answer out of its row. A declared
   result field containing JSON null is a measured value.
2. **Freeze the layout.** Copy `followup_report.plan_sha256` into
   `followups.plan_sha256` before collecting more results. This optional
   pin covers the target name, task, axes, checks, considered fields,
   IDs, inputs and alternative predictions. Row order is immaterial.
   Reference metadata, measured answers and source revisions can change.
   Verify each run's source and dependency digests separately. Review and
   repin intentional changes to the layout.
3. **Act on the next step.** Rerun after each independent answer or change.
   Use the same input with `roam --json algo --cases ../pairs.json` or
   `roam --json fingerprint --cases ../pairs.json` for their paired views.

| `next.kind` | Action |
|---|---|
| `resolve_conflict` | Reproduce the two named repeats. Look for an uncontrolled input or timing difference. Keep the contradictory observations. |
| `capture` | Obtain the missing results for the named side and IDs. The ranking prefers the greatest number of newly comparable cross-side pairs, then same-side pairs, then fewer missing repeats. Gains assume the new repeats agree. |
| `obtain_reference` | Get a genuinely independent answer. Set `reference_kind` to its actual basis and update the reference description when adding it. |
| `inspect` | Replay a collapsed or split pair, or a direct value mismatch even when every relationship is preserved. |
| `observe` | Review the additional fields before widening the checks. Keep incidental values such as timestamps out of the candidate list. |
| `extend` | Try another action or explain why the remaining histories should agree. Inspect `unchallenged` for alternatives the selected fields cannot distinguish from the observed build. |
| `replay` | Use `selected_ids` for a focused rerun. Run the entire matrix after changes. |

#### Interpret the counts

Each cell represents one history and one action. A side is stable only
when all planned repeats are present and agree on the checked fields.
`counts.stable_cells` requires both sides. `mismatched_cells` compares
only those stable cells. Direct row differences remain visible in the
main comparison even during a conflict.

For each side, `distinct` counts history pairs separated by at least one
action. `tied` requires agreement under every action. Remaining pairs are
`unknown`. Matching on partially overlapping evidence is not transitive.
`paired`, `collapsed` and `split` count pairs **per action** with both
sides stable. The denominator is `planned_pairs`, the number of history
pairs multiplied by the number of actions. Repeats do not inflate it.

Roam minimizes the number of actions needed to preserve each measured
distinction on each side, every action with a direct disagreement, and
at least one observable difference from each distinguishable alternative.
Ties break by action name. Provisional selections use only stable evidence.
An empty selection means the current checks found no distinction to keep.
No selection justifies dropping other tests. Use `alternatives` for known
incorrect outcomes as well as competing translations. The translation
plan separately uses full results to test predictions against references.

Optional `consider` names up to six additional output fields, with at
most sixteen including `checks`. The field review waits for complete,
consistent primary results and excludes candidate fields that vary across
repeats. It seeks the fewest additional fields that expose all reachable
history distinctions, hidden direct mismatches and observable alternatives.
`field_review.tradeoffs` shows when adding more fields reduces the number
of actions. Choose a feasible observation and rerun with the revised
checks. The comparison assumes equal costs per action and makes no claim
about elapsed time. `--counts-only` shares `counts.followups` without
the case IDs, field names, action names, control names or plan digest.

## Check a rollout and its return paths

A new reader can produce the right result and still leave a cache the old
reader misinterprets. Check both directions before choosing an order.
Use one local UTF-8 JSON file for both reviews. Neither command needs an
index or runs the target. For example, save this model as `rollout.json`.

```json
{
  "schema": "roam-transition-v1",
  "axes": {"reader": ["old", "new"], "cache": ["old", "new"]},
  "checks": ["count", "members"],
  "observations": [
    {"at": {"reader": "old", "cache": "old"}, "values": {"count": 2, "members": "AB"}, "status": "pass", "evidence": "baseline"},
    {"at": {"reader": "new", "cache": "old"}, "values": {"count": 2, "members": "AB"}, "status": "pass", "evidence": "upgrade"},
    {"at": {"reader": "new", "cache": "new"}, "values": {"count": 2, "members": "AB"}, "status": "pass", "evidence": "rewrite"},
    {"at": {"reader": "old", "cache": "new"}, "values": {"count": 2, "members": "AC"}, "status": "fail", "evidence": "downgrade"}
  ],
  "cutover": {
    "start": {"reader": "old", "cache": "old"},
    "goal": {"reader": "new", "cache": "new"},
    "transitions": [
      {"from": {"reader": "old", "cache": "old"}, "to": {"reader": "new", "cache": "old"}, "phase": "forward", "status": "pass", "evidence": "switch"},
      {"from": {"reader": "new", "cache": "old"}, "to": {"reader": "new", "cache": "new"}, "phase": "forward", "status": "pass", "evidence": "warm"},
      {"from": {"reader": "new", "cache": "old"}, "to": {"reader": "old", "cache": "old"}, "phase": "rollback", "status": "pass", "evidence": "switch-back"},
      {"from": {"reader": "new", "cache": "new"}, "to": {"reader": "new", "cache": "old"}, "phase": "rollback", "status": "pass", "evidence": "restore-cache"},
      {"from": {"reader": "new", "cache": "new"}, "to": {"reader": "old", "cache": "new"}, "phase": "rollback", "status": "fail", "evidence": "reader-only"}
    ]
  }
}
```

```console
roam states rollout.json --using count
roam --json cutover rollout.json
```

The count misses all three pass/fail pairs. Checking membership separates
those pairs. The other three pairs have identical readings. The supported
route switches the reader first. Returning from the goal requires restoring
the cache before reversing the reader switch. The failed shortcut stays
visible. Remove the `switch-back` step and the return from the intermediate
state becomes unknown.

### Read the two results separately

- `states` compares each pair only on checks with known readings on **both**
  sides. It returns an exact minimum by number of checks covering all
  distinguishable pairs. Lexical order breaks ties. Repeat `--using` to audit
  an existing selection and find a smallest extension. The first ten missed,
  tied or unresolved examples appear under `witnesses`.
- `outcomes.minimum_checks` covers every observed pass/fail pair.
  `pass_boundary.minimum_checks` also requires separating each pass from each
  unknown. A null minimum means there are no relevant pairs or at least one
  pair cannot be separated. Check the denominator and `unseparated`.
  Even a perfect split on these rows may reflect how the outcomes were
  labelled. Test on independent cases before using a check to make decisions.
- `cutover` finds a shortest declared forward route for which every state,
  including the goal, can return to the start using passing rollback steps.
  `goal_return_path` lists states in travel order from the goal back to
  the start for a supported route. Otherwise the list is empty. For a
  return from an earlier step, follow `from` and `to` in `return_steps`.
  This list shares common suffixes. A step with phase `both` may be
  used in either phase in the **same direction**. Declare the reverse
  separately. Step counts include both phase entries.
- `supported` applies only to the route shown. `unknown` means a path or
  observation is missing and could affect the choice. `blocked` means
  failures rule out all declared candidate routes. For the last two results
  the path, if present, illustrates the problem. Inspect `issues`,
  `failed_examples` and `shared_evidence` before using a result. The latter
  two lists each show at most five examples.
- A valid review exits zero even for a blocked route. Inspect
  `summary.status` and `summary.partial_success`. Unknown results outside a
  supported path or evidence IDs reused across different directed endpoints
  still warrant review. Invalid input exits 2. Use `--json --budget 0` for
  the complete CLI response. The full MCP preset exposes `roam_states` and
  `roam_cutover`.

### Supply the observations

Use 1–8 axes, 1–32 values per axis, 1–16 distinct checks and up to 128
allowed combinations from a product of at most 4,096. An optional `exclude`
array contains up to 128 nonempty partial assignments. Each removes all
matching combinations. For instance, `[{"cache":"old"}]` removes both
old-cache states. Remove any observations and transitions referring to
excluded states. Keep untested combinations in the model. Include any
history that changes a result as an axis.

Each observation binds every axis once. Supply at most one observation per
combination. Omitted observations and omitted or null readings are unknown.
A Boolean, an integer and a string are distinct even when they look alike.
Use identifiers of 1–96 ASCII letters, digits, dots, underscores or dashes
for names, axis values, string readings and evidence references. Use opaque
IDs for private data. Results include labels and evidence IDs but omit
reading values. Keep the file within 1 MiB.

Record `pass`, `fail` or `unknown` against your acceptance criteria. Omitted
observation status defaults to unknown. A pass with missing readings stays
unknown. Supply an evidence ID for any measured value or known outcome.
The optional `cutover` object is required by the route review. Supply up
to 1,024 directed transitions with explicit statuses and distinct endpoints.
Roam hashes the input file for comparison. The caller must check the
underlying evidence, including the freshness of each capture, and test
interruption and concurrency separately.

## Find possible counterparts across source trees

Use a local JSON plan to ask which named routines deserve a side-by-side
review. For example, save this as `plan.json` in the parent directory of
both checkouts.

```json
{
  "sources": ["old/orders.prg", "old/panel.scx"],
  "targets": ["new/Invoice.php", "new/checkout.ts"],
  "limit": 3
}
```

Run `roam --json --budget 0 fingerprint --counterparts plan.json`.
For a plan on standard input use `--counterparts -` from the parent
directory. MCP accepts a local file through
`roam_fingerprint(counterparts="plan.json")`. This mode reads files
directly and needs no index. Use it separately from topology and case
options. Keep the report local. Names, rare terms and paths can disclose
private code.

Supply two disjoint lists of literal relative paths with forward slashes.
Use FoxPro PRG/MPR, paired SCX/SCT or VCX/VCT (list only the main file),
Python, PHP, JavaScript, TypeScript, TSX or inline Vue scripts. Match
named declarations, including common JS variable and object property
functions. Anonymous callbacks, dynamic dispatch and top-level scripts
can escape this view. A file with zero recognized procedures adds no
searchable bodies. Check `files`, `unexamined` and `summary.partial_success`
before using the ranking. A Vue external script makes the component
unexamined. List the script directly.

- Each lead needs at least two distinct shared words after case folding,
  underscore removal and common-word filtering. Executable string literals
  can contribute terms. Terms include parameter names. Matching call order
  uses adjacent call-like words in source order. It cannot establish runtime
  ordering, receiver identity or equivalent calculations.
- A bare filename and line in a target body comment, such as
  `orders.prg:42`, gets priority only for a unique source basename and
  an unambiguous innermost physical declaration. Verify the cited revision.
  The next tier requires shared words to cover at least half the distinct
  terms on **each** side. This rule distinguishes broad vocabulary matches
  for review. It has no calibrated probability. Within each tier sum
  `1 + ln((target procedures + 1) / (target frequency + 1))` per shared
  term and add one per distinct shared adjacent call pair.
- Inspect `basis`, up to six rare terms, up to three source pointers and
  the two sets of line numbers. FoxPro term locations point to the first
  line of a continued statement. Memo lines start at one inside the
  method. Use its half-open byte range in the companion file to distinguish
  duplicate names. The file digest covers the packed pair.
- `candidate` and `weak_overlap` are review leads. `ambiguous` means the best
  rank tied, including ties beyond the display limit. `insufficient` means
  the source had fewer than two terms. `none_found` means no recognized target
  met the minimum under this plan. A missed target file makes an otherwise
  empty result `unknown`. A wholly unavailable side exits 2. A missing
  lead cannot prove a feature is missing.

The default limit is three per source, adjustable from one to ten.
Check `omitted` on each procedure. Use up to 128 source and 512 target files,
512 source and 20,000 target procedures, two million term matches, 1 MiB
of plan JSON, 8 MiB per file including companions and 32 MiB total.
Different panels change the weights. Pin the inputs for comparisons.

For a promising wrapper, index the target checkout, use `roam context`
on the wrapper and follow a named call with `roam trace`. Check behavior
with [separate program runs](#compare-separate-program-runs), including
at least one case that should distinguish the implementations.

## Explain a fingerprint comparison

Save a baseline with `roam fingerprint --export baseline.json`. Compare it
using `roam --json fingerprint --compare baseline.json`. Use the raw export
and a distinct path for any new export. Missing metrics, invalid coordinates
and comparison errors can make the score unavailable.

Inspect `largest_contributor`, each metric's `squared_distance_share` and
`similarity_clipped`. A single coordinate can account for the entire
distance and push the displayed similarity to zero. The shares explain the
score before clipping. They cannot establish which changes caused the
difference. Check source scope and freshness independently. Similar
topology alone cannot establish equal behavior.

## Graph scope and work planning

Propagation cost in the cycles helper counts reachable ordered pairs of
different vertices divided by `n * (n - 1)`. The value is zero for fewer
than two vertices. A cycle never adds a vertex as its own dependent.
The helper estimates this fraction above 500 vertices using a seeded
sample of source vertices. Renumbering symbols can change the sample.
For `roam simulate`, if either side exceeds 500 vertices, the command
skips the propagation comparison and reports partial success. An absent
delta gives no evidence that reachability stayed constant.

`observability-opt` reports raw-print **review candidates**, not confirmed
debug leftovers or instructions to replace a CLI's output. Python findings
require a bare-name `print` call in the parsed syntax tree. Docstrings, string
examples and comments are excluded; calls inside f-string expressions still
count. `evidence.detection_method` distinguishes `python_ast_call` from the
other languages' `line_pattern` heuristic. Neither establishes that the call
resolves to the builtin or that its output is unwanted. Other languages still
have string/block-comment limitations.

Unreadable sources and Python syntax the running interpreter cannot parse are
listed in `files_unreadable` / `files_unparsed`; JSON and MCP mark the result
partial and the verdict names the gap. Valid files can still contribute useful
findings. `source_files_scanned` counts harvested files, including unparsed ones,
not a complete-parse denominator. Profile, language and file limits define the
selected scope; a strict profile dropping heuristic findings is not a clean bill
of health. Predicate/persistence version 1.1.0 records this matching change.

The reusable resilience engine likewise marks unreadable selected sources as
partial while preserving findings from readable files. It is an engine-level
API; this does not introduce a new resilience CLI command or change its
text-pattern timeout detector into a parser-based check.

`cycles` uses the symbol import/call graph and labels cross-file actionability.
`cycle-break` uses the file dependency graph. Its `members` array is a component
inventory; `cycle_path` is a closed walk whose displayed adjacent edges actually
exist. Exact extraction recommendations have a size bound; a component without
a recommendation is not an instruction to cut arbitrary edges.

`partition` chooses a default of two to eight agents rather than allocating one
agent per disconnected component. Use `roam partition --agents 4` to set an
explicit team size. Partitions can still share files and depend on each other;
inspect conflict hotspots and merge order before assigning write access.
The `roam_partition` MCP wrapper defaults to an explicit four partitions;
it does not use the CLI's automatic count. Do not assume identical defaults
across CLI flags and MCP parameters.

For a file-level decomposition, use `roam split path/to/file.ts`.
`roam plan-refactor SymbolName` requires a symbol. `roam ask` recognizes camelCase,
CONSTANT_CASE, snake_case, and qualified member identifiers, but it is not a
general natural-language parser: review the selected recipe and resolved target.

`pytest-fixtures` batches adjacency reads by breadth-first frontier. Its chain
excludes the root, deduplicates shared dependencies/cycles, and retains minimum
depth and parent-discovery ordering with name-sorted children. The optimization
changes database work, not which fixture relationships the index can resolve;
static fixture reachability remains distinct from running pytest.

## Health projections versus history metrics

`roam understand` and `roam capsule` use the shared health calculation but do
not compute the spectral-history value that their answers never expose.
Capsules retain all exported health fields in both file and stdout output,
including path-redacted exports. Health scores and their
inputs retain the same definitions. Snapshot collection still computes spectral
history by default; this optimization does not replace a slow or unavailable
measurement with a made-up value, or change stored history semantics.

## Check whether a decision could prevent work

A report might sort thousands of names but use them only for JSON. A modal
can read a computed list while hidden. A codec can construct a buffer that
a setting later disqualifies. To find a place to measure, run from the
directory containing the sources. These examples use illustrative paths.

```bash
roam algo --avoidable-work src/report.py
roam --json math --avoidable-work ui/Picker.vue --avoidable-work src/codec.hpp
roam --budget 0 --json algo --avoidable-work src/report.py --callee collect_metrics --limit 0
```

For example, consider this Python function.

```python
def render(rows, verbose):
    names = sorted(rows)
    if verbose:
        return names
    return []
```

The `branch_only` row points to work on line 2, the flag on line 3 and a
read on line 4. Try an empty collection, a large one and an iterator that
raises. Count sorts with the flag both ways. Moving the sort into the branch
would change iteration and exceptions on the quiet path. Decide whether
those effects are required before changing the code.

| Source | Evidence in a row | What to check next |
|---|---|---|
| Python `.py` | A local comprehension or eager collection call has its observed reads in a simple branch, after a direct return, or behind a short-circuit flag. | `gate_defined_later` and `input_rebound_lines` flag ordering risks. Check aliases, mutations and exceptions even when both fields are clear. |
| C++ `.cc`, `.cpp`, `.cxx`, `.hh`, `.hpp`, `.hxx` | A conditional producer passes direct recursive results into a buffer. A later selection starts with a flag or call before inspecting that buffer. | Check whether the flag is stable and independent. Intervening references can include diagnostics. Preserve fallback, output bytes and decoding. One call site can execute many times. |
| Vue `.vue` with one inline setup script | A direct data binding sits beside an open or visible flag. A computed getter reaches a collection operation through local refs, or returns an imported helper call on a ref. | Inspect the helper before inferring cost. Check mounting, cached data, other bindings, watchers and multiple visibility flags. Compare closed, first open and reopen with changed data. |

Use `--callee NAME` to restrict Python or Vue to a bare call spelling you
already want to measure. It does not resolve dispatch or establish cost.
The default Vue review counts imported calls separately in
`summary.imported_projections`. Repeated rows may share one cached getter.
References in scripts are clues, including reads within the displayed chain.
A visibility prop or `v-show` alone does not establish when the child mounts.

This optional review parses the named working files directly. Repeat
`--avoidable-work` for up to 128 distinct relative paths below the current
directory. Use nonempty UTF-8 files up to 2 MiB each and 16 MiB combined.
JSON includes SHA-256 snapshots, one-based lines, issues and both file counts.
The first 30 rows appear by default. Check `summary.omitted` and use
`--limit 0` for all rows. A partial review retains completed files. When
no file can be reviewed the command exits with status 2. A zero count says
only that these patterns did not match. Dynamic calls, complex conditions,
aliasing and consumers outside the file can change the answer.

## Review repeated calls in C, C++ and Python

Suppose `pack(dst, capacity, src, length, level)` estimates the output size
and later writes the payload. To find calls that might share work, choose
the arguments that define the result. Run this from an indexed project,
using its relative path and function name.

```bash
roam --json algo --reuse-calls src/stream.cpp:encode --callee pack --input-slots 3,4,5
roam --json algo --reuse-calls src/stream.cpp:encode --callee pack --input-slots 3,4
```

The first query groups direct calls with equal arity and byte-identical
expressions for the source, length and level. The second drops the level.
If a group grows and `differing_slots` includes 5, inspect those modes
before combining any work. The locations and slot numbers let a reviewer
find the relevant calls without including argument text in the report.

For Python, target a function or a method by its indexed name. Use a
bare function name for the callee. For example, in a Roam source checkout
these queries compare database calls first by connection and then by
connection and statement.

```bash
roam --json algo --reuse-calls src/roam/commands/context_helpers.py:_file_pagerank_map --callee batched_in --input-slots 1
roam --json algo --reuse-calls src/roam/commands/context_helpers.py:_file_pagerank_map --callee batched_in --input-slots 1,2
```

The two calls use the same connection. One resolves paths to file IDs.
The other looks up ranks using those IDs. Matching the connection alone
groups two different operations. Python keyword and unpacked arguments
can change the meaning of a position, so those sites are skipped and
counted in `unsupported_arguments`. Comprehensions and generator bodies
are counted as nested scopes.

Use a unique indexed function or qualified name. The command checks the
file digest and parses the function body again. It matches the exact callee
spelling and skips member calls. `excluded_nested_sites` counts matching
calls in nested scopes such as lambdas separately from `total_sites`. A
zero group count can mean work moved behind a helper. The review does
not resolve overloads, expand macros or count loop iterations. Both arms
of a conditional compilation directive may appear. Check `partial_success`,
`insufficient_arity`, `omitted_sites` and `omitted_groups` before using a
count. Lines, byte columns and argument positions are one-based. The
default display shows up to 30 groups. `--limit 0` removes the group
limit while retaining the 256-site display cap.

Matching expressions can read different bytes after a write, or run on
mutually exclusive paths. Trace a representative workload. Check effective
settings, ownership, output capacity, side effects and retries after a
failure. Compare exact outputs and downstream behavior, then time the
complete operation including the cost of retaining the result.

## Comparing compression designs against a stated goal

Run `roam algo --compression-trials trials.json` or
`roam --json algo --compression-trials trials.json` on a local UTF-8 JSON
file. This CLI mode works without an index. It reads observations supplied
by the caller. It never loads an encoder, runs a decoder or inspects a corpus.

For example, assume both decoders reported the same digest as the input.
This synthetic example charges the model once. The second design saves
20 archive bytes but ships 25 extra bytes. The first design wins on total
size. A 15-byte model would reverse the result.

```json
{
  "baseline": "plain",
  "objective": "total_bytes",
  "limits": {"encode_us": 50},
  "trials": [
    {
      "name": "plain",
      "context": "cpu-a-v1",
      "input_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "decoded_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "archive_bytes": 100,
      "overhead": {"model": 0},
      "encode_us": 10, "decode_us": 4, "peak_bytes": 2048
    },
    {
      "name": "model",
      "context": "cpu-a-v1",
      "input_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "decoded_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "archive_bytes": 80,
      "overhead": {"model": 25},
      "encode_us": 30, "decode_us": 4, "peak_bytes": 2048
    }
  ]
}
```

- Supply 1–16 distinct trials and name the baseline. Use the same input
  SHA-256 and context label throughout. Choose the context to identify a
  fixed machine, workload, packaging convention and measurement protocol.
  Use short, non-sensitive labels (1–48 ASCII letters, digits, dots,
  underscores or hyphens, starting with a letter or digit). The JSON report
  includes those labels and the input digest. File limit is 1 MiB.
- Minimize one of `total_bytes`, `encode_us`, `decode_us` and `peak_bytes`.
  Apply any inclusive upper bounds using the same keys in `limits`.
  All counts use exact integers through 2^53 − 1. Archive bytes, measured
  times and measured peak bytes must be positive. Use `null` for unknown
  time or memory. Durations are microseconds.
- Total bytes equal archive bytes plus explicitly charged overhead. Use the
  same overhead categories for all trials (up to 12, `archive` reserved).
  Set absent costs to zero. Use `{}` when only the archive counts. Include
  every required model, dictionary, decoder, program and option byte with
  the correct multiplicity for the target. Exclude costs already in the
  archive. Roam cannot certify a cost boundary or a benchmark submission.
- `best` includes all feasible ties on the objective. `frontier` retains
  feasible trials for which no other feasible trial is at least as good
  on all four costs and strictly better on one. Missing measurements
  suppress the frontier and set `partial_success`. A missing required
  measurement or a decoded digest mismatch anywhere also withholds the
  ranking. A digest mismatch suppresses savings against that observation.
  Invalid or mixed inputs return exit 2. A valid comparison can have no
  feasible design. Inspect the summary before acting.
- `excess` reports each exceeded limit. When total bytes exceed the cap,
  `gap_after_removing` shows bytes still missing if a single component
  became free while the rest stayed fixed. A positive remainder rules
  out that cost reduction alone. Zero establishes no achievable design.
- To test whether two changes add up, include a top-level
  `"ablation": {"without_a":"no-a","without_b":"no-b","without_both":"neither"}`
  with four distinct measured trials including the baseline with both
  features enabled. The signed `interaction_bytes` is the joint removal
  penalty minus the sum of the two individual penalties, in charged
  bytes. Negative values mean the individual penalties overstate the
  combined loss. Verify that each switch actually prevents the intended
  work. Disqualifying an already computed result can affect archive size
  while leaving its cost in place.

Use equivalent round-trip checks and repeat timings under controlled load.
A result on one file establishes a comparison for those observations only.
Recheck on independent workloads before changing a default.

## How related commands count callers

When a name occurs in several files, try `roam symbol src/jobs.py:Queue.run`.
An explicit project path constrains the search before ranking and limiting
matches. Check the returned location and resolution. A bare filename may
match several directories and a partial symbol can still produce a fuzzy
navigation result. Use `./jobs.py:Queue.run` to specify a root file.
For `preflight` and `affected-tests`, give the exact path and name.
Include the class when methods in the same file share a name.

After updating Roam, run `roam index` to refresh Python call edges. Roam
can follow a direct call such as `Queue().run()` when a plain class and
its method are declared in that module with a unique, visible binding.
This rule leaves factories, inherited methods and ambiguous receivers
unresolved. Runtime changes to method dispatch can still invalidate a
static match. A zero caller count alone cannot establish that code is unused.

`context`, `guard` and `plan-refactor` derive test witnesses and dependent
counts from one reverse traversal per selected symbol within a command.
The traversal follows indexed edges, including cycles. Its dependent
symbol count excludes the target itself. Its file count includes every
distinct path containing another dependent symbol, including the target
file if a different dependent lives there. A path counts once across
all database batches. `impact` excludes the target file from its blast
file count. Compare like definitions when checking the results.

Test witnesses stop after eight hops by default. Dependent counts use the
full closure. `context` also checks which of the 50 highest-outdegree
entry candidates reach the target by at least one edge. File relevance
scores follow caller and callee paths separately, with different decay
rates. A path that switches direction does not qualify for either score.

In a shared process, successive commands such as `guard` and
`plan-refactor` may reuse a layer assignment for the same graph after
comparing its nodes and directed adjacency. The retained assignment is
limited to one live graph. Each caller gets its own dictionary. This
saves graph analysis only. Source freshness, symbol resolution, output
limits and risk decisions still belong to each invocation.

## Practical command checks

`test-impact` distinguishes an unavailable Git changeset from a measured empty
one. Invalid revisions, missing Git, launch errors, and timeouts return exit 6;
JSON carries `state: "diff_unavailable"`, `git_error`, and `partial_success: true`.
SARIF marks the invocation unsuccessful and includes a diagnostic notification.
MCP preserves the same incomplete state. An emitted `count: 0` on that path
counts output rows, not proof that no tests are affected. Valid empty ranges
remain successful; even a populated selection is a bounded static mapping, not
test execution or complete coverage. Paths are read as NUL-delimited records
so spaces and non-ASCII names survive Git's output quoting rules.

```bash
roam doctor
roam orphan-imports
roam verify-imports
roam --detail algo
roam --json ai-readiness
roam --json tx-boundaries
roam partition --agents 4
git diff | roam critique
```

Global flags such as `--detail` and `--json` go before the command unless that
command also declares a local flag. Use `roam semantic-diff --base HEAD~1` for
the structural Git comparison. `magic-numbers` defaults to the current directory,
respects discovery exclusions, and includes monorepo workspaces; an explicit path
narrows the scan. Frequency alone does not make common numeric literals bugs.

`mcp-setup` previews configuration by default; add `--write` only when you intend
to install it. Use the platform names printed by `roam mcp-setup`, such as
`claude-code`, `codex-cli`, `cursor`, or `gemini-cli`.

`hotspots` analyzes ingested traces. Use `weather` for the static
churn and complexity ranking.

After `roam --json ingest-trace trace.json`, check `resolution_counts` and
`matched_symbols`. A literal name needs one matching declaration after
applying any supplied path. Include a repository-relative file when
names repeat. Unmatched observations remain available to `why-slow`.
Re-ingest the original traces to refresh earlier matches. A file and
name match alone cannot verify which revision produced a trace.

| Question | Command | Interpretation |
|---|---|---|
| Which individual observations deserve inspection? | `roam --json why-slow --min-calls 100 --top 5` | Separate sources. Filters apply before the page limit. Check `indexed`. The score uses 1 ms when p99 is missing and keeps measured zero. |
| Which symbols rank differently by traffic? | `roam --json --detail hotspots --runtime` | One observation per matched symbol, ranked by call count. Check `unmatched_observations` for excluded rows. |
| Which optimization should I investigate? | `roam --json algo --task avoid-materialization` | Check the selected source and count in `evidence.runtime` where available. Measure the proposed change on representative inputs. |

When sources overlap, `hotspots` and `algo` use the individual observation
with the highest runtime score for a symbol. Its call count and latency
stay together. `observation_count` reports how many records competed.
Repeated imports of the same symbol from the same source update that
record. A high score can justify spending time on a measurement.
It cannot establish that a replacement is faster or preserves behavior.

`bus-factor` staleness is scoped to a directory's change history, not the person's
activity elsewhere. `ai-ratio` keeps legacy JSON keys for compatibility, but
`ai_ratio` and per-file `probability` are normalized heuristic scores; their names
must not be read as calibrated authorship probabilities.

For reproducible fixtures, private evidence placement, and test gates, see
[repository maintenance](../repository-maintenance.md).
