# Understanding roam-code

This is the orientation document for anyone, human or agent, who works on or
with roam-code. `AGENTS.md` says how to build it. This page says what it is,
why it is shaped the way it is, how its output must be read, how we talk about
it, and how it got here.

Originally written 2026-09-06 from the public docs, the source tree, and private working
records, then reviewed by independent adversarial rounds against the same
bytes. Public files are cited as `file:line`; line numbers are from the
working tree on that date and will drift. Statements marked *[internal]* come
from private records that are not shipped. This page describes the working
tree. Check installable capabilities against the actual published package
artifact; a newer Git tag or source change alone does not establish what
`pip install` gives you.

The opening perspective was updated on 19 December 2026. The earlier review
and dated measurements apply to their original versions.

## 1. The one card

**Roam gives coding agents a library of local tools for deciding how to
change software and checking what happened.** An index makes relationships
in the codebase available to query. A catalog of algorithms gives the agent
other implementations to consider and cases that might distinguish them.
Results from a real run can answer questions the source alone leaves open.
People supply the goal and decide which differences matter.

### Start with a decision

A team wants to replace checkout. Both versions refund €90 to the card.
The customer used €10 of store credit too. Someone needs to ask whether
the refund restores it. That single question changes the investigation.

| Question | What the agent can do with Roam | Where the answer comes from |
| --- | --- | --- |
| What could depend on this calculation? | Follow indexed callers with `impact` and inspect their source. | A possible path through code. Verify it in the application. |
| Is the replacement worth trying? | Use `algo` to investigate a repeated lookup. Try a code with two different discounts. | The agreed rule determines which match wins. Measure performance separately. |
| What actually changed? | Use `case-table --cases` with the same inputs and saved fields from both versions. | The test harness ran the code. Equal card amounts can hide different credit balances. |
| What should the next reviewer check? | Inspect related changes with `critique`, review the suggested tests and keep a regression case for the credit. | Re-run the case on a fresh capture. State which other paths remain untested. |

### Carry the decision into the next change

Suppose the new checkout stores credit balances in a different format.
The refund case passes after the upgrade. A rollback could still leave
the old checkout unable to read the new balance. Ask the team to try
the return journey with a real balance and record what the old version
reads. A successful restart answers a different question.

Use `states` to see which supplied observations tell those situations
apart. A small set of checks may distinguish every recorded pair and still
miss a rule nobody recorded. Use `cutover` to review the supplied paths
in both directions. A missing return test stays an open question. The
[worked rollout](https://roam-code.com/docs/command-reference#rollout)
shows the model, the failure and the order of the return steps.

Leave the agreed rule, a case that would expose a mistake, the evidence
for each version and a way to repeat the check. The next agent can then
test a new implementation without having to reconstruct the whole debate.

[Try the refund comparison](https://roam-code.com/docs/command-reference#refund-example)
or read the [case format](concepts/detector-evidence.md#compare-the-same-inputs-across-two-implementations).
These are separate tools a person or agent can combine. Connecting an MCP
server does not automatically run this investigation. Check the
[tool presets](mcp-tools.md) and use the CLI for workflows your client
doesn't expose. See [the product model](#the-product-model-behind-the-words)
for how to explain this in a different context.

### Why reuse matters as agents improve

Imagine an agent that can write a correct dependency walker in seconds.
It still needs to know which relationships matter in this repository, how
the framework registers code, where the walker misses connections and which
tests would expose those mistakes. If the next agent starts from scratch,
it has to earn that knowledge again.

**Today**, Roam lets an agent query a local index, inspect candidate
relationships, consider alternative implementations and select checks for a
change. Read the evidence in the context of the task. For example, a test
file can exercise a function yet never assert the behavior being changed.

**Over time**, the ambition is a curated library of engineering methods
that agents can discover, combine and challenge. A method could carry its
assumptions, examples where it works, counterexamples that exposed its limits
and a check that tells the next agent when to reconsider it. A more capable
agent might combine those methods to investigate questions that are too
expensive to pursue routinely today. That is a hypothesis worth testing.

Roam's potential can expand even when the code stays the same. A stronger
agent may combine tools that were previously useful only in isolation.
Research, a clearer understanding of the problem or a second look at a
failed experiment can reveal a new use for an existing method. When a model
improves, ask both what it can now do unaided and what it can do **for the
first time** with the library.

Consider replacing a repeated search with a lookup table. Roam can suggest
an alternative. The engineer still needs to ask what happens with duplicate
keys. A search might return the first match while the table keeps the last.
A useful future capability could generate that distinguishing input, compare
the two implementations and benchmark the surviving choices on the actual
workload. The reusable insight is **how to test the substitution**. Which
result is correct depends on the program.

When using Roam, ask **what can I establish for this change?** When improving
Roam, also ask **what should the next agent be able to do that I had to
figure out myself?** Sometimes a saved example is enough. Sometimes a shared
method opens up a whole class of investigations.

See [how agents use Roam](#3-how-an-agent-should-use-it) and
[what remains open](#9-potential-and-what-is-still-open).

### How to read the original design language

The earlier design phrase was "mechanical, instant codebase power, built for
coding agents." Its words describe intent and need the qualifications below;
in particular, "instant" is not a timing promise for every command.

- **Mechanical.** The static analysis is deterministic. There is no LLM SDK
  imported anywhere under `src/roam`. Two paths reach a model, both opt-in
  and both outside the static checks: MCP sampling, where the server asks
  the *client's* model only when the client supports it and
  `ROAM_AI_ENABLED=1` is set (`src/roam/mcp_extras/sampling.py:128-134`), and
  the benchmark command `roam bench-compile`, which launches `claude -p` per
  cell by design (`src/roam/commands/cmd_bench.py:94-101`). `roam ask` is "a deterministic
  intent classifier over a small recipe book" (`src/roam/ask/__init__.py:5`);
  `roam plan` and `roam compile` ship "zero model calls"
  (`src/roam/plan/__init__.py:5`). `roam retrieve` has an optional local
  gradient-boosted reranker; no trained model ships by default, and when
  the model or LightGBM is absent ranking falls back to the existing blend
  (`src/roam/retrieve/learned_ranker.py:9`).
- **Instant.** The word is in the project's first README (commit
  `12befe60`, 2026-02-09): "1 command. Instant. Zero round-trips." Today it
  means one index, then queries against
  it. Lightweight index queries are often under half a second on a warm
  index; broader analyses can take much longer, and CLI process startup alone
  can cost about 1.5 seconds on a slow Windows host (`README.md:849-853`).
  "Measure on your own machine before gating on these."
- **Power.** The breadth is deliberate. Small tools can share an index and
  serve many different engineering questions. Check the [MCP inventory](mcp-tools.md)
  for the tools exposed by each preset.
- **For agents.** Give the agent a question, let it choose a check and
  ask for an observation you can reproduce. The [first task](../README.md#try-a-task)
  and [website guidance](website-maintenance.md) use this division of work.
  Compare the complete task with the agent's usual approach before claiming savings.

Why mechanical: the owner's standing rule for every flow is to ask whether a
question can be answered mechanically before making a model call, because the
mechanical path usually exists and is not obvious *[internal, 2026-08]*. Roam
is where that rule became code. Structural knowledge that can be checked
hardens into a detector, and a detector fires or it does not, which makes it
cheap to run and, by design intent, hard to game.

Mechanical does not mean static-only. Roam can obtain evidence by executing
a fixed experiment or replaying observed behaviour: `calc-probe` compares
rounding idioms across installed runtimes and `calc-golden` compares a
candidate calculation with historical input and output cases
(`src/roam/commands/cmd_calc_probe.py:1`, `cmd_calc_golden.py:1`). Those
establish behaviour under the recorded cases and environment, not universal
correctness. The reusable asset is a question with an explicit observation
procedure and a stated scope, which is a second foundation beside the graph
and does not inherit the graph's resolution uncertainty.

## 2. What it is, in one screen

Roam is local code intelligence for coding agents and developers.
The CLI and MCP server share analysis, with different entry points and
tool availability. Local analysis requires no account or API key. See
[the network boundary](network-boundary.md) for initial downloads,
optional features and what depends on the connected agent.

A developer can enter through any of the questions below. For instance,
an unexpected value on a report is a reason to trace back to source.
A new implementation idea is a reason to start with a distinguishing test.

| Capability | What it supplies | Where in the code |
|---|---|---|
| Maps | symbols, calls, imports, dependencies, layers, clusters, git history, tests, effects, taint summaries, in 29 SQLite tables | `src/roam/db/schema.py`, `src/roam/index/indexer.py` |
| Checks | pre- and post-change analysis: blast radius, affected tests, clones, algorithmic risk, architecture drift, rules, conventions; gate behavior and limits are command-specific | `src/roam/commands/cmd_preflight.py`, `cmd_impact.py`, `cmd_critique.py`, `cmd_verify.py`, `src/roam/rules/` |
| Alternatives | Algorithm choices, costs, assumptions and example cases for supported tasks | `src/roam/catalog/`, `src/roam/commands/cmd_math.py` |
| Observations | Differences and missing answers in supplied cases, or runtime results from specific experiments | `src/roam/commands/cmd_case_table.py`, `cmd_calc_probe.py`, `cmd_calc_golden.py` |
| Evidence | tamper-evident records of what was checked: proof bundles, run ledger, ChangeEvidence packets, MCP decision receipts | `src/roam/proof_bundle.py`, `src/roam/runs/`, `src/roam/evidence/` |

Review is one workflow Roam can support. Its tools also serve investigation and
implementation choices before there is a patch to review. Code search, static
checks and coordination helpers exist in the package, but none alone defines
the product. Roam complements an agent and its other tools through a reusable
local code model, algorithmic and architecture analysis, an agent-facing tool
interface, and scoped change evidence. That combination is the product design;
command count alone does not establish value or a competitive moat.

### The pipeline

`roam index` runs one orchestrator (`src/roam/index/indexer.py`) in phases:
parse and extract symbols per file; resolve references into edges, with
framework post-resolvers and cross-language bridges; graph metrics (PageRank,
centrality); git history and Louvain clustering; effects and taint; health and
cognitive load; search indexes; then an `index_manifest` row recording
versions and step status. Index-backed commands follow one template:
`ensure_index()` → `open_db(readonly=True)` → query → `json_envelope(...)` or
text with a leading `VERDICT:` line (`AGENTS.md:299-322`). A few read other
sources (`roam commands` builds from manifests) or write (`roam vuln-map`
ingests into the index).

### The output contract

Default `--json` responses are `roam-envelope-v1` envelopes
(`src/roam/output/formatter.py:19-20`) with `schema`, `schema_version`,
`command`, `version`, `project`, `summary`, an auto-derived `agent_contract`,
and `_meta`. Compact output (`--agent` or `--compact`) drops envelope
identity fields and keeps `summary` and freshness metadata when available.
Timestamps and index age live under `_meta` so content keys stay
byte-stable for prompt caching (`formatter.py:1703-1706`), with two known
exceptions: MCP sampling adds a model-written `briefing` at top level
(`src/roam/mcp_extras/sampling.py:202-217`), and attestation payloads carry
their own timestamps.

`summary.partial_success` is present on every analysis envelope (schema-only
outputs such as `roam savings --schema` carry an empty summary). `truncated: true` has three
shapes, and only the first implies `partial_success`:

| `truncation_reason` | Cause | Recovery |
|---|---|---|
| `budget` | involuntary, the default 20,000-token JSON budget (`formatter.py:625-653`, `:1794-1809`) | `--budget 0` |
| `detail_mode` | intentional elision of detail lists; `partial_success` untouched (`formatter.py:2094-2125`) | `--detail` |
| absent | a command-level display limit such as `roam commands --limit`; `partial_success` stays false (`src/roam/commands/cmd_commands.py:78-117`) | the command's own limit flag |

Interpret a missing reason through the command's documented display-limit
contract, if one exists; otherwise keep completion unknown. Intentional detail
elision can answer a bounded question when all evidence needed for that question
is present. It does not establish complete delivery of the omitted detail.

Over MCP, two more shapes appear. A large result comes back as a handle
envelope (`schema: roam-code.com/spec/handle/v1`, `is_handle: true`,
`fetch_with`); fetch it with `roam_fetch_handle` before treating it as
analysis (`src/roam/mcp_server.py:3656-3680`). A failed call comes back as a
structured error inside a successful JSON-RPC result, with `isError`,
`status`, and `error_code`; check those before reading `summary`.

Exit codes (`src/roam/exit_codes.py`): 0 success · 1 error, including a
version-incompatible index · 2 usage, and also `roam doctor`'s blocking
environment check · 3 index missing, only when `ROAM_NO_AUTO_INDEX` is set ·
4 `needs_review` from the guard family · 5 gate failure · 6 partial · 130
interrupted. Under a gate flag, exit 5 fires on a measured violation **or** an
incomplete measurement: "An absent measurement is UNKNOWN, never a benign
CLEAN" (`exit_codes.py:193-206`). `roam exit-codes` prints the table from
source.

### The surface

| Quantity | Value | Source |
|---|---|---|
| CLI commands | 287 (280 canonical + 7 deprecated aliases), 7 categories | `roam surface --json`; `README.md:16` |
| MCP tools | 246 registered; the default `core` preset exposes 16 plus the always-on `roam_expand_toolset` | `README.md:16`; `src/roam/mcp_server.py:150-171`, `:355-356` |
| MCP presets | core, review, refactor, debug, architecture, compliance, compile-curated, full | `mcp_server.py:240-353` |
| Languages | 28 counted; 73 extensions map to 43 language ids; 23 extractor modules including the generic tree-sitter walker that covers the rest | `src/roam/index/parser.py:20`, `src/roam/languages/*_lang.py` |
| Tests | ~1,540 `test_*.py`, ~500 of them `test_w<n>_*` | `tests/` |

Counts in prose drift. The authoritative numbers come from `roam surface
--json` and the `auto-count` marker blocks that `dev/build_readme_counts.py
--check` maintains. Do not type a count into copy.

### What leaves the machine

Roam does not automatically upload repository source, telemetry, or
analysis results. A missing parser can trigger an automatic grammar
download, and explicitly selected features have the network paths below;
the full inventory is `docs/network-boundary.md` (`:15-23`): the first parse of a language downloads a
checksum-verified grammar bundle; `roam version --check`, `roam metrics-push`,
and the GitHub check-run poster are explicit online commands; `roam
bench-compile` launches `claude -p`; `roam pr-analyze
--diff-from-pr` and `roam pr-replay --github-reviews-gh` fetch through `gh`;
`roam stale-refs --check-external` sends requests to URLs found in files, and
a repository config file can enable it without a flag; keyless signing talks
to OIDC, Fulcio, and Rekor; MCP summarisation sends the report to the
client's model when `ROAM_AI_ENABLED=1`; and `roam verify` can run the
repository's own test command, which does whatever that command does. A
connected agent may send tool results to its provider; Roam's local analysis
is not a promise that the entire agent workflow stays offline
(`docs/website-maintenance.md:27-29`).

### The MCP security posture

Roam is the evidence producer underneath a gateway, never the gateway
(`dev/MCP-SECURITY-POSTURE.md:70-71`). Of the five controls a gateway buyer
asks about, roam owns two, per-role permissions (the four modes) and audit
logs (HMAC-anchored receipts plus the run ledger); it contributes structural
argument inspection, a dry-run mode, and regex secret and injection-marker
scanning; a gateway owns cross-server shadow rollout and semantic content
scanning (`:82-88`). Roam does not issue tokens, isolate tenants, correlate
across servers, or remediate (`:291-322`). The receipt's closed enums are
append-only under v1; the exported JSON Schema carries the `$id`
`https://roam-code.com/schema/mcp-receipt/v1.json` (`:395-413`).

### Relationship to compile-code

compile-code calls itself "a compiler for AI coding tasks" and "a thin CLI
over the roam-code engine (installed automatically)". It pins
`roam-code >= 13.10.0, <15`, runs Roam's compiler before an agent's first
token and Roam's verifier over the edited targets afterwards (its driver
delegates `--json verify --auto -- <targets>`, falling back to `--changed`
when no target is bound), and refuses to make an assurance claim when the
installed roam is below its floor. Roam selects and builds the
compile artifact (`src/roam/commands/cmd_compile.py:287-296`); compile-code is
the driver that runs Roam's compiler before the prompt and its verifier after
the edit, and wires the hooks. The `compile-curated` MCP preset
(`src/roam/mcp_server.py:341-351`) is the shared contract and "MUST stay in
sync" with compile-code's curated tool list.

## 3. How an agent should use it

### Gate on the envelope, never on the exit code

This is the single most important operational rule, learned the hard way by
a downstream consumer *[internal, 2026-08-23]*:

- The exit code does **not** carry not-found, skipped, stale, or truncated
  state. `roam symbol <absent> --agent` exits 0 with
  `{"resolution": "unresolved", "state": "not_found", "partial_success": true}`.
  `roam critique` with one of three checks skipped exits 0 when no finding is
  high severity; it exits 5 on any high-severity finding regardless of flags
  (`src/roam/commands/cmd_critique.py:1500-1501`).
- `--ci` is a **global** flag on `roam` and must precede the subcommand;
  `roam critique --ci` is a usage error. Some commands also define their own
  local `--ci` (for example `roam taint --ci`,
  `src/roam/commands/cmd_taint.py:459-464`); read `roam <command> --help`
  before assuming either form.
- The index can be stale with exit 0. Read `_meta.index_state`
  (`fresh`, `stale`, or `unknown`) and `_meta.index_changed_files`. Roam
  compares the indexed source snapshot with the current Git worktree,
  including untracked source files that discovery would index. A skipped
  check in a project without Git returns `unknown` with a reason. The
  index build supplies `_meta.index_age_s`. The compatibility field
  `_meta.index_status` reports the same state as `fresh` and the same count
  as `dirty_files`. `ROAM_NO_STALENESS_HINT=1` suppresses the text hint.
  `ROAM_REFUSE_STALE_INDEX=1` makes stale-sensitive commands refuse
  confirmed stale results. Run `roam index` to refresh a stale index.
- The default budget truncates. `roam agent-plan` returned `summary.tasks: 3`
  with `emitted_counts.tasks: 1` and `truncated: true`. A caller reading
  `tasks[]` alone would plan one third of the work.
- Review evidence must be bound to the diff you mean. The local, unreleased
  repair refuses empty piped input with `EMPTY_INPUT` instead of selecting
  another change. `roam critique --working-tree` explicitly selects
  `git diff HEAD` and refuses a clean tree; only bare interactive use retains
  the working-tree/last-commit convenience (`cmd_critique.py`,
  `_read_review_input` and `_read_implicit_review_diff`). An omitted `--intent`
  still uses HEAD's subject even for a supplied diff. Check the diff producer's
  success, pass the intent, and inspect `summary.review_source`.

The safe form, in order:

1. Capture the intended diff and require the git command to succeed. If
   the diff is empty, record that the selected scope contains no diff; do
   not turn that into a review of another change. Older published versions
   can select another target for an empty pipe; the local repair refuses it.
   For a non-empty diff use `--json`, pass `--intent`, and check
   `summary.review_source`. An explicit `--input` file rejects empty input
   instead of selecting another change.
2. Treat exit 3, 4, 6, missing required checks, and incomplete required evidence
   as **UNKNOWN**, never as a pass. Inspect `partial_success`, `check_status`,
   `_meta.index_status`, and `truncation_reason` in the command's contract.
   Budget truncation or undelivered handle pages cannot clear a question that
   needs their omitted evidence. Intentional detail elision or a complete
   requested projection may answer a narrower question without fetching
   unrelated content; neither establishes whole-report clearance. Preserve
   concrete findings from completed portions while naming any incomplete scope.
   Check source/index identity and freshness rather than trusting the absence
   of a staleness stamp.
3. Name the checks you expected and reject a result that does not carry them.
4. Then read the findings, their severity, and the verdict. A check that ran
   is a measurement, not permission: a completed `critique` with medium
   findings exits 0.

Exit 5 under a gate is a clean mechanical refusal, and it can mean either a
violation or an incomplete scan; both are non-pass.

Read the command-specific evidence state as well as the common envelope.
`partial_success: false` is not sufficient on its own to establish a usable
answer: inspect the oracle value and each command's evidence fields as well.
Define the answer states your
consumer accepts, keep unfamiliar states as UNKNOWN, and test the serialized
producer-to-consumer path with missing, stale, truncated, and valid inputs.

### Absent state is named, never coerced

Roam's own quality rule (`AGENTS.md:45-48`): never emit `verdict: "SAFE"` when
a check did not run; say `state: "not_initialized"`, not `"broken"`. Oracles
are tri-state, `true | false | null` with a `reason_class`
(`src/roam/commands/cmd_oracle.py:12-16`). A test record with no status is
`unverified` and "can never satisfy a required check"
(`src/roam/guard_enums.py:66-79`). "A failed scan is unknown, not a measured
empty set" (`docs/concepts/verification-evidence.md:111`). Carry that
discipline forward when you consume roam output.

### Which commands to reach for

CLI: navigation and structure (`uses`, `context`, `symbol`, `search`,
`disambiguate`, `deps`, `file`), pre-edit safety (`preflight`, `impact`,
`safe-delete`, `delete-check`, `affected-tests`, `test-impact`), and
structure judgment with good signal-to-noise (`complexity`, `clones`,
`dark-matter`, `vibe-check`, `weather`, `debt`, `bus-factor`). For a diff,
`critique` is the command with the graph-aware checks. The skill file
`skills/roam/SKILL.md` carries the situation-to-command table.

MCP: the default `core` preset exposes `roam_ask`, `roam_understand`,
`roam_search_symbol`, `roam_uses`, `roam_prepare_change`,
`roam_diagnose_issue`, `roam_batch_search`, `roam_coupling`, `roam_deps`,
`roam_grep`, `roam_fetch_handle`, `roam_alerts`, `roam_dead_code`,
`roam_taint`, `roam_file_info`, `roam_metrics`, plus `roam_expand_toolset`
(`src/roam/mcp_server.py:150-171`). `roam_context`, `roam_preflight`,
`roam_impact`, and `roam_critique` live in the wider presets; restart with
`ROAM_MCP_PRESET=review` (or another) to get them.

### Limits an agent must respect

The measured record behind these, with dates and percentages, lives in the
private companion; the rules themselves are public.

- **Own-fixture precision does not transfer.** A detector's 1.0 on its own
  fixtures says nothing about a repository it has never seen. On unfamiliar
  code the dominant failure is role and context blindness: example code
  treated as production, library public API treated as app-internal,
  domain-inapplicable detectors running instead of abstaining. The value of
  a cold run on a well-maintained stranger repo is routing signal, not defect
  catching, and a well-maintained repo would yield few defects even for a
  perfect tool.
- `taint` runs its own source-to-sink rule packs against the index and
  project source (`src/roam/commands/cmd_taint.py:652-664`); its evidence is
  advisory reachability plus a common-caller check, and only a same-function
  Python path-sensitive pass is emitted as computed dataflow
  (`src/roam/security/taint_engine.py:804-823`). Treat its findings as leads
  to rank and inspect, never as a scanner's verdict.
- `health` is a review aid, not a label. "A health score is not permission to
  merge" (`README.md:65-66`).
- `roam verify`'s SYNTAX check parses Python with `ast.parse` and the other
  supported languages with tree-sitter error nodes; data and stand-in
  grammar languages are skipped (`src/roam/commands/cmd_verify.py:1953-1978`,
  `:2047-2055`, `:2130-2161`). A tree-sitter parse accepts constructs a real
  compiler rejects. Corroborate with the real toolchain.
- `roam clones --persist` supplies saved clone pairs. `critique` qualifies
  the saved scan: filtered, capped at 2,000 functions, incomplete, or stale
  scans carry a qualified check status and `partial_success: true`
  (`docs/concepts/detector-evidence.md:51-76`). `oracle is-clone-of` also
  qualifies saved pairs. Its CLI JSON output, CLI JSON batch results, and MCP batch results
  preserve `check_status`, `clone_scan`, and `partial_success`; both batch
  producers aggregate partial state in `summary.partial_success`
  (`src/roam/commands/cmd_oracle.py:750, 775`; `src/roam/mcp_server.py:10156,
  10174`). An unmatched non-empty name remains indeterminate unless a
  complete, current scan supports a negative within its recorded detector
  bounds. Positive saved pairs stay visible when scan evidence is partial;
  `value: true` alone does not establish a current, complete scan.
  Retrieval now qualifies the same saved evidence: unqualified pairs stay
  visible, but cannot add a ranking boost. Read `clone_evidence` and
  `summary.partial_success` alongside the candidate list.
  See
  [detector evidence](concepts/detector-evidence.md#clone-scans-and-patch-review).
- `test-impact` reports a failed Git diff as `state: "diff_unavailable"`,
  `partial_success: true`, and exit 6. Read that state before using the test
  list: no rows were emitted because the change could not be measured.
  Even a successful empty selection is not evidence to skip CI; selection
  depends on indexed symbols, resolution, and the requested hop limit.
- `partition` auto-caps at 8 partitions; `conventions` standalone is noisy on
  large identifier sets; `pr-analyze` reads `--input` and stdin but `critique`
  has the graph-aware checks.
- What detectors can and cannot establish is the whole of
  `docs/concepts/detector-evidence.md`; read it before gating on a finding.

When you add or promote a detector: report false-positive rate per finding
kind, never blended per command, as FP over TP plus FP plus arguable; have
two labellers score a stratified sample and label each item TP, FP, or
arguable with a `file:line` evidence cell; and treat a false-positive class as general only
after it reproduces on a second repository of a different shape or language.
Heuristic-tier detectors carry no precision target and are never CI gates.

### Traps

- Bare `roam` may resolve to a stale global install. Use the editable build in
  the venv, and let `roam doctor` tell you when a sibling install shadows it.
- `roam commands` lists the **target project's** runnable commands from its
  Makefile or package.json, not roam's CLI. Use `roam surface --json` or
  `roam --help-all`.
- Exit 4 means `needs_review`, not "index stale".
- A version-mismatched index refuses at read-only open with exit 1; rebuild
  with `roam index --force` (`src/roam/db/connection.py:1159-1169`).
- The first index reads a 365-day git window. Older history is absent from
  churn and bus-factor unless `ROAM_GIT_SINCE` is set.
- Switching MCP presets requires restarting the server with
  `ROAM_MCP_PRESET=<name>`; `roam_expand_toolset` only reports. The default
  preset is `core` on purpose; the wider presets exist for named workflows.
- Auto-index is on by default; set `ROAM_NO_AUTO_INDEX=1` in CI to get a
  structured exit-3 refusal instead of a surprise build.

## 4. How we speak

The voice is a product decision. Wording lints catch selected claim mistakes;
they do not establish that a reader understands the product. This maintained
section governs current explanations; earlier source quotations and historical
measurements in this document keep their original dates and scope.

### The product model behind the words

Start with the decision. A developer considering a rewrite wants to know
what depends on the code, whether the proposed alternative fits and which
result would change their mind. Roam makes parts of that investigation
repeatable. An agent can return a source location, a distinguishing input
or a difference between two recorded answers. A reviewer can inspect it
and decide what to do next.

Cover the decisions an agent and a reviewer make together.

| Work the agent needs to do | What Roam can supply | What the result does not settle |
|---|---|---|
| Investigate a repository | Indexed definitions, code relationships, dependencies, architecture and history | Complete runtime behavior or every possible caller |
| Evaluate an implementation | [`roam algo`](concepts/detector-evidence.md#follow-the-question-from-a-finding-to-an-experiment) (legacy alias `roam math`) connects source operations to alternatives, worked examples and differences between supplied results | Whether an alternative fits the program's semantics or is faster on its workload |
| Check a change | Scoped checks, test-selection guidance, fixed experiments or calculation replays where applicable, and configured evidence records | Unexecuted tests, universal correctness, or permission to ship |
| Revisit a decision | A recorded input and expected output, source references to recheck and differences from a fresh run | Whether the original rule still applies or a previous result covers a new version |

This is a coverage check, not a command taxonomy or a requirement to list every
capability in every paragraph. Navigation-only, bug-finder-only and
review-only explanations each mistake a useful part for the whole. A focused
algorithm page should explain algorithms well; it need not repeat the homepage.
Even healthy code can benefit from tracing a dependency, comparing approaches,
or checking that a proposed change preserves behavior. A defect finding is not
the only useful result.

The adoption reason is the mechanism: agents can call reusable code analysis
and checks rather than deriving every relationship or writing every check anew.
The local index serves further questions when refreshed for changed source.
Static checks use local compute without model calls; consuming their results
still belongs to the agent's model usage. Mechanical does not mean infallible,
static-only, instantaneous, or proven cheaper for every workflow. Experiments
and replays establish observations for their recorded cases and environments.

Keep the actor and strength of claim clear. Roam can detect a pattern, report a
relationship, suggest an alternative, or execute a supported check. The agent
assesses applicability and chooses its next action. Some tools can perform
explicitly requested transformations; do not turn that into an autonomous
fix-and-ship promise. The public atlas illustrates structure for visitors; it
is not the interface agents use to obtain these results.

Before accepting an opening, read just the headline and its supporting text:
what does the reader think Roam is, what would their agent get from it, and why
add it to an agent they already use? A polished phrase or accurate feature list
is insufficient if that reason is missing. Check meaning and factual support
separately. Do not infer complete product understanding from having read this
document; verify the mechanism behind any new capability claim.

### Say

- Name the work: find relevant code, trace a dependency, inspect an inefficient
  pattern, compare an approach, or check a change. Explain what result enables
  the agent's next action.
- Use "local codebase analysis" or "local codebase intelligence" with a plain
  explanation. Technical terms such as "agentic assurance" and "proof-carrying
  PRs" belong where their precise meaning is explained, not as ready-made hooks.
- Distinguish computed relationships, heuristic findings, proposed alternatives,
  and executed observations. "Deterministic" describes a method, not certainty
  that its interpretation is correct; "facts, not guesses" erases that boundary.
- A record of the configured checks, with what ran and what remains unverified.
- "Local analysis, no automatic source-code upload", with explicit data paths
  for connected agents, opt-in summarization, parser downloads and selected
  online features; use the [network boundary](network-boundary.md).

### Never say

- "certifies", "compliant", "guaranteed", "guarantees". The wording lint
  checks generated reports, docs, and commit messages
  (`CONTRIBUTING.md:457-467`); the word list and the sole allowed negation,
  "does not certify", live in `src/roam/commands/cmd_service_report.py:49-51`.
- "We find bugs your scanner misses." We rank its findings; we do not
  out-detect it.
- "Proof of who did it." Signed records give integrity, not authenticity.
- "Real taint tracking" or parity with CodeQL, Semgrep, or Snyk.
- "Proven accuracy on unfamiliar code" from own-fixture results. A specific
  defect claim needs matched source and a reproduced failure; it does not
  establish general detector accuracy on that repository or language.
- "Safe to ignore" for a non-reachable finding. Non-reachable is not safe.
- Any absolute security claim ("prevents all secret leaks", "fully sandboxed").
- "Another AI PR reviewer", generic SAST or SCA positioning, "SOLID score",
  command-count-first headlines.
- Marketing superlatives, manufactured scarcity, fake urgency.
- Internal session shorthand in public text: phase and round numbers,
  polish-speak, customer names (`tests/test_no_internal_language.py`).

### Numbers

A public claim is an instrument reading: no new number ships unless a
shipped artifact reproduces it on demand, and a doc is not an artifact.
Numbers already published stay as dated historical records with their
kernel and caveats attached; they are neither re-run on every release nor
rewritten. In practice:

- Every measurement carries date, kernel version, n, and its caveat
  (`README.md:176-258`).
- Losses are published beside wins and labelled as losses
  (`README.md:248-249`). That habit is worth nothing if a reader runs the
  documented command and gets a different answer.
- Confidence intervals are quoted where they exist. "10 of 10 in both arms"
  is not parity; its Wilson interval is 72 to 100 percent.
- Historical numbers are frozen. "Rewriting one falsifies a result. Never
  sync these." (`docs/releases.md:32-36`).
- LLM-judged quality is not a public instrument reading. Keep the cost figure,
  label the quality "directional", and say which model judged.
- No counts in prose. Counts come from generated marker blocks.

### Shape

- Use short declaratives with a clear claim. In evidence explanations, name
  what the observation supports and correct the specific inference at risk:
  a suggested test list is not executed coverage. The evidence-levels table in
  `docs/concepts/verification-evidence.md` illustrates this distinction; it is
  not a sentence formula for every product paragraph.
- Imperatives to the reader for every action. Tool descriptions are
  imperative ("Run X", not "This command").
- Command output is plain ASCII: no emoji, no colour, no box drawing
  (`AGENTS.md:489`).
- Product entry copy opens with a useful reason to adopt the tool. A technical
  specification or paid deliverable makes scope and exclusions easy to find;
  that does not require every opening to lead with a disclaimer. Keep a limit
  beside the claim it qualifies. Missing measurements remain unavailable,
  never backfilled with an illustrative number.
- Working memos open with a status banner (research, design, or measurement),
  mark each item SHIPPED, BLOCKED, or TBD, prefix each issue SUSPECTED or
  CONFIRMED, and carry an evidence cell (kind, `file:line`, snippet) per
  claim. A published historical record is never rewritten; a superseded
  working memo is either folded into an active doc and pruned, or stubbed
  with a pointer so it is not rediscovered as live.
- Single-operator honesty: dated slots, not SLAs; a response-time note beside
  any contact CTA.

### Public surfaces and their jobs

Use the product model above across public surfaces, not a shared slogan.
The homepage and README introduction must make the overall purpose legible;
inner pages can focus on a single capability or buying question. Keep the
mechanism and next action concrete. Earlier quoted headlines in this orientation
remain dated source quotations, not copy to restore. See
`docs/website-maintenance.md` for site application and consistency checks.

README is the first ten minutes: category, install, three workflows, then
depth. The homepage is one category, one hook, one install CTA. The docs home
routes and does not repeat the pitch. Compare is a category comparison, not
only a vendor table. Pricing says what is available now versus planned.

### The comparison frame

Most adjacent tools are complements, and we say so:

- Coding agents plan, edit and execute. Roam supplies callable code analysis,
  candidate improvements, scoped checks and configured records throughout that
  work. Gates and records are part of the relationship, not its whole purpose.
- CodeRabbit, Greptile, Qodo review semantics. Roam reviews structure, blast
  radius, and evidence. Position as the layer beneath review, never as a
  replacement.
- SonarQube, Semgrep, CodeQL enforce static and security rules. Roam adds
  local graph context beside them; its vulnerability importer reads
  npm-audit, pip-audit, Trivy, OSV, and generic package advisories
  (`src/roam/commands/cmd_vulns.py:315`), not SARIF from those scanners.
- Sourcegraph and Cody do cross-repo intelligence. Roam's capability is a
  persistent local graph with graph algorithms, git history, and the
  proof-carrying change workflow.
- Serena and LSP-based servers have compiler-grade type resolution that roam
  lacks.

## 5. What has been measured and published

The honest forms of the numbers the README carries. The raw A/B cells are
private and are not shipped (`README.md:236-242`); the ledger is not re-run
on every release, and each row is measured at the stated kernel.

| Claim | Honest form |
|---|---|
| Compile envelope A/B, June 2026, 41 cells, kernel 13.4, one served model: −83% turns, −80% input tokens (`README.md:183-186`) | Deltas are medians over all 41 cells (n=2-3 per cell); state the aggregation whenever the number is quoted. |
| Second model, same navigation tasks | −33% turns overall; the best single cell hit −88% (`README.md:188-189`). Quote the aggregate, not the best cell. |
| Routing replay (`README.md:231-234`) | 57% of envelopes ship the literal answer, estimated from a sample of the 723-prompt corpus; the facts share is a separate measurement, not the complement. Do not quote a higher pre-executed share. |
| Bug bench 10/10 both arms, −13% cost, n=10 (`README.md:222-228`) | No difference detected at low power (95% CI [72%, 100%]). The −13% is a dollar figure; quote it with the token figure beside it. |
| Repair-intent retrieval nDCG@10 +0.064 [+0.032, +0.097] (`README.md:452-463`) | Versus lexical search, on real patches, repair-sibling scope, 576 fixes across 12 third-party repos; recall@10 improvement not significant. The one preregistered, held-out, stranger-repo result. |

What sits under every capability: the call graph's own resolution precision
and recall have not been published on a labelled benchmark. Blast radius,
reachability, taint, and effects are all downstream of it. Measuring it is
the highest-leverage credibility move on the board.

## 6. How we got here

- **2026-02-09.** First commit, already Python, already "instant codebase
  comprehension for AI agents", MIT-licensed, versions 1.0 through 11.x in
  three weeks of February. Early issues asked for C#, YAML and HCL, ignore
  patterns, and a rename of `roam math` to `roam complexity`.
- **2026-05.** v12 through v13.4: over sixty dated releases in one month
  (`CHANGELOG.md:852-9321`), the dogfood corpus that produced the six anti-patterns in
  `AGENTS.md`, the Agent-OS substrate (runs, modes, leases, constitution,
  permits), the MCP runtime-security wave (receipts, redaction, mode gating),
  and the strategy that fixed the category and the wording guard.
- **2026-06.** v13.5 and v13.6: the task compiler and the compile A/B; the
  JavaScript and TypeScript idiom pack.
- **2026-07.** v13.7 through v13.10: the stranger-repo tests that showed
  own-fixture precision does not transfer, the fixes that followed, the
  claims audit, the `internal/` privatisation ("one private folder, no
  pattern magic", `AGENTS.md:29-36`).
- **2026-08-07.** v14.0.0, then the `-h` flag-collision and MCP
  spec-conformance issues (#100, #106).
- **2026-09-05.** v14.0.1 to v14.0.4 in one day: packaging fixes, the proof
  schema shipped in the wheel, and the homepage redesign. This page followed
  on 2026-09-06.

Commit volume peaked in July 2026 (`git log --format=%ad --date=short`,
counted by month on 2026-09-06); the open issues on 2026-09-06 asked for official container images, an
agent-exchange interface, and MCP spec conformance.

## 7. Vocabulary

- **envelope** — the JSON response shape; also, in the compiler, the context
  block attached to a prompt.
- **handle** — the MCP stand-in for a large result; fetch it before reading.
- **verdict** — the `VERDICT:` line of text output (by convention first;
  `critique` prints its review disclosure before it) and `summary.verdict`;
  must work alone. In the guard family, one of `pass | pass_with_warnings |
  needs_review | blocked`, mapped to exit 0/0/4/5.
- **partial_success** — set whenever any sub-check failed, was skipped, or
  the output was budget-truncated. Never a silent SAFE.
- **refusal** — a structured non-answer with a reason: exit 3 without an
  index, exit 5 from a gate, a parser rejecting malformed input. "A parser
  refusal is not a verdict."
- **UNKNOWN / unverified / not_evaluated** — the third state. Never a pass.
- **evidence** — what was actually checked, with its limits stated. The
  assurance frame is identity + authority + evidence.
- **proof bundle** — `AgentChangeProofBundle v1`: command graph (what can
  run) + verification contract (what must run) + executed and missing checks +
  verdict. It records available evidence; it does not authenticate claims.
- **ChangeEvidence** — the portable packet with content hash, redaction
  metadata, and links to the run ledger.
- **run ledger** — the per-run HMAC-chained event log under `.roam/runs/`.
  The separate audit trail is a plain hash chain: tail tampering is caught
  only when a head-pointer file exists, and an attacker who rewrites both the
  trail and its head pointer is not detected
  (`src/roam/commands/cmd_audit_trail_verify.py:20-29`).
- **receipt** — `McpDecisionReceipt`: actor, tool, input hash, policy
  decision, output hash, redact-on-egress.
- **mode** — `read_only → safe_edit → migration → autonomous_pr`, the declared
  action surface, enforced at the MCP boundary for sensitive tools.
- **preset** — an MCP tool subset selected at server start.
- **oracle** — a closed yes/no/indeterminate question command.
- **blast radius** — code reachable through indexed connections from a
  change; "it does not mean all of those functions will break".
- **findings registry** — the cross-detector table in the index, rows
  confidence-tagged `static_analysis | structural | heuristic | runtime`.
- **advisory** — findings to review, not gate on, because blind precision on
  unfamiliar repos is not yet measured.
- **principle lens** — a detector that turns an engineering principle into a
  local signal. It ships only when five gates pass: a local signal exists,
  false positives can be bounded, the next action is concrete, evidence can
  be attached, and a buyer or agent cares.
- **W-id** — a sequential work-item number. A test file carries it
  (`tests/test_w603_*.py`), its docstring opens with it, the source cites it
  where the fix lives, and CHANGELOG entries reference it. There is no
  registry; the number is the thread that ties a defect, its fix, and its
  test. R-numbers (`R20`, `R28`) are the older roadmap items the substrate
  packages were built under.

## 8. The eight evidence questions

The technical spine of every evidence deliverable. A record answers each or
marks it out of scope; it never invents a value.

1. Who acted?
2. Under what authority?
3. What context was read?
4. What changed?
5. What could break?
6. What policy applied?
7. What verified it?
8. Who accepted residual risk?

## 9. Potential, and what is still open

### What should survive a rewrite?

The long-term goal is for a team to keep the ability to check a decision
even after the code, language, agent or people change. A good test of that
idea is a handover. Can another developer find the relevant behavior in a
different implementation, reproduce the observation and explain when the
old expectation should change?

Three things travel differently.

- **A method can travel widely.** Compare results by recipient when totals
  agree. Try a duplicate with conflicting values. Check the value again
  after saving. Each method has a counterexample that makes it worth trying.
- **A rule belongs to a particular use.** A refund restores credit in the
  example shop. A different shop can have a different policy. A person
  responsible for the behavior decides when an exception or replacement applies.
- **An observation belongs to a run.** A saved answer says something about
  the inputs, source and environment that produced it. A new implementation
  calls for a new observation, even if a fingerprint suggests a match.

The research question is how much of that handover Roam can make repeatable.
A stronger agent might propose better distinguishing cases or find a new
implementation in another language. Test that possibility against the same
agent with the existing tests and ordinary tools. Include an intended change
of policy. An agent that insists on restoring obsolete behavior has failed
that case, even if it reproduces the old output perfectly.

### Earlier source review

A multi-angle pass over the final source and both orientation documents
(2026-09-06, an independent reviewer model working from the code) settled
these points. Inferences are marked as such.

- **The graph is a candidate set, not a census.** Method calls reached
  through a receiver (`law.to_dict()`, `match.to_dict()`) may not resolve to
  the method's definition; the code says so itself
  (`src/roam/laws/miner.py:101-107`), and the resolver carries locality and
  fallback rules (`src/roam/index/relations.py:1234`). Read `uses` and
  `impact` as "indexed consumers whose completeness varies by construct". The single
  most useful addition for agents would be a resolution account beside each
  caller list: exact, import, bridge, or fallback resolution, and nearby
  unresolved receiver references; `edges.bridge` and `edges.confidence`
  already carry part of that vocabulary (`src/roam/db/schema.py:45`).
- **Discovery is an interface property.** With the `core` preset an agent
  never meets most of the surface; `roam ask` and automatic task compilation
  are the routes that reach it. More capability sits behind the action space
  than the action space reveals.
- **Three futures the code already reaches toward** (inferences from the
  substrate, not documented commitments): a maintained kernel boundary that
  is smaller than the CLI boundary, with drivers such as compile-code
  consuming it; verification obligations emitted as a second compiled output
  beside context, later discharged by receipts and the verdict engine
  (`src/roam/plan/compiler.py`, `src/roam/review_receipt.py`,
  `src/roam/verdict.py`); and repair hypotheses that travel between
  repositories and earn acceptance locally by replay
  (`src/roam/knowledge/knowledge_claim.py`, `src/roam/sibling_patch/`).
- **Three things the code carries without productive implementation**: two law-mining
  strategies that return empty lists (`src/roam/laws/miner.py:668`, `:684`)
  and workspace and CI-only command facts that no extractor populates
  (`src/roam/command_graph.py:176`).
- **What the trust model forecloses**: an independently trusted control
  plane on local trust alone (a review receipt binds a declaration to
  artifact bytes; review occurrence and reviewer identity are declarations,
  so an agent able to author the receipt can fabricate the review,
  `src/roam/review_receipt.py:10`); compiler-grade
  resolution by adding graph algorithms rather than semantic evidence; and
  "local" as execution containment (repository test commands run with the
  caller's authority, `src/roam/sibling_patch/replay_gate.py:30`).
- **The experiment that would settle the biggest open question** is a
  call-graph precision and bounded-recall study: six untuned repositories
  across three language families, 600 sampled emitted edges and 600 sampled
  call sites, two independent labellers, indeterminate kept in the
  denominator, lexical and compiler baselines, a preregistered promotion
  line, and a fresh repository set for any re-run after repairs.
- **Questions these pages still cannot answer**: which reference kinds the
  graph misses by language and construct; which commands independent users
  actually repeat; the maintenance cost per subsystem; who besides the
  owner can qualify and publish a release; and which claimed capability
  belongs to the published wheel versus the current source.

## 10. Where to go next

- Build rules, anti-patterns, and the add-a-command checklist: `AGENTS.md`.
- Command reference: `docs/COMMANDS.md`. Agent CLI contract:
  `docs/agent-cli.md`. MCP tools and presets: `docs/mcp-tools.md`.
- What detectors can and cannot establish: `docs/concepts/detector-evidence.md`
  and `docs/concepts/verification-evidence.md`.
- What leaves the machine: `docs/network-boundary.md`.
- Exit codes and CI: `docs/ci-integration.md`.
- Gateway integrators: `dev/MCP-SECURITY-POSTURE.md`.
- Public copy rules: `docs/website-maintenance.md`, `CONTRIBUTING.md`.
