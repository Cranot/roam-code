# roam-code

**Local code intelligence for coding agents and the people who review their work.**

Roam runs on your machine. It gives your agent a local index of your codebase
and a library of reusable checks. Trace a dependency across files, compare
algorithms, choose tests for a patch and see where a rewrite changed the
results you recorded.

Consider a checkout rewrite. The card refund is right in both versions.
**Did the customer get their €10 of store credit back?** Run both versions
and ask Roam to compare the saved fields. You supply the refund policy.
[Try the two payment cases](https://roam-code.com/docs/command-reference#refund-example).

Use the CLI directly or connect your agent through MCP. The connected
tools depend on the preset you choose.

[![PyPI version](https://img.shields.io/pypi/v/roam-code?style=flat-square&color=blue)](https://pypi.org/project/roam-code/)
[![GitHub stars](https://img.shields.io/github/stars/Cranot/roam-code?style=flat-square)](https://github.com/Cranot/roam-code/stargazers)
[![CI](https://github.com/Cranot/roam-code/actions/workflows/roam-ci.yml/badge.svg)](https://github.com/Cranot/roam-code/actions/workflows/roam-ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-3776AB?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

**[Connect your agent](#connect-your-agent)** · **[Try the CLI](#terminal)** ·
[See a result without installing](#why-roam-is-different) ·
[Compare a rewrite](#did-the-rewrite-change-who-gets-a-refund) ·
[Review a change](#check-the-work-after-an-edit) · [Docs](https://roam-code.com/docs/)

<sub>Free under Apache 2.0 · No account or API key for local analysis · Static checks run without model calls</sub>

<!-- BEGIN auto-count:readme-headline-counts -->
<sub>290 commands · 261 MCP tools (17 in the default `core` preset) · 28 languages</sub>
<!-- END auto-count:readme-headline-counts -->

## Why Roam is different

A question you settle today can become a check the next person runs.
Here are four ways to start, each with a different kind of evidence.

| Start with | What Roam can give your agent | What you still need |
| --- | --- | --- |
| A function you plan to edit | Indexed callers with source locations | Check which callers actually use the behavior |
| [A repeated search](#try-an-alternative-implementation) | A candidate lookup and cases to try | Decide which duplicate should win and measure the cost |
| [Two versions of a rule](#did-the-rewrite-change-who-gets-a-refund) | Differences by case ID in saved results | State the expected outcome and run both versions |
| [A field that changed during migration](#trace-a-field-across-a-migration) | Possible links between storage, application code and an export | Check the value where the user sees it |

**Your agent is about to change checkout rounding. Where should it look first?**

In a four-function Python project, one query found three callers of the total
calculator. Each points to a different behavior worth checking.

```bash
roam --json impact calculate_total
```

| Indexed caller | Question for the reviewer |
| --- | --- |
| `checkout/orders.py` → `place_order` | Will the amount charged still match the amount stored? |
| `checkout/preview.py` → `preview_order` | Will the preview agree with checkout for the same basket? |
| `checkout/discounts.py` → `apply_discount` | If the discount creates a fraction of a cent, which step rounds it? |

**[Inspect the JSON](https://roam-code.com/data/examples/checkout-impact-2026-09-13.json)**
· [Walk through the example](https://roam-code.com/#home-example-heading)

The caller list comes from a synthetic project indexed on September 13, 2026.
The review questions are illustrative. The example traces source connections
without placing an order. You supply the rounding rule and your agent can
turn it into a test.

<details>
<summary>Reproduce the three callers in a temporary repository</summary>

After [installing the CLI](#connect-your-agent), run this Python example
with `git` and `roam` on your path and the default index location. It creates
a temporary Git repository, commits four example files there, prints the
result and removes the temporary directory. The commit gives Roam a
revision to check for freshness. The example uses a temporary author and
leaves your repository and Git settings alone.

```python
import sys
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory

with TemporaryDirectory() as repo:
    checkout = Path(repo) / "checkout"
    checkout.mkdir()
    (checkout / "pricing.py").write_text("def calculate_total(items):\n    return sum(items)\n")
    callers = {"orders": "place_order", "preview": "preview_order", "discounts": "apply_discount"}
    for module, name in callers.items():
        (checkout / f"{module}.py").write_text(
            "from checkout.pricing import calculate_total\n\n"
            f"def {name}(items):\n    return calculate_total(items)\n"
        )
    run(["git", "init", "-q"], cwd=repo, check=True)
    run(["git", "add", "checkout"], cwd=repo, check=True)
    run(
        ["git", "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
         "commit", "--no-gpg-sign", "-qm", "Checkout example"],
        cwd=repo, check=True,
    )
    run(["roam", "index"], cwd=repo, check=True, stdout=sys.stderr)
    run(["roam", "--json", "impact", "calculate_total"], cwd=repo, check=True)
```

Find the three names under `direct_dependents.call`. Check the paths
against the table above. If `partial_success` or `truncated` is true,
inspect what was missing before relying on the list.

</details>

<a id="install--first-four-commands"></a>

## Connect your agent

Choose one setup. You need **Python 3.11+**, **Git 2.24+** and a Git
repository on Linux, macOS or Windows. Start in the repository root.
The first index can download a parser. Roam does not automatically upload
your source or telemetry. A connected agent can send results to its model
provider, whose usage charges still apply. [Network details](docs/network-boundary.md)

### Terminal

Use this route if you or your agent can run shell commands.

```bash
pip install roam-code
roam index
roam --json understand
```

Check the project name and the files in the result. If you recognize the
repository, [trace a function you know](#try-a-task). Refresh with
`roam index` whenever the source changes.

### MCP client

The Model Context Protocol (MCP) lets an agent call Roam as a set of tools.
This example sets up Claude Code. To preview the connection, omit `--write`.

```bash
pip install "roam-code[mcp]"
roam init
roam mcp-setup claude-code --write
```

`roam init` builds or reuses the index and creates project configuration.
For `roam mcp-setup <agent> --write`, choose `claude-code`, `cursor`,
`windsurf`, `vscode`, `gemini-cli` or `codex-cli`. Some clients store settings
in your home directory. Follow the [client setup guide](https://roam-code.com/setup#install-mcp),
restart the client and ask it to call `roam_understand`. Confirm it sees the
right project.

Prefer an isolated install? Replace the MCP install above with
`pipx install "roam-code[mcp]"` or `uv tool install "roam-code[mcp]"`.

For a one-off session with uvx, run the first command in the project folder.
Use the second command to start the stdio server from the same folder.
In a client, set the command to `uvx` and supply the remaining arguments
separately. Keep the package and version as a single argument.

```bash
uvx --from "roam-code[mcp]==14.5.0" roam index
uvx --from "roam-code[mcp]==14.5.0" roam mcp
```

Ask for `roam_search_symbol` on a function you know and check its file and line.

[Container setup](docs/containers.md) · [MCP tools and presets](#mcp-server)
· [Instructions for agents](docs/agent-cli.md)

## Try a task

Pick a function whose callers you know. Replace `calculate_total` in the
prompt and commands with that name.

> Use Roam to find the definition of `calculate_total` and one caller.
> Show me both file paths and line numbers. Check them in source. Which
> behavior would you test before an edit? Say what you couldn't verify.
> Leave the code unchanged.

| Question | CLI | Default MCP tools |
| --- | --- | --- |
| Which definition? | `roam search calculate_total` | `roam_search_symbol` |
| Where is it used? | `roam --json impact calculate_total` | `roam_uses` for references |
| What should I inspect before an edit? | `roam preflight calculate_total` | `roam_prepare_change` |

If several definitions match, confirm the file first. If a known caller is
missing, refresh the index, read that caller and keep it in the test plan.
Use `roam health` for a project overview. [Check your connection](https://roam-code.com/docs/integration-tutorials#validate-connection)
· [Fresh-install transcript](docs/fresh-install-smoke.md)

### Try an alternative implementation

**Would a lookup table keep the same discount?** When code repeatedly
searches one collection from inside a loop, `roam algo` can suggest building
a lookup table. Scan your indexed project for that pattern.

```bash
roam --json algo --task nested-lookup
```

A finding is a lead. To see why the caller matters, try this separate
example. Suppose checkout uses the **first** matching discount and a missing
code gives 0%. A Python dictionary built directly from the rows keeps the
**last** value for each key.

| Rates for `SAVE` in order | Order code | Required result | `dict(rows)` lookup |
| --- | --- | --- | --- |
| 10% | `SAVE` | 10% | 10% |
| 10%, 25% | `SAVE` | 10% | **25%** |
| 25%, 10% | `SAVE` | 25% | **10%** |
| 10%, 25% | `NONE` | 0% | 0% |

<details>
<summary>Run all four cases with Python and test a first-match table</summary>

```python
cases = [
    ([10], "SAVE", 10),
    ([10, 25], "SAVE", 10),
    ([25, 10], "SAVE", 25),
    ([10, 25], "NONE", 0),
]

for rates, code, expected in cases:
    rows = [("SAVE", rate) for rate in rates]
    original = next((rate for key, rate in rows if key == code), 0)
    first_match = {}
    for key, rate in rows:
        first_match.setdefault(key, rate)
    assert original == first_match.get(code, 0) == expected
    print(rates, code, "expected", expected, "dict lookup", dict(rows).get(code, 0))
```

`setdefault` keeps the first value for each key. The reversed pair also
rules out taking the smaller discount. The four assertions cover only the
rows above.

</details>

[Explore the example](https://roam-code.com/compare#lookup-example).
For your own code, check value types, updates, ordering, duplicates, missing
keys and returned positions. Test behavior first. Then time the whole
operation, including building the table. Keeping the original search can
be the right decision.

For `roam_algo` over MCP, choose the [`review` preset](#mcp-server) and
restart the server. The default `core` preset omits it.
[Algorithm checks](https://roam-code.com/docs/command-reference#algorithm-choices)
· [Detector limits](docs/concepts/detector-evidence.md)

### Did the rewrite change who gets a refund?

A team moves a refund rule into a helper. The public function still has
the same signature, and the test still counts one refund. Look at who
receives it.

| Account | Original | Rewrite |
| --- | --- | --- |
| A | Refund | Keep payment |
| B | Keep payment | Refund |
| **Refunds** | **1** | **1** |

**Two decisions changed.** A matching count can hide two mistakes.
Roam can help an agent find the edited helper,
compare the decisions by account ID and turn the example into a regression
test. Your harness runs the two implementations and supplies the observations.

[Run the example with two local commits](https://roam-code.com/docs/command-reference#review-claims)
· [Give the task to an agent](https://roam-code.com/docs/agent-contract#review-claims)

| What you have | What to run | What to inspect |
| --- | --- | --- |
| Source ranges cited in earlier reviews | `roam --json evidence-diff --claims ../claims.json` | Group claims that lead to the same change. Check unresolved dependencies before reusing a result. |
| Observations keyed by account ID | `roam --json --budget 0 case-table refunds.py:refund --cases ../cases.json --emit-test` | Inspect the changed IDs and the generated Python test. Run it on a fresh capture after the fix. |
| An expensive operation on a rarely used path | `roam algo --avoidable-work src/report.py` | Check whether the work can move behind a decision without changing effects. Measure the whole operation. |

The examples use the CLI. Replace sample paths with your own.
The [claim format](docs/concepts/verification-evidence.md#review-many-source-citations-across-two-commits)
uses local Git objects. The [case comparison](docs/concepts/detector-evidence.md#compare-the-same-inputs-across-two-implementations)
uses an indexed function and a declared population. Missing observations
stay unknown. A passing test covers the inputs you supplied.

### Can the old reader still use the cache?

A rollout can keep the row count and change which rows appear. Run
`roam states rollout.json --using count` to see which cases that check
misses. Run `roam cutover rollout.json` to see whether every step has
a tested route back. Both review the [observations you supply](docs/concepts/detector-evidence.md#check-a-rollout-and-its-return-paths)
without running a deployment. For a supported path, `goal_return_path`
shows the order of states on the way back. [Try the reader and cache
example](https://roam-code.com/docs/command-reference#rollout), then remove
one return step and see which evidence is missing.

### Trace a field across a migration

A database flag can drive both a disabled button and a column in an export.
To investigate a mismatch, start from the original field and the proposed
destination. In a tree containing the relevant sources and schema, try
`roam --json trace --field PAPERS.USED app.docs.has_rows` with your own names.

[Follow the field across FoxPro, PHP, SQL and Vue](docs/concepts/detector-evidence.md#trace-a-migrated-field-to-a-screen-or-export).
Check each suggested link against the code, then run the same case through
the screen and export. Static links alone cannot tell you what a user saw.

### Check the work after an edit

Inspect `git diff HEAD` in a trusted checkout. It includes staged and
unstaged tracked edits. Review untracked files separately. Run these
commands one at a time. Depending on configuration, verification can run
project commands.

```bash
roam index
roam --json critique --working-tree
roam --json verify --auto
```

- **Patch review.** `critique --working-tree` compares the tracked patch
  with the index. Inspect any related code it flags. High-severity findings
  exit with status 5.
- **Checks.** `verify --auto` selects checks based on what changed. Read
  `summary.checks_run` and the individual results for skips and failures.
  Run your project's required tests and check the assertions yourself.
- **Handoff.** Give the reviewer the requirement, the input, the result and
  the command that reproduced it. In the example, `SAVE` at 10% then 25%
  should give 10%. The direct dictionary lookup returned 25%. A reviewer
  can now challenge the rule or test the replacement.

[Agent change packet](templates/examples/agent-change-packet.md) ·
[Verification workflow](docs/agent-cli.md#check-the-work-after-an-edit)

## Core commands

| Ask | Run |
| --- | --- |
| Where should I start reading? | `roam understand` |
| What calls this function and what does it call? | `roam context calculate_total` |
| Which files are relevant to my task? | `roam retrieve "trace checkout discounts"` |
| Which dependencies and tests should I inspect first? | `roam preflight calculate_total` |
| What might this patch have missed? | `roam critique --working-tree` |

<details>
<summary>Explore all commands, aliases and output formats</summary>

<!-- BEGIN auto-count:readme-canonical-mention -->
**Start with these five commands.** Use `understand`, `context`, `retrieve`, `preflight`, and `critique` for everyday exploration and change review. You can discover the rest as you need them: **290 commands (283 canonical + 7 aliases) organised into 7 categories**. An alias is another name for the same command; you do not need to memorize them. The remaining ~285 commands beyond those five are detail surface for specialised workflows — they are called by agents on demand, not memorised.
<!-- END auto-count:readme-canonical-mention -->

<!-- BEGIN auto-count:readme-sarif-surface-mention -->
The full surface spans **7 categories** — Getting Started, Daily Workflow, Codebase Health, Architecture, Exploration, Reports & CI, and Refactoring. Run `roam --help` for the 5-verb core, `roam --help-all` for every command name, and `roam surface --json` for the machine-readable inventory. Every command accepts `roam --json <cmd>` for structured output and `roam --sarif <cmd>` for CI integration (SARIF 2.1.0, honoured by 39 commands).
<!-- END auto-count:readme-sarif-surface-mention -->

</details>

<details>
<!-- BEGIN auto-count:readme-cli-command-list-summary -->
<summary><strong>Full command reference — canonical command list (all 283)</strong></summary>
<!-- END auto-count:readme-cli-command-list-summary -->

Use the [complete command index](docs/COMMANDS.md) or the
[command reference with examples](https://roam-code.com/docs/command-reference).

</details>

## MCP Server

After [connecting a client](#mcp-client), let it start `roam mcp` in the
intended project. Check the first result against a definition you recognize.
[Client-specific instructions](https://roam-code.com/docs/integration-tutorials)

<!-- BEGIN auto-count:readme-default-preset -->
**Default preset:** `core` (17 tools: 16 core + `roam_expand_toolset` meta-tool).
<!-- END auto-count:readme-default-preset -->

Call `roam_expand_toolset` to inspect the available presets. To use
`roam_algo`, set `ROAM_MCP_PRESET=review` in the **server's environment**,
restart it and confirm the tool appears in the client.

**Reading a result**

1. Confirm the repository, resolved definition, index freshness and scope.
2. Check for errors, `partial_success` and truncation. Keep valid findings
   and say which checks or inputs are missing.
3. If you receive a handle, request the needed sections with
   `roam_fetch_handle` before drawing conclusions.

[Tool schemas](docs/mcp-tools.md) · [MCP usage](https://roam-code.com/docs/mcp-usage)
· [CLI evidence handling](docs/agent-cli.md)

<details>
<summary>Default tools and package configuration</summary>

There are 8 selectable presets (`core`, `review`, `refactor`, `debug`, `architecture`, `compliance`, `compile-curated`, `full`).
The MCP inventory is 261 (17 in default core preset). Choose the smallest
preset that includes the tools your agent needs.

<!-- BEGIN auto-count:readme-mcp-core-preset-tools -->
Core preset tools: `roam_alerts`, `roam_ask`, `roam_batch_search`, `roam_coupling`, `roam_dead_code`, `roam_deps`, `roam_diagnose_issue`, `roam_fetch_handle`, `roam_file_info`, `roam_grep`, `roam_metrics`, `roam_prepare_change`, `roam_search_symbol`, `roam_taint`, `roam_understand`, `roam_uses`.
<!-- END auto-count:readme-mcp-core-preset-tools -->

`roam_ask` (CLI `roam ask`) routes a supported question to the
31-recipe registry without calling a model.

<!-- BEGIN auto-count:readme-mcp-tool-list-link -->
The full 261-tool table with descriptions lives in [`docs/mcp-tools.md`](docs/mcp-tools.md).
<!-- END auto-count:readme-mcp-tool-list-link -->

**Which preset ships where.** The Claude Code plugin selects `core` for a
smaller tool list. This repository's own `.mcp.json` selects `full` so agents
working on Roam can test the wider surface. The difference is intentional.

</details>

<!-- MCP Registry ownership token: keep identical to server.json -> name. -->
<!-- mcp-name: io.github.Cranot/roam-code -->

## Integration with AI coding tools

`roam describe --agent-prompt` prints guidance for the current project.
Read it before adding it to your agent's instructions. For a useful standing
rule, ask the agent to name a behavior to preserve, cite a caller in source
and report which tests it actually ran.

[Integration guides](https://roam-code.com/docs/integration-tutorials)
· [Agent CLI guide](docs/agent-cli.md)

<a id="the-compiler--your-agents-first-token-already-knows-the-answer"></a>

## Context for your agent

Roam's task compiler can attach callers, recent changes or code around a
reported bug to a prompt. Preparation runs locally without a model call.
Your agent can send this context to its configured model provider.

<details>
<summary>Optional Claude Code hooks and the compile-code driver</summary>

Run `roam hooks claude` in the initialized project to inspect the proposed
hooks. Review [compatibility for your installed version](docs/agent-cli.md#automatic-claude-hooks)
before writing the configuration.

```bash
roam hooks claude --write
```

A prompt can proceed when preparation fails. When the Stop hook runs after
an edit, it blocks on failing, unavailable, malformed or incomplete
verification. Check that both hooks actually run in your client. Remove them
with `roam hooks claude --uninstall --write`.

[compile-code](https://github.com/Cranot/compile-code) provides a dedicated
driver for the same preparation and verification workflow.
[Historical comparisons and losses](docs/measurements.md#agent-workflow-comparisons--mayjuly-2026)
describe specific models, repositories and tasks.

</details>

## CI/CD integration

Use the [CI integration guide](docs/ci-integration.md) for GitHub, GitLab,
Jenkins, Azure or Bitbucket. Plain `roam init` leaves CI configuration alone.
To generate a GitHub workflow, run `roam ci-setup --platform github --write`
or `roam init --with-ci=github`.

<details>
<summary>GitHub Actions example and SARIF upload</summary>

```yaml
# .github/workflows/roam.yml
name: Roam Analysis
on: [pull_request]

jobs:
  roam:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5 # v4.3.1
        with:
          fetch-depth: 0
          persist-credentials: false
      # For production, replace the tag with the reviewed 40-character SHA it
      # points at — a release tag is readable but remains movable.
      - uses: Cranot/roam-code@v14.5.0
        with:
          version: '14.5.0'
          commands: health
          gate: "score>=70"
          sarif: 'true'
          comment: 'true'
```

Review permissions and pin actions to reviewed commit SHAs before adoption.
Keep the installed Python package version explicit as well. A score threshold
covers only the rule you configured.

<!-- BEGIN auto-count:readme-sarif-output-count -->
**SARIF output.** 39 commands honour the global `--sarif` flag (health, complexity, dead, smells, clones, vulns, taint, secrets, n1, …). Minimal upload:
<!-- END auto-count:readme-sarif-output-count -->

```yaml
- run: roam --sarif health > roam-health.sarif
- uses: github/codeql-action/upload-sarif@03e4368ac7daa2bd82b3e85262f3bf87ee112f57 # v3.36.0
  with:
    sarif_file: roam-health.sarif
```

</details>

## Roam Guard for PRs

`roam guard-pr` gathers the changed files, required checks, outcomes and
missing evidence into a review record. **Reporting mode can exit 0 with a
blocking verdict.** Use `--ci` or `--strict` when CI should enforce the verdict.

```bash
roam guard-pr --ci --output guard.md
```

The [adoption guide](templates/examples/roam-guard-pr.README.md) covers
verdicts, exit codes, rules and CI setup. Signed records can reveal later
edits to the evidence. Review the supplied claims and coverage separately.
[How to interpret verification evidence](docs/concepts/verification-evidence.md)

## Best for

Try Roam on a recent change that crossed file boundaries. Can your agent
identify an affected caller, explain why an alternative would change behavior,
or leave a test another developer can repeat? Count false positives and setup
time too, especially before adding a required CI check.

### When NOT to use Roam

Use ripgrep for a text match and a compiler or language server for precise
types. Run the application or its tests to observe behavior. A small script
may be quicker to read directly.

### What's measured vs advisory

The [measurement record](docs/measurements.md) covers historical agent
comparisons and experiments retrieving related repairs. It includes losses,
limitations and open questions about detector accuracy. Measure costs and
results on your own mix of projects and models.

<a id="tier-1--full-extraction-dedicated-parsers"></a>

## Language Support

Roam supports Python, JavaScript, TypeScript, Go, Rust, Java, C#, PHP, Ruby,
Salesforce and more. Check [language coverage](docs/language-support.md)
for the constructs each extractor understands. Framework conventions and
dynamic dispatch can still hide connections.

## Performance

Measure the initial index and later refreshes separately. Source size, Git
history, hardware and the parser cache affect build time. `roam index` can
reuse unchanged source. [See historical timings and benchmark conditions](docs/measurements.md#timing-notes--historical-readme-record).

## How It Works

1. **Index the repository.** Roam discovers files, parses source and stores
   symbols and resolved references in a local SQLite database. Exclude paths
   with `.roamignore` or `roam config --exclude "*.proto"`.
2. **Trace a question.** A caller query follows indexed connections. Git
   history can help explain which files tend to change together.
3. **Check a proposal.** Detectors compare source patterns with known rules.
   The agent can test a suggested alternative and report the scope of the
   checks that ran.

[Architecture](https://roam-code.com/docs/architecture) ·
[Illustrative code atlas](https://roam-code.com/explore)

## How Roam Compares

Try the [saved-field exercise](https://roam-code.com/compare#saved-field).
Can a reviewer see when an update silently resets a field? Give your usual
tools and a Roam-equipped agent the same starting point. Compare the code
paths they identify, the test each proposes and what the reviewer can
reproduce.

## Paid layers (free CLI stays Apache 2.0)

The CLI and MCP server are free under Apache 2.0 for individuals and teams.
You can run the examples above without buying a Roam service. Your coding
agent's model usage and charges depend on its provider.

<!-- replay-offer:paid:readme-list -->

- **PR Replay — free local sample.** Run `roam pr-replay --tier sample` to see
  which structural findings in recent commits deserve a closer look. Paid Team
  and Deep reports are paused for new requests while we fix defects in the
  reports; existing orders keep their agreed terms.
  Its default range is `HEAD~5..HEAD`, not necessarily five PRs; your checkout
  needs that history. A replay does not prove that an incident would have been prevented.
- **Roam Review — planned, not available to subscribe to.** A proposed hosted
  pull-request check using Roam's local analysis. The hosted app, installation
  flow, and billing are not built yet.
- **Roam Cloud — planned, not available to subscribe to.** A proposed shared
  history of codebase measurements. The local `roam metrics-push` command exists;
  that does not establish a hosted dashboard. Inspect its payload with `--dry-run`.

<!-- /replay-offer -->

See [pricing and availability](https://roam-code.com/pricing) and the
[PR Replay sample and scope](https://roam-code.com/audit#sample). For questions,
email [hello@roam-code.com](mailto:hello@roam-code.com) with the task you want
to investigate. Leave out source code, credentials and private reports.

## FAQ

<details>
<summary>Does Roam send any data externally?</summary>

Roam runs static analysis locally. It does not automatically upload source code,
indexes, findings or telemetry, or check for updates. On a cold cache,
`tree-sitter-language-pack` can download a checksum-verified parser bundle.
Connected agents can send tool output to their providers. Optional MCP
summarization can send report content, including code snippets, to a model.
Review the [network boundary](docs/network-boundary.md) before enabling
online features. Preview a metrics payload with `roam metrics-push --dry-run`.

</details>

<details>
<summary>Can Roam run in air-gapped environments?</summary>

Yes. Install the dependencies and prewarm the parser cache on each target
platform with `roam index --force` while connected. Follow the
[air-gapped workflow](docs/network-boundary.md#air-gapped-operation).
Project commands launched by `roam verify` or hooks have their own network
behavior. Enforce your network policy around those commands as well.

</details>

<details>
<summary>Does Roam modify my source code?</summary>

Indexing stores local state in `.roam/` by default and leaves source files
unchanged. `roam init` also creates project configuration. Edit commands such
as `roam mutate` preview changes by default and require `--apply` to write them.

</details>

<details>
<summary>Can I control where and when the index is built?</summary>

Set `ROAM_DB_DIR` or use `roam config --set-db-dir` for a per-project
location. This redirects the database, `index.lock` and `index.state`.
Ledgers, response evidence and other requested artifacts retain their own paths.
Stop older indexers before changing locations or upgrading. Use a single
writer version for each store.

Set `ROAM_NO_AUTO_INDEX=1` to refuse implicit builds. An analysis command
needing a missing or incomplete index exits `3` with a structured refusal in
JSON mode. You can still build explicitly with `roam index` or `roam init`.

</details>

<details>
<summary>How does Roam handle monorepos and multi-repo projects?</summary>

Index a monorepo from its root. For separate repositories, index each one
first. In their parent directory run `roam ws init frontend backend` with
your directory names, then `roam ws resolve` to look for API connections.
Inspect matches with `roam ws context` or `roam ws trace` and confirm both
ends in source.

</details>

<details>
<summary>Is Roam compatible with SonarQube / CodeScene?</summary>

You can run them in separate steps of the same CI pipeline. To publish
supported Roam results to GitHub Code Scanning, configure an explicit
[SARIF upload](#cicd-integration).

</details>

<details>
<summary>Does Roam satisfy SOC 2 / ISO 42001 / EU AI Act on its own?</summary>

No. Configured Roam workflows can produce supporting records such as
`ChangeEvidence` packets, a run ledger and audit-trail records. Read which checks and supplied
decisions were captured, and which evidence is missing. These records do not
authenticate who acted or prove complete coverage. Framework applicability
and assessment need appropriate specialist review.

</details>

<details>
<summary>What's the difference between the free CLI and Roam Review / Cloud / PR Replay?</summary>

The CLI and MCP tools are free under Apache 2.0. Their static checks
run locally without model calls. Your agent's model usage is separate. <!-- replay-offer:paid:readme-faq -->PR Replay offers a
free local sample; see [PR Replay](https://roam-code.com/audit) for report availability.<!-- /replay-offer -->
Roam Review and Roam Cloud are planned hosted products, not available to
subscribe to. See [pricing and availability](https://roam-code.com/pricing).

</details>

## Limitations

- **Dynamic behavior.** Static analysis can miss reflective calls, runtime
  dispatch and generated code. `roam ingest-trace` can add observations from
  a trace you export separately.
- **Imports and frameworks.** Complex re-exports, conditional imports and
  runtime registration can hide connections. Check the source when you
  expect a relationship that the index omits.
- **Language boundaries.** Roam recognizes selected Salesforce, Protobuf,
  REST API and multi-repository relationships. Other crossings, including
  arbitrary foreign function calls, can be missing. See
  [language-specific coverage](docs/language-support.md).
- **Project size.** Large repositories can take time to index. Measure the
  initial build and subsequent refreshes separately.

## Troubleshooting

| Symptom | Next step |
| --- | --- |
| `roam: command not found` | Check the install location is on `PATH`. For `uv`, use `uv tool update-shell`. |
| `Another indexing process owns the workspace` | Wait for the active writer, then run `roam doctor`. Preserve `.roam/index.lock` and the lifecycle marker until you can establish ownership. |
| `database is locked` | Finish active indexers or watchers, close other writers and check for cloud-sync interference. Retry `roam index` once the lock is free. |
| `ROAM_NO_AUTO_INDEX` refusal (exit 3) | Check the project and index location. Run `roam index` explicitly or unset the opt-out. |
| Unicode errors on Windows | Switch the terminal to UTF-8 with `chcp 65001`. |
| Wrong definition | Check `roam search MyFunction --full` and narrow with `roam symbol src/model.py:MyFunction`. Verify the declaration. |
| Unexpected health score | Use `roam health --explain` to inspect the architectural score. Check tests and environment health separately. |
| Stale results after a pull or commit | Run `roam index` to refresh source and Git metadata. Use `roam index --force` to rebuild derived data. |

See the [troubleshooting guide](https://roam-code.com/docs/troubleshooting) and
[repository maintenance guide](docs/repository-maintenance.md) for environment
repair, index recovery, and the meaning of doctor advisories.

## Go deeper

- [Documentation map](docs/README.md) — maintained guides and their owners.
- [Understanding Roam](docs/understanding-roam.md) — product model and evidence boundaries.
- [Network boundary](docs/network-boundary.md) — downloads, online features and payloads.
- [MCP security posture](dev/MCP-SECURITY-POSTURE.md) — gateway integration and receipt limits.

## Walkthrough

Follow the [worked example](https://roam-code.com/docs/canonical-demo) from a
first scan to a configured review record, or browse
[illustrative changes](https://roam-code.com/docs/demos).

<details>
<summary>Watch a recorded terminal demo</summary>

![roam terminal demo](docs/assets/roam-terminal-demo.gif)

The recording shows an earlier CLI version. Use the linked guides above for
the maintained workflow.

</details>

## What's New

<a id="v133-released-2026-05-19--mcp-runtime-security--ux-polish"></a>
<a id="v132-released-2026-05-16--evidence-freshness--resolution-disclosure"></a>
<a id="v131-released-2026-05-15--pattern-2-propagation--shared-yaml-helper--3-flagship-silent-fallback-seals"></a>
<a id="v130-released-2026-05-13--agent-os-substrate--laravel-idioms--vue-sfc"></a>

**In 14.4** you can [compare a rewrite by ID](#did-the-rewrite-change-who-gets-a-refund),
[follow a field to a screen or export](#trace-a-field-across-a-migration)
and [look for work a decision could prevent](docs/concepts/detector-evidence.md#check-whether-a-decision-could-prevent-work).
After upgrading, run `roam index --force` once per existing project.

Read the [changelog](CHANGELOG.md) for released changes and the `Unreleased`
section for work awaiting a release. A source checkout may be ahead of the
package installed from PyPI.

## Update / Uninstall

```bash
# Update
pipx upgrade roam-code        # or: uv tool upgrade roam-code / pip install --upgrade roam-code

# Uninstall
pipx uninstall roam-code      # or: uv tool uninstall roam-code / pip uninstall roam-code
```

Before removing `.roam/`, back up any rules, annotations, memory, signed run
ledgers, keys, or proof bundles you need to retain. That directory contains
project state as well as the rebuildable index. You can uninstall the
package and keep that directory.

## Contributing

```bash
git clone https://github.com/Cranot/roam-code.git
cd roam-code
uv sync --locked --no-default-groups --extra dev --group ci --python 3.12
uv run --no-sync pytest tests/test_basic.py -n 0
```

Follow [CONTRIBUTING.md](CONTRIBUTING.md) for the full test/release gates and
[the documentation map](docs/README.md) for maintained guides and references.

A good first contribution can be a missed reference with a small regression
test. For language work, see the [extractors](src/roam/languages/) and
start with `go_lang.py` or `php_lang.py`. Other contributions include
benchmark repositories, SARIF converters and MCP tools. Open an issue to
discuss larger changes first.

## License

[Apache 2.0](LICENSE)
