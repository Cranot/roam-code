# Reliable CLI calls for agents

## Automatic Claude hooks

The working-tree `roam hooks claude --write` installer writes an executable plus
an argument list, avoiding shell interpretation of Python and hook paths.
It migrates the exact historical Roam command and keeps other hook entries;
customized hook bodies still require explicit review. Keep Roam and its
compile-code consumer in the same Python environment and update both when
adopting this command format. Exec-form dispatch has been exercised with
Claude Code 2.1.263; older-client support is not established here.
This describes the coordinated source change, not a package-release announcement.

A configuration check does not establish successful hook execution. Inspect
UserPromptSubmit and Stop events and complete verification receipts: the agent
process can exit successfully even when a hook failed to execute. See
[verification evidence](concepts/verification-evidence.md) for acceptance limits.

## Choose a command

Start with the question, then narrow the output. Roam's existing CLI and MCP
interfaces share the same analysis; a second wrapper is not required.

```sh
roam ask "where is grep_cmd defined?"
roam grep --help
roam --json grep "protocolVersion" --max-results 5 --context 2 --max-packets 3
```

Use `roam surface --json` to discover the installed command inventory and
`roam <command> --help` (or `-h`) for its actual options. Use `--help-all` for
the expanded top-level list. CLI options are not interchangeable with Unix grep:

| Roam option | Meaning |
| --- | --- |
| `--max-results N` / `-n N` | Positive result limit, default 50; not a line-number switch |
| `--source-only` / `-s` | Search source files only; not error suppression |
| `--test-only` / `-t` | Search test files only; not sort order |
| `--context N` / `-C N` | Attach 0–20 surrounding source lines |
| `--max-packets N` | Return at most 1–20 unique context packets, default 8 |
| `--max-packet-lines N` | Cap each packet at 1–400 lines, default 120 |

Prefer long options in generated commands. A rejected flag is not an analysis
result: inspect the help and retry with a supported option.

## Share only the evidence needed for the decision

For paired comparisons, prefer `roam --json algo --cases ../pairs.json --counts-only`
when the recipient only needs totals. Direct comparisons accept up to
4096 cases with optional `checks` and `dependencies` in 1 MiB. Detailed
comparisons and analysis plans accept up to 256 cases in 1 MiB.
Require a successful exit, the expected
`summary.mode` of `paired_counts`, a fresh index and complete observations.
Inspect differences and the requested checks separately. Keep detailed
results and launch logs local. If an aggregate fails, report the missing
evidence. Obtain permission before sending a detailed report.
See [sharing guidance](network-boundary.md#before-sharing-evidence).

For a migration, [choose the next legacy observation](concepts/detector-evidence.md#choose-the-next-legacy-observation)
with `roam --json case-table path:symbol --cases ../pairs.json`. Supply
candidate predictions under `alternatives`. Check `translation_plan.challenge_ids`
to test the current port or `selected_ids` to distinguish all separable
candidates. Verify the input can occur, collect an independent answer
and rerun. Keep tied candidates and missing observations open. A single
remaining candidate can still be wrong.

When two workflows end at the same total, repeat the same edit after
each workflow. Supply `state_key` and `checks` to
[compare outcomes across histories](concepts/detector-evidence.md#compare-outcomes-across-histories).
Replay the IDs in `state_report.history_pairs` and check row mismatches
even when the grouping is unchanged.

For a repeatable comparison across workflows, declare the history and
action fields in [`followups`](concepts/detector-evidence.md#choose-actions-and-fields-for-the-next-replay).
Read `followup_report.next`, resolve conflicting repeats or collect the
named result, then rerun the same pinned plan. Use `selected_ids` to
reproduce the difference. Keep the full set for checking the repair.

For a [release recheck](concepts/verification-evidence.md#recheck-a-correction-against-the-reviewed-build),
run `roam --json evidence-doctor --recheck` with the owner's required tests,
artifact, configuration, test sources and saved pytest reports. Keep
`failed` separate from `incomplete`. Both can require action. A match
establishes agreement of supplied evidence. Verify the trusted job and
actual rollout separately before describing the fix as deployed.

## Read totals separately from returned results

Grep's JSON summary exposes `total`, `shown`, and `omitted_matches`. With
`--group-by symbol`, it also exposes `total_groups`, `shown_groups`, and
`omitted_groups`. `--max-results` caps the match list and group list separately.
Each group contains a total hit count and up to three samples; it is not a
second full copy of every match. Text output shows up to two samples per group.

Context packets are generated from the returned match list, not every group.
Their summary separately reports omitted packets and truncated/unreadable
source. A result cap is a presentation limit, not evidence that the remaining
matches were checked or are unimportant. Narrow the pattern/glob before raising
limits. Source-only and test-only filters appear in non-empty verdicts.

Search execution errors are different from zero matches. Missing executables,
timeouts and non-success exit codes produce an incomplete/partial verdict with
`partial_success: true`. Valid matches emitted before an engine error are kept.
An unreadable path must not turn thousands of real matches into a clean empty
result. `refs-text` requires review after such a failure; `delete-check --ci`
refuses with exit 5 in text, JSON and SARIF, including when no surviving match
was confirmed. Fix the reported search error and rerun before approving removal.

### Read `refs-text` as reference evidence, not deletion permission

The working-tree `static_reference_evidence_v2` meaning is recorded in
`summary.verdict_definition`. This is a source contract, not an announcement
that an older installed package has been repaired.

- `SAFE-TO-REMOVE` retains its legacy name but means **no source-code matches
  in the selected text-search scope**, not approval to delete. Inspect any
  non-code hits and establish the scope needed for your change.
- `REVIEW` includes source hits with unknown reachability and hits not reached
  in the indexed graph. No indexed caller is not proof of no runtime caller.
- `LOAD-BEARING` retains observed indexed reachability/importance even if other
  references are unresolved. A positive finding is useful without being complete.

Read each result's `resolution`, `unresolved_code_references` and
`partial_success`, as well as the aggregate `summary.partial_success`.
With `--per-match-detail`, `reachable: null` means there is no enclosing indexed
symbol: the file may be omitted, its syntax unsupported, or the hit outside a
symbol span. It is not `false`. The unresolved count survives compact output
and budget-shortened detail in the summary. An unrelated unsupported file with
no matching reference does not invalidate a confirmed positive observation.

`summary.search_scope` records the engine's population and requested globs.
Git searches tracked nonbinary files; ripgrep uses its searchable-file rules;
the last-resort scan is limited to indexed files. Its `complete` flag describes
reported search execution, not whole-repository coverage or a file-count census.
Search completeness and graph resolution are separate. Match counts are observed
references, not files scanned. A missing scan population cannot establish broad
absence. Full JSON keeps the source/index freshness channel; compact output is
not a substitute for establishing freshness before acting.

An explicitly requested `--reachable-from` entry is resolved even when the text
search finds no matches. An unresolved entry returns `state: "unresolved_entry"`,
`partial_success: true` and exit 1; it does not turn into a completed negative.
With a valid entry, an empty search retains that anchor in its summary.
MCP `roam_refs_text` uses literal matching by default; `fixed=false` selects
the CLI's explicit `-E` regex mode. Omitting the CLI's `-F` option is not enough
to enable regex because literal matching is the default.

```sh
roam --json grep "initialize" --glob py --source-only --max-results 5
roam --json grep "initialize" --group-by symbol --rank-by importance --max-results 3
```

The [AXI design principles](https://github.com/kunchenguid/axi) informed these
improvements to help discovery, bounded output and explicit counts. This is not
a claim of AXI conformance, a new output format, or a promise that every short
flag matches another CLI. For evidence limits, see [detector evidence](concepts/detector-evidence.md).

## Check the work after an edit

### Select tests for staged changes

Use `roam --json affected-tests --staged` to get test files and runner commands.
Read `summary.state` and `summary.partial_success` before relying on the
selection. A successful empty comparison reports `no_staged_changes`. A Git
read failure reports `git_error`. Staged paths absent from the index appear in
`unindexed_staged_paths`, alongside any test suggestions for paths Roam could
resolve. Refresh the index and check the remaining paths. A clean query
can still miss runtime inputs.

For shell output, use `roam affected-tests --staged --command`. JSON callers
can read `test_commands` and `unknown_runner_files` directly. A suggested
command still needs to run before its result counts as verification.

In the default MCP preset, call `roam_prepare_change` with `staged=true`.
A staged-only request runs preflight. Its summary lists the context and
effects checks that require a symbol. On a partly indexed change, preflight
reports overall risk as `UNKNOWN` and gives the indexed subset its own risk
rating. Inspect the missing paths before relying on that rating.

### Try a release handover with a disposable project

A client asked for **2.0.0**. The build job says **2.0.0** and the
package still says **1.0.0**. Which test would you look for? If both
files said **2.0.1**, would you sign off?

Run this as a Python 3.11+ script, or paste it into `python -` and
end input with Ctrl+D on Unix or Ctrl+Z then Enter on Windows. The
example creates its own temporary directory and removes it afterwards.
It reads no customer repository. With Roam installed in that Python
environment, it also needs Git and makes a local commit in the temporary
repository. Indexing may require a [parser download](network-boundary.md).
Use the current development checkout for the new file input suggestions.
The standalone comparison works with Python alone. Use `python -I -S -`
to skip installed packages.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
import importlib.util
import json
import subprocess
import sys

with TemporaryDirectory() as folder:
    root = Path(folder)
    workflow = ".github/workflows/release.yml"
    (root / workflow).parent.mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "tests/test_release.py").write_text(
        "from pathlib import Path\n"
        "import tomllib\n"
        "root = Path(__file__).resolve().parents[1]\n"
        "def test_release():\n"
        "    version = tomllib.loads((root / 'pyproject.toml').read_text())['project']['version']\n"
        "    assert (root / '.github/workflows/release.yml').read_text().strip() == 'name: ship-' + version\n"
        "if __name__ == '__main__': test_release()\n"
    )
    def run(*cmd, check=True):
        return subprocess.run(cmd, cwd=root, text=True, capture_output=True, check=check)

    def write_pair(package, job):
        (root / "pyproject.toml").write_text(f'[project]\nname = "demo"\nversion = "{package}"\n')
        (root / workflow).write_text(f"name: ship-{job}\n")

    target = "2.0.0"
    write_pair("1.0.0", "1.0.0")
    if importlib.util.find_spec("roam"):
        run("git", "init", "-q")
        run("git", "add", "tests", "pyproject.toml", workflow)
        run("git", "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid", "commit", "-qm", "base")
        write_pair("1.0.0", target)
        run("git", "add", workflow)
        run(sys.executable, "-B", "-m", "roam", "index", "--force")
        out = run(sys.executable, "-B", "-m", "roam", "--json", "affected-tests", "--staged")
        data = json.loads(out.stdout)
        print("Suggested files:", data["test_files"])
        print("Limits:", data["summary"]["verdict"])
    else:
        print("Roam unavailable. Running the independent example only.")

    for package, job in [("1.0.0", target), (target, target), ("2.0.1", "2.0.1")]:
        write_pair(package, job)
        result = run(sys.executable, "-I", "-B", "tests/test_release.py", check=False)
        if result.returncode and not result.stderr.strip().endswith("AssertionError"):
            raise RuntimeError(result.stderr)
        agree = result.returncode == 0
        print(package, job, "agree", agree, "requested", agree and package == target)
```

With this checkout the suggestion includes `tests/test_release.py` and
a warning about configuration. The example runs the known test directly,
so you can see the outcome even if your version misses the file.

| Package | Job | Do they agree? | Does the pair match the order? |
|---|---|---|---|
| 1.0.0 | 2.0.0 | No | No |
| 2.0.0 | 2.0.0 | Yes | Yes |
| 2.0.1 | 2.0.1 | Yes | No |

The workflow file is a label for this exercise. No job ran or artifact
was published. For a real handover, get the target from the requester.
Ask the incoming engineer or agent to explain which assertion covers it,
show a change that the assertion rejects, and preserve the normal release
checks. If no target was supplied, report agreement and leave acceptance
open.

### Interpret file input suggestions

On staged changes and exact file targets the development CLI can add a
`FILE_INPUT` entry. Its `via` field gives one matching input path. Roam
scans indexed Python and JavaScript tests in the working tree. Keep the
index current and confirm the files on disk match the change under review.
The scan can add work in large suites. It recognises a limited set of
literal Python pathlib reads, path arguments in simple subprocess calls,
and Node `fs.readFileSync` calls using a relative URL and `import.meta.url`.
A file argument may be an output. A branch may never run. Computed paths,
aliases, helpers and changed working directories can defeat the match.
Calls to imported helpers named `repo_root`, `project_root` or
`find_project_root` without arguments are treated as possible repository
roots. Roam does not invoke them to verify the directory.

Check `summary.file_input`, `unverified_config_paths` and
`uninspected_test_paths` when present. Workflow configuration can require
broader checks even with a known reader. A false `partial_success` value
only describes the query. Keep required checks even when the candidate
list is empty. A plain JavaScript test with an explicit `node:test` import
can receive a `node --test` suggestion when no project runner takes
precedence. Review project setup and unknown runners before execution.
The new file scan is specific to `affected-tests`. Other commands can
use different selection rules.

For MCP, use the `review` preset and check that `roam_affected_tests`
appears in the tool list. The default `core` preset omits it.

### Analyze a committed change in CI

In the unreleased checkout, `roam --json --budget 0 dogfood --input change.diff`
runs the combined audit with PR analysis of that saved diff. Generate it from
explicit base and head commits with `git diff --no-ext-diff --no-textconv` and
check that Git succeeded and the file is nonempty before using it. Without
`--input`, PR analysis still uses uncommitted changes; a clean checkout is not
evidence that a committed patch was checked. An empty input remains incomplete.

MCP `roam_dogfood` accepts the diff as `diff_path`. Its existing `input_path`
still means rules YAML (`--rules`), not a patch. Keep PR analysis enabled when
supplying a diff. Inspect `summary.partial_success`, failed/incomplete sections
and the nested scan scope before acting; uncapped output does not repair a
missing dependency or expand the indexed population.

For repositories with larger documentation files, the unreleased checkout's
`ROAM_STALE_REFS_MAX_BYTES` environment variable sets a finite per-file budget
for ordinary stale-reference scans, including source and anchor reads. It
accepts 1–16,000,000 bytes and defaults to 1,000,000; JSON records
`summary.max_file_bytes`. This does not change indexing limits. Oversized or
unreadable observations remain incomplete. Nondefault budgets refuse `--watch`,
`--check-external` and `--fix`, whose secondary readers retain the default limit.

### Run the selected verification checks

`roam verify --auto` chooses checks for the files that changed. Depending on
the change, these include:

- **naming** — against the codebase's own per-language convention (sampled
  from production code only: test/vendored/generated files neither vote nor
  get flagged, framework lifecycle names like `setUp` are never touched)
- **imports** — check that imports resolve to
  the index, the stdlib, or a declared dependency. A module path that
  resolves to nothing fails as a likely hallucination; near-miss names get
  fuzzy did-you-mean candidates
- **error handling / syntax / complexity / cycles / duplicates** — scoped
  structural review with honest disclosure when any sub-check could not run
- **secrets** — a leak gate over every touched file: credential shapes
  (cloud keys, tokens, PEM blocks) fail the check, and an optional
  repo-local `.roam-leak-patterns.py` catalogue catches the strings *your*
  project must never publish
- **patterns** *(advisory, `--deep`)* — the algorithm/idiom catalog scoped
  to the diff: N+1 query shapes, loop-invariant calls, string-concat loops,
  each with a candidate approach and a fix sketch

For TypeScript changes, inspect `summary.typescript_call_compatibility`.
The automatic breaking guard compares supported, directly exported named
functions with the Git baseline. When it sees a definite increase in the
required argument count, Verify exits 5 and identifies the function. Run the
project's native type check to determine which callers, if any, need updating.
A deliberate signature change can remain incomplete in Roam even after the
compiler accepts all callers. Overloads, inherited methods and wider type
changes need the project's type check too. An explicit `--checks breaking`
request stays incomplete for TypeScript targets and preserves any findings
from the Python part of a mixed change.

**The fix loop.** Wired via `roam hooks claude --write`, findings come back
to the agent as an actionable list — *fix, then re-verify* — and the gate runs
again on each correction (Claude bounds consecutive continuations). A
human-reviewed exception can be recorded in `.roam-suppressions.yml`, keyed by
**symbol** so it survives refactors that shift line numbers; automatic hook
corrections cannot alter suppressions, policy, baselines, or verification
scope. The compile hook remains fail-open. The edited-turn Stop gate is quiet
only on a complete PASS and blocks when verification is unavailable,
malformed, incomplete, or reports non-advisory findings.

To focus on your current change or manage findings already in the project:

```bash
roam verify --auto                      # changed files, auto-selected checks
roam verify --diff-only                 # only lines you changed vs HEAD
roam verify --changed-lines cli.py:40-90   # exact ranges (agent harnesses)
roam verify --baseline-write            # snapshot current findings as accepted debt
roam verify --new-only                  # then: only NEW findings fail
roam verify --report --severity fail    # whole-repo ranked punch-list (non-gating)
roam verify --off / --on               # pause / resume the loop repo-wide
```

**The commands that run beside it** in the same post-edit stance:

| Command | Role in the loop |
|---|---|
| `roam verify-imports --path src/roam/cli.py` | Check import resolution in one file |
| `roam delete-check --ci` | Gates a deletion diff on surviving references (exit 5 on BREAK-RISK or an incomplete check) |
| `git diff \| roam critique` | Clones-not-edited check + blast radius on the patch (exit 5 on high severity) |
| `roam verify --report --persist` | Writes findings to the registry so the **compiler** embeds them as `known_findings` in future envelopes — debt gets fixed opportunistically |

The test suite includes deliberately broken examples, clean examples that
should not be flagged, and checks that saved exceptions survive refactoring.
Those tests help prevent regressions; they do not measure every detector's
accuracy on unfamiliar repositories. [Detector evidence and limitations](concepts/detector-evidence.md)
explains where findings still need careful review.
